"""FastAPI router for Fast Compensation Calibration (Feature 105).

Backs the Studio calibration panel. Calibration builds take minutes (optimize =
3-6 builds), so POST endpoints enqueue a background job and return a ``run_id``
immediately (202); clients poll ``GET /calibration/runs/{run_id}`` for status
and results (issue #380). Every calibration request targets a workspace and
copies a completed provenance-matched run to a disposable isolated database.
The shared development database is neither read nor written.
"""

from __future__ import annotations

import logging
import json
import shutil
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional

import duckdb
import yaml  # type: ignore[import]
from fastapi import APIRouter, Depends, HTTPException
from pydantic import Field

from planalign_orchestrator.calibration_optimizer import (
    SHARED_PAY_SCALE_REQUIRED,
    AutoCalibrationSettings,
)
from planalign_orchestrator.calibration_runner import (
    CalibrationParameterSet,
    CalibrationRun,
    require_base_tables,
)
from planalign_orchestrator.calibration_worker import WorkerRequest
from planalign_orchestrator.exceptions import ConfigurationError
from planalign_core.duckdb_access import ResultDatabaseAccessError
from planalign_api.services.calibration_temp import (
    create_calibration_temp_dir,
    remove_calibration_scratch,
)
from planalign_api.services.provenance.capture import (
    CaptureError,
    config_fingerprint,
    sha256_file,
)
from planalign_api.services.path_guard import CensusOutsideWorkspaceError
from planalign_api.services.simulation.run_execution import resolve_census_with_fallback

from ..config import APISettings, get_settings
from ..models.calibration import (
    CalibrationContext,
    CalibrationJob,
    CalibrationRunSummary,
)
from ..services.calibration_jobs import (
    CalibrationQueueFullError,
    get_job_runner,
    get_job_store,
)
from ..services.simulation.run_slots import queue_capacity_exceeded
from ..models.scenario import Scenario
from ..models.studio_config import validate_studio_config
from ..services.current_result import CurrentResultIntegrityError
from ..services.sql_security import SQLSecurityError
from ..storage.workspace_storage import WorkspaceStorage
from ..models.base import APIModel

logger = logging.getLogger(__name__)

router = APIRouter()


def get_storage(settings: APISettings = Depends(get_settings)) -> WorkspaceStorage:
    """Dependency to get workspace storage."""
    return WorkspaceStorage(settings.workspaces_root)


# ---------------------------------------------------------------------------
# Request/response models
# ---------------------------------------------------------------------------


class CalibrationRunRequest(APIModel):
    """Request body for POST /api/calibration/run (contracts/api-calibration.md)."""

    start_year: Optional[int] = Field(default=None, ge=2000)
    end_year: Optional[int] = Field(default=None, ge=2000)
    workspace_id: str = Field(
        ...,
        min_length=1,
        description=(
            "Target workspace whose base or scenario config (census, "
            "termination rates) is calibrated so the calibrated levers "
            "transfer to a full simulation of it."
        ),
    )
    scenario_id: Optional[str] = None
    params: CalibrationParameterSet = Field(default_factory=CalibrationParameterSet)


class CalibrationStartResponse(APIModel):
    """Acknowledgement that a calibration job was enqueued."""

    run_id: str
    status: Literal["queued"]


class AutoCalibrationRequest(APIModel):
    """Request body for POST /api/calibration/optimize.

    Set the two targets; the optimizer sets workforce growth directly (it is
    deterministic via E077) and searches until every annual avg-comp growth
    result is within tolerance of the compensation target.
    """

    start_year: Optional[int] = Field(default=None, ge=2000)
    end_year: Optional[int] = Field(default=None, ge=2000)
    workspace_id: str = Field(..., min_length=1)
    scenario_id: Optional[str] = None
    settings: AutoCalibrationSettings
    # Non-searched levers (age distribution, comp ranges) applied to every run.
    params: CalibrationParameterSet = Field(default_factory=CalibrationParameterSet)


class CalibrationApplyRequest(APIModel):
    """Exact optimizer candidate and the target context it was evaluated in."""

    context: "CalibrationContext"
    best_params: CalibrationParameterSet
    target_comp_growth_pct: float = Field(ge=-100.0, le=100.0)
    # The run being applied, so its record can say so. A run that is unknown or
    # does not match is ignored rather than refused.
    run_id: Optional[str] = None


