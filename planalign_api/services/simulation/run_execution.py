"""Run-local simulation process construction, streaming, and cancellation."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import sys
import threading
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional

import psutil
import yaml

from planalign_core.constants import DATABASE_FILENAME

from ...models.studio_config import validate_studio_config
from ...storage.workspace_storage import WorkspaceStorage
from ..child_env import build_child_env
from ..client_paths import workspace_paths
from ..path_guard import CensusOutsideWorkspaceError
from ..process_groups import (
    IS_POSIX,
    stop_group_async,
    stop_tree,
    wait_group_async,
)
from ..provenance.capture import ProvenanceRecorder
from ..sql_security import SQLSecurityError, validate_file_path_for_sql
from ..telemetry_service import get_telemetry_service
from .log_writer import SimulationLogWriter
from .output_parser import SimulationOutputParser
from .subprocess_utils import create_subprocess, wait_subprocess

if TYPE_CHECKING:
    from planalign_fit.pack import ParameterPack
    from planalign_orchestrator.exceptions import ConfigurationError

logger = logging.getLogger(__name__)
CANCEL_GRACE_SECONDS = 5.0
PACK_DIRNAME = "param_pack"


class ActiveProcessRegistry:
    """Process-local subprocess ownership shared by request-scoped services."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.processes: Dict[str, Any] = {}
        self.cancelled_runs: set[str] = set()

    def register(self, run_id: str, process: Any) -> None:
        with self._lock:
            self.processes[run_id] = process

    def remove(self, run_id: str, process: Optional[Any] = None) -> None:
        with self._lock:
            if process is None or self.processes.get(run_id) is process:
                self.processes.pop(run_id, None)

    def is_cancelled(self, run_id: str) -> bool:
        with self._lock:
            return run_id in self.cancelled_runs

    async def cancel(self, run_id: str) -> bool:
        with self._lock:
            process = self.processes.get(run_id)
        if process is None or not await stop_process_tree(process, run_id):
            return False
        with self._lock:
            self.cancelled_runs.add(run_id)
            if self.processes.get(run_id) is process:
                self.processes.pop(run_id, None)
        return True

    async def stop_all(self) -> None:
        """Stop every tracked job process and its group (API shutdown).

        Jobs run in their own session, so the terminal's Ctrl+C no longer
        reaches them; without this they would outlive the API.
        """
        with self._lock:
            active = list(self.processes.items())
        for run_id, process in active:
            if await stop_process_tree(process, run_id):
                self.remove(run_id, process)


def _process_group(process: Any) -> Optional[int]:
    """The process group a simulation leads (POSIX), or None to signal the leader.

    Simulations start in their own session, so the leader's PID is the group ID.
    """
    pid = getattr(process, "pid", None)
    return pid if IS_POSIX and isinstance(pid, int) else None


async def stop_process_tree(process: Any, run_id: str) -> bool:
    """Stop a job process and everything it started.

    POSIX signals the run's process group; Windows stops the leader's
    descendants one by one (:func:`stop_tree`).
    """
    pgid = _process_group(process)
    if pgid is not None:
        return await _stop_group(process, pgid, run_id)
    pid = getattr(process, "pid", None)
    if not IS_POSIX and isinstance(pid, int):
        return await _stop_windows_tree(process, pid, run_id)
    return await _stop_leader(process, run_id)


async def _stop_windows_tree(process: Any, pid: int, run_id: str) -> bool:
    """Stop the leader and its descendants, then reap the leader."""
    if not await asyncio.to_thread(stop_tree, pid, CANCEL_GRACE_SECONDS):
        logger.warning("Could not confirm simulation %s exited", run_id)
        return False
    try:
        await asyncio.wait_for(wait_subprocess(process), timeout=CANCEL_GRACE_SECONDS)
    except (asyncio.TimeoutError, OSError) as exc:
        logger.warning("Could not reap simulation %s: %s", run_id, exc)
        return False
    return True


