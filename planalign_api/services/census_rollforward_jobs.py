"""Roll an old workspace census forward from Studio (#1078).

A census more than a year behind the workspace's start year skips the missing
years' hires, so first-year turnover runs low. A roll-forward job runs
``planalign census roll-forward`` in its own process, under the workspace's
base settings, then saves the bridge census in the workspace, lists it in
Imported Files and makes it the workspace census. The original census stays
listed, so switching back is "Use as Census".

Jobs take a simulation slot first, so they wait behind running simulations
like any other run. Job state lives in memory; a restart forgets it, and the
bridge census is only activated once the job has finished. Finished jobs
are forgotten after ``census_rollforward_job_ttl_seconds``, oldest first past
``census_rollforward_job_max_entries``; queued and running jobs are kept.
"""

import logging
import shutil
import sys
import threading
import uuid
from collections import deque
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional

import duckdb

from ..config import get_settings
from ..models.census_rollforward import (
    CensusStatus,
    RollForwardJob,
    RollForwardSummary,
)
from ..storage.workspace_storage import WorkspaceStorage
from .census_activation import activate_census
from .client_paths import relative_to_root
from .import_service import ImportService
from .path_guard import require_unlinked_folder
from .seed_config_validator import describe_seed_errors, validate_seed_configs
from .simulation.run_execution import (
    build_env,
    cleanup_failed_process,
    prepare_dbt_project,
    resolve_census_with_fallback,
    wait_for_process_tree,
    workspace_census_fallback,
    write_config,
    write_seeds,
)
from .simulation.run_slots import queue_capacity_exceeded, simulation_slot
from .simulation.subprocess_utils import create_subprocess, wait_subprocess
from .sql_security import SQLSecurityError

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[2]

_jobs: Dict[str, RollForwardJob] = {}
_lock = threading.Lock()
_ACTIVE = ("queued", "running")


class RollForwardUnavailable(Exception):
    """The workspace census can't be rolled forward right now."""


class RollForwardInvalidSettings(Exception):
    """The workspace's band or promotion hazard settings fail their checks."""


class RollForwardQueueFull(Exception):
    """Too many census roll-forward jobs are already queued."""


def census_status(storage: WorkspaceStorage, workspace_id: str) -> CensusStatus:
    """Compare the workspace census year with its simulation start year."""
    from planalign_orchestrator.census_year import census_is_behind, infer_census_year

    config = _workspace_config(storage, workspace_id)
    start_year = int(config.get("simulation", {}).get("start_year", 2025))
    try:
        census = _census_path(storage, workspace_id, config)
    except SQLSecurityError as exc:
        logger.warning("Rejected workspace census path for %s: %s", workspace_id, exc)
        census = None
    census_year = None
    if census is not None:
        try:
            census_year = infer_census_year(census)
        except duckdb.Error as e:
            logger.warning("Could not read the census year from %s: %s", census, e)
    behind = census_year is not None and census_is_behind(census_year, start_year)
    return CensusStatus(
        census_year=census_year,
        start_year=start_year,
        behind=behind,
        bridge_year=start_year - 1 if behind else None,
        active_job=active_job(workspace_id),
    )


def active_job(workspace_id: str) -> Optional[RollForwardJob]:
    with _lock:
        return next(
            (
                job
                for job in _jobs.values()
                if job.workspace_id == workspace_id and job.status in _ACTIVE
            ),
            None,
        )


def get_job(workspace_id: str, job_id: str) -> Optional[RollForwardJob]:
    with _lock:
        job = _jobs.get(job_id)
    return job if job is not None and job.workspace_id == workspace_id else None


def start_job(storage: WorkspaceStorage, workspace_id: str) -> RollForwardJob:
    """Queue a roll-forward; the caller runs ``run_job`` in the background."""
    status = census_status(storage, workspace_id)
    if status.census_year is None:
        raise RollForwardUnavailable("Could not read a census year from the census")
    if not status.behind or status.bridge_year is None:
        raise RollForwardUnavailable(
            "The census is no more than a year behind the start year"
        )
    errors = validate_seed_configs(_workspace_config(storage, workspace_id))
    if errors:
        raise RollForwardInvalidSettings(
            f"Invalid promotion hazard or band settings: {describe_seed_errors(errors)}"
        )
    job = RollForwardJob(
        id=str(uuid.uuid4()),
        workspace_id=workspace_id,
        bridge_year=status.bridge_year,
        status="queued",
        submitted_at=datetime.now(timezone.utc),
    )
    with _lock:
        _prune_finished_locked()
        if any(
            j.workspace_id == workspace_id and j.status in _ACTIVE
            for j in _jobs.values()
        ):
            raise RollForwardUnavailable("A roll-forward is already running")
        queued = sum(1 for j in _jobs.values() if j.status == "queued")
        if queue_capacity_exceeded(queued):
            raise RollForwardQueueFull(
                "Too many census roll-forward jobs are already queued. "
                "Wait for one to finish before starting another."
            )
        _jobs[job.id] = job
    return job