class CalibrationApplyOutcome(APIModel):
    scenario_id: str
    success: bool
    error: Optional[str] = None
    # Set when part of the candidate was left out, e.g. hire pay (#1398).
    note: Optional[str] = None


class CalibrationApplyResult(APIModel):
    workspace_updated: bool
    scenarios: List[CalibrationApplyOutcome]
    total_applied: int
    total_failed: int
    # The same kind of note for the workspace's own settings.
    workspace_note: Optional[str] = None


# Shown to the analyst as-is, so it names the Studio setting.
HIRE_PAY_SKIPPED = (
    "Hire pay vs. existing staff was not changed here because "
    "'Use these ranges for existing staff too' is off under New Hire; "
    "the other calibrated values were applied."
)


# ---------------------------------------------------------------------------
# Config materialization helpers
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _ResolvedTarget:
    config_path: Path
    database_path: Path
    context: CalibrationContext


def _effective_workspace_config(
    workspace_id: str,
    scenario_id: Optional[str],
    storage: WorkspaceStorage,
) -> Dict[str, Any]:
    """Resolve a scenario or the API-only workspace baseline when no scenario is set."""
    workspace = storage.get_workspace(workspace_id)
    if workspace is None:
        raise HTTPException(
            status_code=404, detail=f"Workspace {workspace_id} not found"
        )
    if scenario_id:
        config = storage.get_merged_config(workspace_id, scenario_id)
        if config is None:
            raise HTTPException(
                status_code=404,
                detail=f"Scenario {scenario_id} not found in workspace {workspace_id}",
            )
    else:
        config = workspace.base_config or {}
    try:
        validate_studio_config(config)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return dict(config)


def _canonical_census(
    config: Dict[str, Any], workspace_id: str, storage: WorkspaceStorage
) -> Path:
    configured = (config.get("setup") or {}).get("census_parquet_path")
    if not configured:
        raise HTTPException(
            status_code=409,
            detail="The target workspace has no uploaded census. Upload one before calibration.",
        )
    try:
        resolved = resolve_census_with_fallback(storage, str(configured), workspace_id)
    except SQLSecurityError as exc:
        detail = (
            "The configured census is not an uploaded artifact in the active workspace."
            if isinstance(exc, CensusOutsideWorkspaceError)
            or "outside allowed" in str(exc)
            else str(exc)
        )
        raise HTTPException(status_code=409, detail=detail) from exc
    if resolved is None or not resolved.is_file():
        raise HTTPException(
            status_code=409,
            detail="The target workspace census is missing. Upload it again before calibration.",
        )
    census = resolved.resolve()
    workspace_root = storage._workspace_path(workspace_id).resolve()
    if not census.is_relative_to(workspace_root):
        raise HTTPException(
            status_code=409,
            detail="The configured census is not an uploaded artifact in the active workspace.",
        )
    config["setup"] = {
        **(config.get("setup") or {}),
        "census_parquet_path": str(census),
    }
    return census


def _effective_horizon(
    config: Dict[str, Any],
    start_year: Optional[int],
    end_year: Optional[int],
    *,
    require_multi_year: bool = False,
) -> tuple[int, int]:
    simulation = config.setdefault("simulation", {})
    start = start_year if start_year is not None else simulation.get("start_year")
    end = end_year if end_year is not None else simulation.get("end_year")
    if start is None or end is None:
        raise HTTPException(
            status_code=422,
            detail="The target config must define simulation.start_year and simulation.end_year",
        )
    if int(end) < int(start):
        raise HTTPException(status_code=422, detail="end_year must be >= start_year")
    if require_multi_year and int(end) <= int(start):
        raise HTTPException(
            status_code=422,
            detail="Auto-calibration needs at least a two-year range to "
            "measure year-over-year growth",
        )
    simulation["start_year"] = int(start)
    simulation["end_year"] = int(end)
    return int(start), int(end)


def _manifest_matches(
    manifest_path: Path,
    *,
    workspace_id: str,
    expected_config: str,
    expected_census: str,
    expected_seed: int,
    start_year: int,
    end_year: int,
) -> tuple[bool, Optional[str]]:
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        identity = manifest["run_identity"]
        matches = (
            manifest.get("capture_state") == "completed"
            and identity.get("workspace_id") == workspace_id
            and identity.get("intended_start_year") == start_year
            and identity.get("intended_end_year") == end_year
            and (manifest.get("configuration") or {}).get("fingerprint")
            == expected_config
            and manifest.get("random_seed") == expected_seed
            and (manifest.get("census_input") or {}).get("sha256") == expected_census
        )
        return matches, str(manifest.get("run_id")) if matches else None
    except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError):
        return False, None