async def _stop_group(process: Any, pgid: int, run_id: str) -> bool:
    """Stop every process in the run's group, then reap the leader."""
    try:
        stopped = await stop_group_async(pgid, CANCEL_GRACE_SECONDS)
    except OSError as exc:
        logger.warning("Could not terminate simulation %s: %s", run_id, exc)
        return False
    if not stopped:
        logger.warning("Could not confirm simulation %s exited", run_id)
        return False
    try:
        await asyncio.wait_for(wait_subprocess(process), timeout=CANCEL_GRACE_SECONDS)
    except (asyncio.TimeoutError, OSError, ProcessLookupError) as exc:
        logger.warning("Could not reap simulation %s: %s", run_id, exc)
        return False
    return True


async def wait_for_process_tree(process: Any, run_id: str) -> None:
    """After the leader exits, wait for (or stop) anything it left running."""
    pgid = _process_group(process)
    if pgid is None:
        return
    if await wait_group_async(pgid, CANCEL_GRACE_SECONDS):
        return
    if not await _stop_group(process, pgid, run_id):
        raise RuntimeError(f"Simulation {run_id} left processes running")


async def _stop_leader(process: Any, run_id: str) -> bool:
    try:
        process.terminate()
    except ProcessLookupError:
        return True
    except OSError as exc:
        logger.warning("Could not terminate simulation %s: %s", run_id, exc)
        return False
    try:
        await asyncio.wait_for(wait_subprocess(process), timeout=CANCEL_GRACE_SECONDS)
        return True
    except asyncio.TimeoutError:
        return await _kill_process(process, run_id)
    except (OSError, ProcessLookupError) as exc:
        logger.warning("Could not confirm simulation %s exited: %s", run_id, exc)
        return False


async def cleanup_failed_process(process: Any, run_id: str) -> None:
    """Terminate and reap a child after a failed run without masking the error."""
    returncode = getattr(process, "returncode", None)
    try:
        if returncode is not None and _process_group(process) is None:
            await asyncio.wait_for(
                wait_subprocess(process), timeout=CANCEL_GRACE_SECONDS
            )
            return
        stopped = await stop_process_tree(process, run_id)
        if not stopped:
            logger.warning("Cleanup after failed simulation %s was incomplete", run_id)
    except BaseException as exc:
        logger.warning(
            "Cleanup after failed simulation %s did not stop the child: %s",
            run_id,
            exc,
        )


async def _kill_process(process: Any, run_id: str) -> bool:
    try:
        process.kill()
        await asyncio.wait_for(wait_subprocess(process), timeout=CANCEL_GRACE_SECONDS)
        return True
    except ProcessLookupError:
        return True
    except asyncio.TimeoutError:
        logger.warning("Could not confirm killed simulation %s exited", run_id)
        return False
    except OSError as exc:
        logger.warning("Could not kill simulation %s: %s", run_id, exc)
        return False


active_process_registry = ActiveProcessRegistry()


def get_memory_mb() -> float:
    try:
        return psutil.Process().memory_info().rss / (1024 * 1024)
    except Exception:
        return 0.0


def resolve_census_path(
    storage: WorkspaceStorage, census_path: str, workspace_id: str
) -> Optional[Path]:
    """The census a run reads; only files in its own workspace are read (#1349).

    Returns None when the census is missing, so callers can fall back to the
    workspace census. A missing file elsewhere in the workspaces root counts
    as missing too, as it did before #1349.

    Raises:
        CensusOutsideWorkspaceError: An existing file outside the workspace,
            or any path outside the workspaces root.
        SQLSecurityError: The path is not SQL-safe.
    """
    workspace_dir = storage._workspace_path(workspace_id)
    resolved = _resolved_census(census_path, workspace_dir)
    if not resolved.is_relative_to(workspace_dir.resolve()):
        _refuse_unless_missing(resolved, Path(storage.workspaces_root))
        return None
    safe_path = Path(
        validate_file_path_for_sql(resolved, [workspace_dir], context="census")
    )
    return safe_path if safe_path.exists() else None