async def run_job(storage: WorkspaceStorage, job_id: str) -> None:
    """Wait for a simulation slot, roll the census forward and activate it."""
    from planalign_orchestrator.exceptions import ConfigurationError

    async with simulation_slot():
        job = _update(job_id, status="running")
        try:
            summary, census = await _roll_forward(storage, job)
            _activate(storage, job.workspace_id, summary, census)
        except ConfigurationError as exc:
            # Settings changed after the job was queued; the message names them.
            _fail(job_id, exc.message)
            return
        except Exception:
            _fail(job_id, _failure_message(job_id))
            return
        _update(
            job_id,
            status="completed",
            completed_at=datetime.now(timezone.utc),
            summary=summary,
        )


def _fail(job_id: str, message: str) -> None:
    _update(
        job_id,
        status="failed",
        completed_at=datetime.now(timezone.utc),
        error_message=message,
    )


def _failure_message(job_id: str) -> str:
    from ..errors import sanitize_job_error

    return sanitize_job_error(
        logger, f"census roll-forward {job_id}", event="Census roll-forward failed"
    )


def _update(job_id: str, **changes: Any) -> RollForwardJob:
    with _lock:
        job = _jobs[job_id].model_copy(update=changes)
        _jobs[job_id] = job
        _prune_finished_locked()
    return job


def _prune_finished_locked() -> None:
    """Forget expired finished jobs, then the oldest past the cap (holds _lock)."""
    settings = get_settings()
    cutoff = datetime.now(timezone.utc) - timedelta(
        seconds=settings.census_rollforward_job_ttl_seconds
    )
    finished = sorted(
        (job for job in _jobs.values() if job.status not in _ACTIVE),
        key=_finished_at,
    )
    kept = [job for job in finished if _finished_at(job) >= cutoff]
    excess = max(0, len(kept) - settings.census_rollforward_job_max_entries)
    dropped = [job for job in finished if _finished_at(job) < cutoff] + kept[:excess]
    for job in dropped:
        del _jobs[job.id]


def _finished_at(job: RollForwardJob) -> datetime:
    return job.completed_at or job.submitted_at


def _workspace_config(storage: WorkspaceStorage, workspace_id: str) -> Dict[str, Any]:
    """The workspace's base settings, merged the way a scenario's are."""
    config = storage.merge_overrides(workspace_id, {})
    if config is None:
        raise RollForwardUnavailable(f"Workspace {workspace_id} not found")
    return config


def _census_path(
    storage: WorkspaceStorage, workspace_id: str, config: Dict[str, Any]
) -> Optional[Path]:
    configured = (config.get("setup") or {}).get("census_parquet_path")
    if configured:
        return resolve_census_with_fallback(storage, str(configured), workspace_id)
    return workspace_census_fallback(storage, workspace_id)