def _matching_source(
    workspace_id: str,
    scenario_id: Optional[str],
    storage: WorkspaceStorage,
    *,
    config_hash: str,
    census_hash: str,
    seed: int,
    start_year: int,
    end_year: int,
) -> tuple[str, str, Path]:
    scenarios: List[Optional[Scenario]] = (
        [storage.get_scenario(workspace_id, scenario_id)]
        if scenario_id
        else list(storage.list_scenarios(workspace_id))
    )
    for scenario in scenarios:
        if scenario is None:
            continue
        try:
            read_context = storage.get_scenario_read_context(workspace_id, scenario.id)
        except (CurrentResultIntegrityError, OSError, ValueError):
            continue
        database = read_context.database_path
        run_id = read_context.result_run_id
        if database is None or run_id is None:
            continue
        manifest = database.parent / "provenance.json"
        matches, manifest_run_id = _manifest_matches(
            manifest,
            workspace_id=workspace_id,
            expected_config=config_hash,
            expected_census=census_hash,
            expected_seed=seed,
            start_year=start_year,
            end_year=end_year,
        )
        if matches and manifest_run_id == str(run_id):
            return scenario.id, str(run_id), database
    raise HTTPException(
        status_code=409,
        detail=(
            "No completed simulation matches this workspace census, target config, "
            "seed, and horizon. Run the target scenario successfully, then calibrate."
        ),
    )


def _materialize_target(
    request: CalibrationRunRequest | AutoCalibrationRequest,
    storage: WorkspaceStorage,
    *,
    require_multi_year: bool = False,
) -> _ResolvedTarget:
    config = _effective_workspace_config(
        request.workspace_id, request.scenario_id, storage
    )
    census = _canonical_census(config, request.workspace_id, storage)
    start_year, end_year = _effective_horizon(
        config,
        request.start_year,
        request.end_year,
        require_multi_year=require_multi_year,
    )
    seed = int((config.get("simulation") or {}).get("random_seed", 42))
    config_hash = config_fingerprint(config)
    census_hash, _ = sha256_file(census)
    source_scenario, source_run, source_database = _matching_source(
        request.workspace_id,
        request.scenario_id,
        storage,
        config_hash=config_hash,
        census_hash=census_hash,
        seed=seed,
        start_year=start_year,
        end_year=end_year,
    )
    _require_queue_capacity()
    work_dir = create_calibration_temp_dir()
    config_file = work_dir / "calibration_config.yaml"
    try:
        _write_temp_config(config, config_file)
        database_file = _copy_calibration_database(source_database, work_dir)
    except OSError:
        _remove_temp_config(config_file)
        raise HTTPException(
            status_code=409,
            detail="The matched simulation database could not be copied for calibration.",
        )
    try:
        # Check the copy calibration will use, so nothing changes in between.
        _require_calibration_source(database_file)
    except HTTPException:
        _remove_temp_config(config_file)
        raise
    return _ResolvedTarget(
        config_path=config_file,
        database_path=database_file,
        context=CalibrationContext(
            workspace_id=request.workspace_id,
            scenario_id=request.scenario_id,
            source_scenario_id=source_scenario,
            source_run_id=source_run,
            config_fingerprint=config_hash,
            census_fingerprint=census_hash,
            random_seed=seed,
            start_year=start_year,
            end_year=end_year,
        ),
    )


def _write_temp_config(config: Dict[str, Any], target: Path) -> None:
    with target.open("w", encoding="utf-8") as stream:
        yaml.safe_dump(config, stream, default_flow_style=False)


def _require_calibration_source(database: Path) -> None:
    """Check, on a locked connection, that calibration may read ``database``."""
    try:
        require_base_tables(database)
    except (ConfigurationError, ResultDatabaseAccessError) as exc:
        logger.warning("Calibration source %s refused: %s", database, exc)
        raise HTTPException(
            status_code=409,
            detail="The matched simulation database cannot be used for calibration.",
        ) from exc
    except duckdb.Error as exc:  # locked, or not yet fully written
        logger.warning("Calibration source %s unreadable: %s", database, exc)
        raise HTTPException(
            status_code=409,
            detail=(
                "The matched simulation database is busy or could not be read. "
                "Try again shortly."
            ),
        ) from exc