def _resolved_census(census_path: str, workspace_dir: Path) -> Path:
    if "\x00" in census_path:
        raise SQLSecurityError("Invalid census path: contains a null byte")
    candidate = Path(census_path)
    if not candidate.is_absolute():
        candidate = workspace_dir / candidate
    try:
        return candidate.resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise SQLSecurityError("Invalid census path") from exc


def _refuse_unless_missing(resolved: Path, workspaces_root: Path) -> None:
    """Refuse a census outside the workspace, unless it is a missing file in
    another workspace, which callers treat as stale (as before #1349)."""
    try:
        missing = resolved.is_relative_to(workspaces_root.resolve()) and not (
            resolved.exists()
        )
    except OSError:
        missing = False
    if not missing:
        raise CensusOutsideWorkspaceError()


def workspace_census_fallback(
    storage: WorkspaceStorage, workspace_id: str
) -> Optional[Path]:
    try:
        workspace = storage.get_workspace(workspace_id)
    except Exception as exc:
        logger.warning("Could not load workspace for census fallback: %s", exc)
        return None
    if workspace is None:
        return None
    configured = workspace.base_config.get("setup", {}).get("census_parquet_path")
    if not configured or not str(configured).strip():
        return None
    return resolve_census_path(storage, str(configured), workspace_id)


def resolve_census_with_fallback(
    storage: WorkspaceStorage, census_path: str, workspace_id: str
) -> Optional[Path]:
    """Use the configured census when present, otherwise the workspace base."""
    resolved = resolve_census_path(storage, census_path, workspace_id)
    return (
        resolved
        if resolved is not None
        else workspace_census_fallback(storage, workspace_id)
    )


def _census_error(
    message: str, scenario_id: str, metadata: Dict[str, Any]
) -> ConfigurationError:
    from planalign_orchestrator.exceptions import (
        ConfigurationError,
        ErrorSeverity,
        ExecutionContext,
    )

    return ConfigurationError(
        message,
        context=ExecutionContext(scenario_id=scenario_id, metadata=metadata),
        severity=ErrorSeverity.ERROR,
    )


def validate_run_config(
    config: Dict[str, Any], scenario_id: str, workspace_id: str
) -> None:
    """Validate a run config with the full Studio model before writing it."""
    try:
        validate_studio_config(config)
    except ValueError as exc:
        raise _census_error(
            str(exc), scenario_id, {"workspace_id": workspace_id}
        ) from exc


def validate_census(
    storage: WorkspaceStorage,
    config: Dict[str, Any],
    scenario_id: str,
    workspace_id: str,
) -> None:
    configured = config.get("setup", {}).get("census_parquet_path")
    if not configured or not str(configured).strip():
        raise _census_error(
            "census_parquet_path is required but was not found in the scenario config.",
            scenario_id,
            {
                "missing_field": "setup.census_parquet_path",
                "workspace_id": workspace_id,
            },
        )
    resolved = _census_for_run(storage, str(configured), scenario_id, workspace_id)
    setup = config.setdefault("setup", {})
    setup["census_parquet_path"] = str(resolved)
    # The run's own census decides the date, not the workspace default.
    from ..census_activation import census_as_of_for

    as_of = census_as_of_for(storage, workspace_id, resolved)
    if as_of is None:
        setup.pop("census_as_of_date", None)
    else:
        setup["census_as_of_date"] = as_of.isoformat()