async def _roll_forward(
    storage: WorkspaceStorage, job: RollForwardJob
) -> tuple[RollForwardSummary, Path]:
    """Run the roll-forward CLI in an isolated run directory.

    Returns the summary, which names the bridge census relative to the
    workspace, and where that census is on disk.
    """
    config = _workspace_config(storage, job.workspace_id)
    try:
        census = _census_path(storage, job.workspace_id, config)
    except SQLSecurityError as exc:
        raise RollForwardUnavailable(str(exc)) from exc
    if census is None:
        raise RollForwardUnavailable("The workspace has no census")
    config.setdefault("setup", {})["census_parquet_path"] = str(census)
    workspace_dir = storage._workspace_path(job.workspace_id)
    root = storage.workspaces_root
    work = require_unlinked_folder(root, workspace_dir / "census_rollforward" / job.id)
    data = require_unlinked_folder(root, workspace_dir / "data")
    work.mkdir(parents=True, exist_ok=True)
    try:
        write_config(config, work / "config.yaml")
        write_seeds(config, work)
        command = _command(work, census, job.bridge_year, work / "bridge.parquet")
        await run_cli(
            command, build_env(PROJECT_ROOT, database_path=work / "db.duckdb")
        )
        summary = RollForwardSummary.model_validate_json(
            (work / "summary.json").read_text()
        )
        # Only a finished bridge reaches the workspace data folder.
        final = data / f"census_bridge_{job.bridge_year}.parquet"
        final.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(work / "bridge.parquet"), final)
        shown = relative_to_root(final, workspace_dir)
        return summary.model_copy(update={"census_path": shown}), final
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _command(work: Path, census: Path, year: int, output: Path) -> List[str]:
    return [
        sys.executable,
        "-m",
        "planalign_cli",
        "census",
        "roll-forward",
        "--config",
        str(work / "config.yaml"),
        "--census",
        str(census),
        "--to-year",
        str(year),
        "--output",
        str(output),
        "--database",
        str(work / "db.duckdb"),
        "--dbt-project-dir",
        str(prepare_dbt_project(work)),
        "--summary-json",
        str(work / "summary.json"),
    ]


async def run_cli(command: List[str], env: Dict[str, str]) -> None:
    """Run the roll-forward CLI; raise with its last output lines on failure.

    The CLI runs in its own process group; whatever ends the job (failure,
    cancellation or a timeout around this call) stops the whole group.
    """
    process, lines = await create_subprocess(
        command, str(PROJECT_ROOT), env, new_session=True
    )
    tail: Deque[str] = deque(maxlen=20)
    try:
        async for line in lines:
            tail.append(line.decode("utf-8", errors="replace").rstrip())
        code = await wait_subprocess(process)
        await wait_for_process_tree(process, "census roll-forward")
    except BaseException:
        await cleanup_failed_process(process, "census roll-forward")
        raise
    if code != 0:
        raise RuntimeError(f"roll-forward exited {code}:\n" + "\n".join(tail))


def _activate(
    storage: WorkspaceStorage,
    workspace_id: str,
    summary: RollForwardSummary,
    path: Path,
) -> None:
    """Make the bridge census the workspace census and list it in Imported Files."""
    # The bridge census describes the workforce at the end of the bridge year.
    if not activate_census(storage, workspace_id, str(path), _bridge_as_of(summary)):
        raise RuntimeError(f"Could not set the census for workspace {workspace_id}")
    _move_explicit_plan_year(storage, workspace_id, summary.bridge_year)
    try:
        _register(storage, workspace_id, path, summary)
    except Exception as e:
        # The census is already in use; listing it is a convenience.
        logger.warning("Could not list the bridge census in Imported Files: %s", e)


def _move_explicit_plan_year(
    storage: WorkspaceStorage, workspace_id: str, year: int
) -> None:
    """Plan-year dates set by hand must follow the census to its new year."""
    workspace = storage.get_workspace(workspace_id)
    setup = (workspace.base_config.get("setup") or {}) if workspace else {}
    for key, month_day in (
        ("plan_year_start_date", "01-01"),
        ("plan_year_end_date", "12-31"),
    ):
        if setup.get(key):
            storage.update_base_config_key(
                workspace_id, f"setup.{key}", f"{year}-{month_day}"
            )


def _register(
    storage: WorkspaceStorage,
    workspace_id: str,
    path: Path,
    summary: RollForwardSummary,
) -> None:
    with duckdb.connect() as conn:
        columns = [
            row[0]
            for row in conn.execute(
                "DESCRIBE SELECT * FROM read_parquet(?)", [str(path)]
            ).fetchall()
        ]
    ImportService(workspaces_root=storage.workspaces_root).register_external_parquet(
        workspace_id=workspace_id,
        storage_path=str(path),
        original_filename=(
            f"Census rolled forward from {summary.census_year} to {summary.bridge_year}"
        ),
        row_count=summary.ending_headcount,
        columns=columns,
        file_size_bytes=path.stat().st_size,
        census_as_of_date=_bridge_as_of(summary),
    )


def _bridge_as_of(summary: RollForwardSummary) -> date:
    return date(summary.bridge_year, 12, 31)