def _copy_calibration_database(source: Path, work_dir: Path) -> Path:
    target = work_dir / "calibration.duckdb"
    shutil.copyfile(source, target)
    return target


def _remove_temp_config(path: Optional[Path]) -> None:
    """Delete the job's private scratch directory holding this config."""
    if path is None:
        return
    try:
        remove_calibration_scratch(path)
    except OSError as e:
        logger.warning("Could not remove temp calibration config %s: %s", path, e)


def _remove_temp_database(path: Optional[Path]) -> None:
    """Remove only the disposable database (and its job directory) made here."""
    if path is None:
        return
    try:
        remove_calibration_scratch(path)
    except OSError as e:
        logger.warning("Could not remove temporary calibration database: %s", e)


def _has_raise_budget(compensation: Dict[str, Any]) -> bool:
    return any(
        compensation.get(key) is not None
        for key in ("raise_budget", "raise_budget_percent")
    )


def _merge_raise_budget(
    compensation: Dict[str, Any], params: CalibrationParameterSet, has_budget: bool
) -> None:
    """A set raise budget overrides merit and COLA on load, so it must carry them."""
    if has_budget and params.merit_budget is not None:
        total = params.merit_budget + (params.cola_rate or 0.0)
        compensation["raise_budget"] = total
        compensation["raise_budget_percent"] = _without_noise(total * 100)


def _without_noise(percent: float) -> float:
    """Drop binary noise from a percent: 0.034 * 100 is 3.4000000000000004."""
    return round(percent, 10)


def _merge_calibration_candidate(
    config: Dict[str, Any],
    request: CalibrationApplyRequest,
    inherited_budget: bool = False,
) -> Dict[str, Any]:
    """Persist the evaluated candidate's rates exactly; only the percent copies
    of those rates drop binary noise (see ``_without_noise``)."""
    merged = deepcopy(config)
    params = request.best_params
    simulation = merged.setdefault("simulation", {})
    simulation["start_year"] = request.context.start_year
    simulation["end_year"] = request.context.end_year
    if params.workforce_growth_rate is not None:
        simulation["target_growth_rate"] = params.workforce_growth_rate

    compensation = merged.setdefault("compensation", {})
    # The optimizer reports the target as rate * 100.
    compensation["target_compensation_growth_percent"] = _without_noise(
        request.target_comp_growth_pct
    )
    # Scenario overrides inherit the workspace's budget without repeating it.
    has_budget = inherited_budget or _has_raise_budget(compensation)
    for field in ("cola_rate", "merit_budget", "promotion_increase"):
        value = getattr(params, field)
        # Saved merit and COLA set a budget's shape, so the budget alone moves.
        if value is not None and not (has_budget and field != "promotion_increase"):
            compensation[field] = value
            compensation[f"{field}_percent"] = _without_noise(value * 100)
    _merge_raise_budget(compensation, params, has_budget)

    workforce = merged.setdefault("workforce", {})
    for field in ("total_termination_rate", "new_hire_termination_rate"):
        value = getattr(params, field)
        if value is not None:
            workforce[field] = value

    new_hire = merged.get("new_hire") or {}
    merged["new_hire"] = new_hire
    if params.new_hire_salary_growth_rate is not None:
        new_hire["salary_growth_rate"] = params.new_hire_salary_growth_rate
    if params.new_hire_age_distribution is not None:
        new_hire["age_distribution"] = params.new_hire_age_distribution
    if params.job_level_compensation is not None:
        new_hire["job_level_compensation"] = params.job_level_compensation
    if params.hire_pay_ratio is not None:
        new_hire["hire_pay_ratio"] = params.hire_pay_ratio
    return merged


def _shared_scale_on(config: Dict[str, Any]) -> bool:
    return bool((config.get("new_hire") or {}).get("shared_pay_scale"))


def _apply_to_base(
    base_config: Dict[str, Any], request: CalibrationApplyRequest
) -> tuple[Dict[str, Any], Optional[str]]:
    """Merge the candidate into the base; hire pay only with the shared scale on."""
    merged = _merge_calibration_candidate(base_config, request)
    if request.best_params.hire_pay_ratio is None or _shared_scale_on(merged):
        return merged, None
    # A ratio without the shared scale fails validation, so none may remain.
    merged["new_hire"].pop("hire_pay_ratio", None)
    return merged, HIRE_PAY_SKIPPED