def _census_for_run(
    storage: WorkspaceStorage, configured: str, scenario_id: str, workspace_id: str
) -> Path:
    """The census file a run reads; errors name no server path (#1349)."""
    metadata = {"expected_path": configured, "workspace_id": workspace_id}
    try:
        resolved = resolve_census_with_fallback(storage, configured, workspace_id)
    except CensusOutsideWorkspaceError as exc:
        raise _census_error(str(exc), scenario_id, metadata) from exc
    except SQLSecurityError as exc:
        raise _census_error(
            f"{exc}. Upload the census to this workspace and retry.",
            scenario_id,
            metadata,
        ) from exc
    if resolved is None or not resolved.exists():
        shown = workspace_paths(storage, workspace_id).census_for_client(configured)
        raise _census_error(
            f"Census file not found at '{shown}'. Upload a valid census parquet file and retry.",
            scenario_id,
            metadata,
        )
    return resolved


def write_config(config: Dict[str, Any], config_path: Path) -> None:
    with config_path.open("w", encoding="utf-8") as handle:
        yaml.dump(config, handle, default_flow_style=False)


def write_seeds(
    config: Dict[str, Any], run_dir: Path, pack_seeds_dir: Optional[Path] = None
) -> None:
    """Materialize a run's seeds: defaults, then pack seeds, then config.

    ``pack_seeds_dir`` holds the seeds of a parameter pack applied to the
    scenario (#588). They replace the shipped defaults, and config-driven seeds
    (promotion hazard, bands) are written last so Studio edits still win.
    """
    from planalign_orchestrator.pipeline.seed_writer import write_all_seed_csvs

    seeds_dir = run_dir / "seeds"
    default_seeds = Path(__file__).parents[3] / "dbt" / "seeds"
    if seeds_dir.exists():
        shutil.rmtree(seeds_dir)
    shutil.copytree(default_seeds, seeds_dir)
    if pack_seeds_dir is not None and pack_seeds_dir.is_dir():
        for seed in sorted(pack_seeds_dir.glob("*.csv")):
            shutil.copy2(seed, seeds_dir / seed.name)
    write_all_seed_csvs(config, seeds_dir)


def scenario_pack_seeds(scenario_path: Path) -> Optional[Path]:
    """The seeds of the parameter pack applied to a scenario, if any (#588)."""
    if applied_pack(scenario_path) is None:
        return None
    seeds = scenario_path / PACK_DIRNAME / "seeds"
    return seeds if seeds.is_dir() else None


def stamp_pack_provenance(config: Dict[str, Any], scenario_path: Path) -> None:
    """Record the applied pack in the run config whenever its seeds are used.

    The ``param_pack`` block normally rides in the scenario's overrides, but a
    Config Studio save rebuilds overrides from the form and drops it while the
    pack's seeds keep layering in. Stamping from the pack on disk guarantees a
    run that uses fitted seeds always records which pack they came from.
    """
    from planalign_fit.apply import provenance_block

    pack = applied_pack(scenario_path)
    if pack is None:
        return
    config["param_pack"] = provenance_block(
        pack.manifest, pack=pack, pack_dir=scenario_path / PACK_DIRNAME
    )


def applied_pack(scenario_path: Path) -> Optional[ParameterPack]:
    """The parameter pack Studio applied to this scenario, if any.

    A ``param_pack`` folder is used only when the scenario's record says a
    pack was applied (``provenance.source == "param_pack"``, written by the
    apply endpoint) and the folder still holds that same, unmodified pack.
    """
    from planalign_fit.pack import PackError, load_pack, verify_pack

    pack_dir = scenario_path / PACK_DIRNAME
    if not (pack_dir / "manifest.json").is_file():
        return None
    recorded = _recorded_pack_fingerprint(scenario_path)
    if recorded is None:
        logger.warning(
            "Ignoring parameter pack in scenario %s: no applied pack is recorded",
            scenario_path.name,
        )
        return None
    try:
        pack = load_pack(pack_dir)
    except PackError as exc:
        logger.warning("Could not read parameter pack for %s: %s", scenario_path, exc)
        return None
    if pack.manifest.fingerprint != recorded or not verify_pack(pack):
        logger.warning(
            "Ignoring parameter pack in scenario %s: it differs from the applied pack",
            scenario_path.name,
        )
        return None
    return pack


def _recorded_pack_fingerprint(scenario_path: Path) -> Optional[str]:
    """``pack_fingerprint`` from the scenario record's pack-apply provenance."""
    try:
        record = json.loads((scenario_path / "scenario.json").read_text("utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("Could not read scenario record %s: %s", scenario_path.name, exc)
        return None
    provenance = record.get("provenance") if isinstance(record, dict) else None
    if not isinstance(provenance, dict) or provenance.get("source") != "param_pack":
        return None
    fingerprint = provenance.get("pack_fingerprint")
    return fingerprint if isinstance(fingerprint, str) and fingerprint else None


def prepare_dbt_project(run_dir: Path) -> Path:
    dbt_root = Path(__file__).parents[3] / "dbt"
    overlay = run_dir / "dbt_project"
    overlay.mkdir(parents=True, exist_ok=True)
    shutil.copy2(dbt_root / "dbt_project.yml", overlay / "dbt_project.yml")
    for entry in (
        "analyses",
        "macros",
        "models",
        "snapshots",
        "tests",
        "packages.yml",
        "package-lock.yml",
        "dbt_packages",
    ):
        _replace_with_link(dbt_root / entry, overlay / entry)
    _replace_with_link(run_dir / "seeds", overlay / "seeds")
    return overlay


def _replace_with_link(source: Path, destination: Path) -> None:
    if not source.exists():
        return
    if destination.is_symlink() and destination.resolve() == source.resolve():
        return
    if destination.is_symlink() or destination.is_file():
        destination.unlink()
    elif destination.exists():
        shutil.rmtree(destination)
    destination.symlink_to(source, target_is_directory=source.is_dir())


def build_command(
    config_path: Path,
    database_path: Path,
    start_year: int,
    end_year: int,
    dbt_project_dir: Path,
) -> List[str]:
    years = f"{start_year}-{end_year}" if start_year != end_year else str(start_year)
    return [
        sys.executable,
        "-m",
        "planalign_cli",
        "simulate",
        years,
        "--config",
        os.fspath(config_path),
        "--database",
        os.fspath(database_path),
        "--dbt-project-dir",
        os.fspath(dbt_project_dir),
        "--verbose",
    ]


def build_env(
    project_root: Path,
    run_id: Optional[str] = None,
    database_path: Optional[Path] = None,
) -> Dict[str, str]:
    env = {
        "PYTHONPATH": str(project_root),
        "PYTHONIOENCODING": "utf-8",
        "PLANALIGN_STRUCTURED_TELEMETRY": "1",
        "PLANALIGN_ENTRY_POINT": "studio",
        "TERM": "dumb",
        "NO_COLOR": "1",
        "FORCE_COLOR": "0",
        "COLUMNS": "200",
    }
    if run_id is not None:
        env["PLANALIGN_RUN_ID"] = run_id
    if database_path is not None:
        env["DATABASE_PATH"] = str(database_path)
    return build_child_env(env)


async def wait_for_ws_listener(telemetry_service: Any, run_id: str) -> None:
    waited = 0.0
    while waited < 5.0:
        if telemetry_service.has_listeners(run_id):
            return
        await asyncio.sleep(0.1)
        waited += 0.1


async def execute_run(
    *,
    run_dir: Path,
    start_year: int,
    end_year: int,
    total_years: int,
    run_id: str,
    update_run_status: Any,
    process_registry: ActiveProcessRegistry,
    log_writer: Optional[SimulationLogWriter] = None,
    provenance_recorder: Optional[ProvenanceRecorder] = None,
) -> tuple[SimulationOutputParser, datetime, float]:
    database = run_dir / DATABASE_FILENAME
    project = prepare_dbt_project(run_dir)
    root = Path(__file__).parents[3]
    command = build_command(
        run_dir / "config.yaml", database, start_year, end_year, project
    )
    process, lines = await create_subprocess(
        cmd=command,
        cwd=str(root),
        env=build_env(root, run_id, database),
        new_session=True,
    )
    process_registry.register(run_id, process)
    try:
        started = datetime.now()
        telemetry = get_telemetry_service()
        await wait_for_ws_listener(telemetry, run_id)
        telemetry.apply_update(
            run_id,
            progress=1,
            current_stage="INITIALIZATION",
            current_year=start_year,
            memory_mb=get_memory_mb(),
        )
        parser = SimulationOutputParser(start_year, total_years)
        output = await stream_output(
            process=process,
            lines=lines,
            run_id=run_id,
            parser=parser,
            total_years=total_years,
            started=started,
            telemetry=telemetry,
            update_run_status=update_run_status,
            process_registry=process_registry,
            log_writer=log_writer,
            provenance_recorder=provenance_recorder,
        )
        return_code = await wait_subprocess(process)
        await wait_for_process_tree(process, run_id)
        elapsed = (datetime.now() - started).total_seconds()
        if process_registry.is_cancelled(run_id):
            raise RuntimeError("Simulation cancelled by user")
        if return_code != 0:
            raise_subprocess_error(return_code, output)
        return parser, started, elapsed
    except BaseException:
        try:
            await cleanup_failed_process(process, run_id)
        except BaseException as cleanup_error:
            logger.warning(
                "Cleanup after failed simulation %s raised: %s",
                run_id,
                cleanup_error,
            )
        raise
    finally:
        process_registry.remove(run_id, process)


async def stream_output(
    *,
    process: Any,
    lines: Any,
    run_id: str,
    parser: SimulationOutputParser,
    total_years: int,
    started: datetime,
    telemetry: Any,
    update_run_status: Any,
    process_registry: ActiveProcessRegistry,
    log_writer: Optional[SimulationLogWriter],
    provenance_recorder: Optional[ProvenanceRecorder],
) -> List[str]:
    output: List[str] = []
    async for line in lines:
        if process_registry.is_cancelled(run_id):
            return output
        text = line.decode("utf-8", errors="replace").strip()
        if not text:
            continue
        output.append(text)
        output = output[-50:]
        severity = SimulationOutputParser.classify_line(text)
        if log_writer is not None:
            log_writer.write_line(severity, text)
        process_output_line(
            text,
            run_id,
            parser,
            total_years,
            started,
            telemetry,
            update_run_status,
            provenance_recorder,
        )
    return output


def process_output_line(
    line: str,
    run_id: str,
    parser: SimulationOutputParser,
    total_years: int,
    started: datetime,
    telemetry: Any,
    update_run_status: Any,
    provenance_recorder: Optional[ProvenanceRecorder],
) -> None:
    changes = parser.parse_line(line)
    level = SimulationOutputParser.classify_line(line)
    if changes.get("structured_record"):
        if provenance_recorder is not None:
            provenance_recorder.ingest_safely(changes["structured_record"])
        telemetry.apply_structured_record(run_id, changes["structured_record"])
    elif level in {"warning", "error"}:
        telemetry.add_log_milestone(run_id, level, line)
    elapsed = (datetime.now() - started).total_seconds()
    progress = parser.calculate_progress()
    update_run_status(
        run_id,
        progress=progress,
        current_year=parser.current_year,
        current_stage=parser.current_stage,
    )
    telemetry.apply_update(
        run_id,
        progress=progress,
        current_stage=parser.current_stage,
        current_year=parser.current_year,
        memory_mb=get_memory_mb(),
        events_generated=parser.events_generated,
        elapsed_seconds=elapsed,
        events_per_second=parser.events_generated / elapsed if elapsed > 0 else 0,
    )


def raise_subprocess_error(return_code: int, output: List[str]) -> None:
    context = "\n".join(output[-10:])
    raise RuntimeError(
        f"planalign simulate exited with code {return_code}. Last output:\n{context}"
    )