def _apply_to_scenario(
    storage: WorkspaceStorage,
    request: CalibrationApplyRequest,
    overrides: Dict[str, Any],
    inherited_budget: bool,
) -> tuple[Dict[str, Any], Optional[str]]:
    """Merge the candidate into overrides, judging hire pay on the merged config.

    When the scenario's shared scale is off, an inherited ratio is masked with
    an explicit null so the scenario's merged config stays valid.
    """
    merged = _merge_calibration_candidate(overrides, request, inherited_budget)
    ratio = request.best_params.hire_pay_ratio
    if ratio is None:
        return merged, None
    new_hire = merged["new_hire"]
    new_hire.pop("hire_pay_ratio", None)
    effective = (
        storage.merge_overrides(request.context.workspace_id, merged) or {}
    ).get("new_hire") or {}
    if effective.get("shared_pay_scale"):
        new_hire["hire_pay_ratio"] = ratio
        return merged, None
    if effective.get("hire_pay_ratio") is not None:
        new_hire["hire_pay_ratio"] = None
    return merged, HIRE_PAY_SKIPPED


@dataclass(frozen=True)
class _TargetIdentity:
    """What a calibration target resolves to now; decides if a run still applies."""

    config_fingerprint: str
    census_fingerprint: str
    random_seed: int
    start_year: int
    end_year: int

    def matches(self, context: CalibrationContext) -> bool:
        return (
            self.config_fingerprint == context.config_fingerprint
            and self.census_fingerprint == context.census_fingerprint
            and self.random_seed == context.random_seed
            and self.start_year == context.start_year
            and self.end_year == context.end_year
        )


def _current_identity(
    workspace_id: str, scenario_id: Optional[str], storage: WorkspaceStorage
) -> _TargetIdentity:
    config = _effective_workspace_config(workspace_id, scenario_id, storage)
    census = _canonical_census(config, workspace_id, storage)
    start, end = _effective_horizon(config, None, None)
    seed = int((config.get("simulation") or {}).get("random_seed", 42))
    census_hash, _ = sha256_file(census)
    return _TargetIdentity(
        config_fingerprint=config_fingerprint(config),
        census_fingerprint=census_hash,
        random_seed=seed,
        start_year=start,
        end_year=end,
    )


def _verify_apply_context(
    context: CalibrationContext, storage: WorkspaceStorage
) -> None:
    identity = _current_identity(context.workspace_id, context.scenario_id, storage)
    if not identity.matches(context):
        raise HTTPException(
            status_code=409,
            detail="The target config or census changed after calibration; run calibration again before applying.",
        )


def _identity_or_none(
    workspace_id: str, scenario_id: Optional[str], storage: WorkspaceStorage
) -> Optional[_TargetIdentity]:
    """The target's identity, or None when apply could not resolve it either."""
    try:
        return _current_identity(workspace_id, scenario_id, storage)
    except HTTPException as exc:  # deleted scenario, missing census, bad config
        reason: object = exc.detail
    except (
        CaptureError,
        OSError,
        ValueError,
        TypeError,
        KeyError,
        yaml.YAMLError,
    ) as exc:  # unreadable or malformed files on disk
        reason = type(exc).__name__
    logger.warning(
        "Calibration target %s/%s cannot be resolved: %s",
        workspace_id,
        scenario_id,
        reason,
    )
    return None


class _CurrentTargets:
    """Resolves each scenario of one workspace at most once, on first need."""

    def __init__(self, workspace_id: str, storage: WorkspaceStorage) -> None:
        self._workspace_id = workspace_id
        self._storage = storage
        self._identities: Dict[Optional[str], Optional[_TargetIdentity]] = {}

    def matches(self, job: CalibrationJob) -> Optional[bool]:
        """Whether apply would accept ``job`` now; None without a result to apply."""
        if job.status != "completed" or job.context is None:
            return None
        if job.outcome is None or not job.outcome.results:
            return None
        scenario_id = job.context.scenario_id
        if scenario_id not in self._identities:
            self._identities[scenario_id] = _identity_or_none(
                self._workspace_id, scenario_id, self._storage
            )
        identity = self._identities[scenario_id]
        return identity is not None and identity.matches(job.context)


def _is_applied_run(job: CalibrationJob, request: CalibrationApplyRequest) -> bool:
    """Whether ``request`` carries exactly what this stored run solved."""
    return (
        job.kind == "optimize"
        and job.status == "completed"
        and job.outcome is not None
        and job.context == request.context
        and job.outcome.best_params == request.best_params
        and job.outcome.target_comp_growth_pct == request.target_comp_growth_pct
    )


def _record_applied(request: CalibrationApplyRequest) -> None:
    """Stamp the run a finished apply came from; never fails that apply."""
    if request.run_id is None:
        return
    store = get_job_store()
    job = store.load(request.run_id)
    if job is None or not _is_applied_run(job, request):
        logger.warning(
            "Calibration run %r does not match what was applied; not marked applied",
            request.run_id,
        )
        return
    try:
        store.update(job.run_id, applied_at=datetime.now())
    except (LookupError, OSError, ValueError):  # LookupError: pruned since load
        logger.warning(
            "Could not mark calibration run %s applied", job.run_id, exc_info=True
        )


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


def _require_queue_capacity() -> None:
    """Reject early before copying a large source database when the queue is full."""
    if queue_capacity_exceeded(get_job_runner().registry.queued_count()):
        raise HTTPException(
            status_code=429,
            detail=(
                "Too many calibration jobs are already queued. Wait for one "
                "to finish or cancel a queued job before starting another."
            ),
        )


def _enqueue(
    worker_request: WorkerRequest,
    target: _ResolvedTarget,
) -> CalibrationJob:
    """Persist the job and hand it to the runner; temp files never leak.

    Until ``JobRunner.start`` owns cleanup, a failed job-store write removes the
    materialized config and database here.
    """
    store = get_job_store()
    try:
        job = store.create(worker_request.kind)
        store.update(
            job.run_id, context=target.context, settings=worker_request.settings
        )
    except Exception:
        _remove_temp_config(target.config_path)
        _remove_temp_database(target.database_path)
        raise
    try:
        get_job_runner().start(
            job,
            worker_request,
            str(target.database_path),
            target.config_path,
            target.database_path,
        )
    except CalibrationQueueFullError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    return job


def _build_calibration_run(
    target: _ResolvedTarget, params: CalibrationParameterSet
) -> CalibrationRun:
    try:
        return CalibrationRun(
            start_year=target.context.start_year,
            end_year=target.context.end_year,
            config_path=target.config_path,
            database_path=target.database_path,
            params=params,
        )
    except ValueError as e:  # range ordering / param validation
        _remove_temp_config(target.config_path)
        _remove_temp_database(target.database_path)
        raise HTTPException(status_code=422, detail=str(e))


@router.post(
    "/calibration/run", response_model=CalibrationStartResponse, status_code=202
)
def run_calibration(
    request: CalibrationRunRequest,
    storage: WorkspaceStorage = Depends(get_storage),
) -> CalibrationStartResponse:
    """Enqueue a comp-only calibration run; poll /calibration/runs/{run_id}.

    Request validation still fails fast (404 unknown workspace, 422 bad
    range/params); build-time failures surface on the job record instead
    (409 prerequisite guard, 500 unexpected).
    """
    if (
        request.start_year is not None
        and request.end_year is not None
        and request.end_year < request.start_year
    ):
        raise HTTPException(status_code=422, detail="end_year must be >= start_year")
    target = _materialize_target(request, storage)
    run = _build_calibration_run(target, request.params)
    job = _enqueue(WorkerRequest(kind="run", run=run), target)
    return CalibrationStartResponse(run_id=job.run_id, status="queued")


def _require_shared_pay_scale(
    request: AutoCalibrationRequest, storage: WorkspaceStorage
) -> None:
    """Refuse horizon search up front when the scenario lacks the shared pay scale.

    Checked before the matching-run lookup, so an analyst isn't sent to re-run a
    scenario that would still fail. The worker keeps the same check as a backstop.
    """
    if request.settings.search_mode != "horizon":
        return
    config = _effective_workspace_config(
        request.workspace_id, request.scenario_id, storage
    )
    if not (config.get("new_hire") or {}).get("shared_pay_scale"):
        raise HTTPException(status_code=409, detail=SHARED_PAY_SCALE_REQUIRED)


@router.post(
    "/calibration/optimize", response_model=CalibrationStartResponse, status_code=202
)
def optimize_calibration(
    request: AutoCalibrationRequest,
    storage: WorkspaceStorage = Depends(get_storage),
) -> CalibrationStartResponse:
    """Enqueue an auto-calibration search; poll /calibration/runs/{run_id}.

    The search runs several fast comp-only builds (typically 3-6); expect a
    few minutes for a multi-year range.
    """
    if (
        request.start_year is not None
        and request.end_year is not None
        and request.end_year <= request.start_year
    ):
        raise HTTPException(
            status_code=422,
            detail="Auto-calibration needs at least a two-year range to "
            "measure year-over-year growth",
        )
    _require_shared_pay_scale(request, storage)
    target = _materialize_target(request, storage, require_multi_year=True)
    run = _build_calibration_run(target, request.params)
    job = _enqueue(
        WorkerRequest(kind="optimize", run=run, settings=request.settings),
        target,
    )
    return CalibrationStartResponse(run_id=job.run_id, status="queued")


@router.post("/calibration/apply", response_model=CalibrationApplyResult)
def apply_calibration(
    request: CalibrationApplyRequest,
    storage: WorkspaceStorage = Depends(get_storage),
) -> CalibrationApplyResult:
    """Apply the exact evaluated candidate to the workspace and its scenarios."""
    _verify_apply_context(request.context, storage)
    workspace = storage.get_workspace(request.context.workspace_id)
    assert workspace is not None
    inherited_budget = _has_raise_budget(
        workspace.base_config.get("compensation") or {}
    )
    base_config, workspace_note = _apply_to_base(workspace.base_config, request)
    workspace_updated = storage.update_workspace(
        request.context.workspace_id, base_config=base_config
    )
    if workspace_updated is None:
        raise HTTPException(status_code=404, detail="Workspace not found")

    outcomes: List[CalibrationApplyOutcome] = []
    for scenario in storage.list_scenarios(request.context.workspace_id):
        try:
            overrides, note = _apply_to_scenario(
                storage, request, scenario.config_overrides or {}, inherited_budget
            )
            updated = storage.update_scenario(
                request.context.workspace_id,
                scenario.id,
                config_overrides=overrides,
            )
            if updated is None:
                raise LookupError("scenario no longer exists")
            outcomes.append(
                CalibrationApplyOutcome(
                    scenario_id=scenario.id, success=True, note=note
                )
            )
        except Exception:
            logger.exception("Calibration apply failed for scenario %s", scenario.id)
            outcomes.append(
                CalibrationApplyOutcome(
                    scenario_id=scenario.id,
                    success=False,
                    error="Scenario update failed",
                )
            )
    applied = sum(outcome.success for outcome in outcomes)
    if applied == len(outcomes):
        _record_applied(request)
    return CalibrationApplyResult(
        workspace_updated=True,
        scenarios=outcomes,
        total_applied=applied,
        total_failed=len(outcomes) - applied,
        workspace_note=workspace_note,
    )


@router.get("/calibration/runs", response_model=List[CalibrationRunSummary])
def list_calibration_runs(
    workspace_id: str,
    scenario_id: Optional[str] = None,
    storage: WorkspaceStorage = Depends(get_storage),
) -> List[CalibrationRunSummary]:
    """List a workspace's retained calibration runs, newest first."""
    known_id = storage.find_workspace_id(workspace_id)
    if known_id is None or storage.get_workspace(known_id) is None:
        raise HTTPException(
            status_code=404, detail=f"Workspace {workspace_id} not found"
        )
    jobs = [
        job
        for job in get_job_store().list_jobs()
        if job.context is not None
        and job.context.workspace_id == known_id
        and (scenario_id is None or job.context.scenario_id == scenario_id)
    ]
    jobs.sort(key=lambda job: (job.created_at, job.run_id), reverse=True)
    targets = _CurrentTargets(known_id, storage)
    return [CalibrationRunSummary.from_job(job, targets.matches(job)) for job in jobs]


@router.get("/calibration/runs/{run_id}", response_model=CalibrationJob)
def get_calibration_run(run_id: str) -> CalibrationJob:
    """Poll a calibration job: status, then results/outcome or error."""
    job = get_job_store().load(run_id)
    if job is None:
        raise HTTPException(
            status_code=404, detail=f"Calibration run {run_id} not found"
        )
    return job


@router.post("/calibration/runs/{run_id}/cancel", response_model=CalibrationJob)
def cancel_calibration_run(run_id: str) -> CalibrationJob:
    """Stop a queued/running job, or return its already committed outcome."""
    get_calibration_run(run_id)
    get_job_runner().cancel(run_id)
    return get_calibration_run(run_id)
