"""Simulation execution endpoints."""

import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from typing import Any, Dict, Iterator, List, Optional

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    HTTPException,
    Query,
    Request,
    status,
)
from fastapi.responses import FileResponse

from planalign_core.path_ids import is_unlinked_within

from ..auth import request_session_id
from ..config import APISettings, get_settings
from ..errors import sanitize_error
from ..models.simulation import (
    ActiveSimulationsResponse,
    Artifact,
    LogPage,
    RunDetails,
    RunRequest,
    RunSummary,
    RunTelemetryResponse,
    SimulationLogLine,
    SimulationResults,
    SimulationRun,
)
from ..services.telemetry_service import get_telemetry_service
from ..services.current_result import (
    CurrentResultIntegrityError,
    RunNotFoundError,
    RUN_METADATA_FILENAME,
    RunPathError,
    resolve_run_directory,
    resolve_scenario_read_context,
)
from ..services.path_guard import is_safe_path_component
from ..storage.workspace_storage import WorkspaceStorage
from ..models.run_health import RunHealthReport
from ..models.scenario import Scenario
from ..models.studio_config import validate_studio_config
from ..services.scenario_pack import resolve_scenario_pack
from ..services.seed_config_validator import (
    describe_seed_errors,
    validate_seed_configs,
)
from ..models.workspace import Workspace
from ..models.census_tie_out import CensusTieOut
from ..services.census_tie_out import CensusTieOutService
from ..services.run_health import TieOutLoader, build_run_health, with_census_tie_out
from ..services.simulation_service import SimulationService
from ..services.simulation.result_handlers import find_results_export
from ..services.artifact_tickets import create_artifact_ticket
from ..services.client_paths import (
    redact_server_paths,
    relative_to_root,
    workspace_paths,
)
from ..constants import ARTIFACT_TYPE_MAP, MEDIA_TYPE_MAP

router = APIRouter()

# Import for logging
import logging  # noqa: E402

logger = logging.getLogger(__name__)


def get_storage(settings: APISettings = Depends(get_settings)) -> WorkspaceStorage:
    """Dependency to get workspace storage."""
    return WorkspaceStorage(settings.workspaces_root)


def get_simulation_service(
    storage: WorkspaceStorage = Depends(get_storage),
) -> SimulationService:
    """Dependency to get simulation service."""
    return SimulationService(storage)


# In-memory store for active runs (would use Redis in production)
_active_runs: Dict[str, SimulationRun] = {}
_active_runs_lock = RLock()
_NON_TERMINAL_RUN_STATUSES = {"pending", "queued", "running"}
_TERMINAL_RUN_STATUSES = {"completed", "failed", "cancelled"}


def _active_runs_snapshot() -> tuple[SimulationRun, ...]:
    """Return an immutable, detached view of the in-memory run registry."""
    with _active_runs_lock:
        return tuple(run.model_copy(deep=True) for run in _active_runs.values())


def _get_active_run(run_id: str) -> Optional[SimulationRun]:
    """Return a detached run snapshot, if it is still registered."""
    with _active_runs_lock:
        run = _active_runs.get(run_id)
        return run.model_copy(deep=True) if run is not None else None


def _register_active_run(run: SimulationRun) -> None:
    """Add a run to the registry under its synchronization lock."""
    with _active_runs_lock:
        _active_runs[run.id] = run


def _update_active_run(run_id: str, **updates: Any) -> None:
    """Update a run and evict it once terminal status is published."""
    with _active_runs_lock:
        run = _active_runs.get(run_id)
        if run is None:
            return
        for key, value in updates.items():
            if hasattr(run, key):
                setattr(run, key, value)
        if run.status in _TERMINAL_RUN_STATUSES:
            _active_runs.pop(run_id, None)


def _find_active_run(
    scenario_id: str, statuses: Optional[set[str]] = None
) -> Optional[SimulationRun]:
    """Find a scenario run using one lock-protected registry snapshot."""
    target_statuses = _NON_TERMINAL_RUN_STATUSES if statuses is None else statuses
    return next(
        (
            run
            for run in _active_runs_snapshot()
            if run.scenario_id == scenario_id and run.status in target_statuses
        ),
        None,
    )


def get_active_run_count() -> int:
    """Return the count of running runs from a synchronized snapshot."""
    return sum(run.status == "running" for run in _active_runs_snapshot())


def get_queued_run_count() -> int:
    """Return the count of runs waiting for a simulation slot."""
    return sum(run.status in ("pending", "queued") for run in _active_runs_snapshot())


def is_run_registered(run_id: str) -> bool:
    """Whether a run is still live; cancelled and finished runs are evicted."""
    with _active_runs_lock:
        return run_id in _active_runs


def release_run(run_id: str) -> None:
    """Drop a run from the registry once its caller is done with it."""
    with _active_runs_lock:
        _active_runs.pop(run_id, None)


def reserve_run(
    storage: WorkspaceStorage, workspace_id: str, run: SimulationRun
) -> bool:
    """Register a run as queued unless its scenario already has an active run.

    Check and reserve together so concurrent requests cannot queue duplicate
    runs for the same scenario. The scenario is re-read under the lock because
    an earlier copy may predate another request's status transition.
    """
    with _active_runs_lock:
        scenario = storage.get_scenario(workspace_id, run.scenario_id)
        if scenario is None or scenario.status in _NON_TERMINAL_RUN_STATUSES:
            return False
        if any(
            active.scenario_id == run.scenario_id
            and active.status in _NON_TERMINAL_RUN_STATUSES
            for active in _active_runs_snapshot()
        ):
            return False
        _register_active_run(run)
        storage.update_scenario_status(workspace_id, run.scenario_id, "queued", run.id)
    get_telemetry_service().discard_scenario(run.scenario_id)
    return True


def _find_scenario_and_workspace(
    storage: WorkspaceStorage, scenario_id: str
) -> tuple[Optional[Workspace], Optional[Scenario]]:
    """Find a scenario and its workspace by scenario_id.

    Args:
        storage: The workspace storage instance
        scenario_id: The scenario identifier to find

    Returns:
        Tuple of (workspace, scenario) or (None, None) if not found
    """
    workspace_id = storage.find_workspace_id_for_scenario(scenario_id)
    if workspace_id is None:
        return None, None

    scenario = storage.get_scenario(workspace_id, scenario_id)
    if scenario is None:
        return None, None

    return storage.get_workspace(workspace_id), scenario


@router.post("/{scenario_id}/run", response_model=SimulationRun)
def start_simulation(
    scenario_id: str,
    request: RunRequest = RunRequest(),
    background_tasks: BackgroundTasks = BackgroundTasks(),
    storage: WorkspaceStorage = Depends(get_storage),
    simulation_service: SimulationService = Depends(get_simulation_service),
) -> SimulationRun:
    """
    Start a simulation run for a scenario.

    The simulation runs in the background. Use the status endpoint or
    WebSocket to monitor progress.
    """
    workspace, scenario = _find_scenario_and_workspace(storage, scenario_id)
    if not scenario or not workspace:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Scenario {scenario_id} not found",
        )
    workspace_id = workspace.id

    # Get merged config
    config = storage.get_merged_config(workspace_id, scenario_id)
    if not config:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to load scenario configuration",
        )
    _check_run_config(config, storage._scenario_path(workspace_id, scenario_id))

    # Create run record
    run_id = str(uuid.uuid4())

    # E091: Extract year range from merged config with debug logging
    sim_config = config.get("simulation", {})
    start_year = int(sim_config.get("start_year", 2025))
    end_year = int(sim_config.get("end_year", 2027))
    logger.info(f"E091: Merged config simulation section: {sim_config}")
    logger.info(f"E091: Year range from config: {start_year}-{end_year}")

    run = SimulationRun(
        id=run_id,
        scenario_id=scenario_id,
        status="pending",
        progress=0,
        current_stage="INITIALIZATION",
        current_year=start_year,
        total_years=end_year - start_year + 1,
        started_at=datetime.now(),
    )

    if not reserve_run(storage, workspace_id, run):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Scenario {scenario_id} already has an active run",
        )

    # Start simulation in background
    background_tasks.add_task(
        simulation_service.execute_simulation,
        workspace_id,
        scenario_id,
        run_id,
        config,
        request.resume_from_checkpoint,
    )

    return run


@router.get("/{scenario_id}/run/status", response_model=SimulationRun)
def get_run_status(
    scenario_id: str,
    storage: WorkspaceStorage = Depends(get_storage),
) -> SimulationRun:
    """
    Get the status of the current or last simulation run.
    """
    _, scenario = _find_scenario_and_workspace(storage, scenario_id)
    if not scenario:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Scenario {scenario_id} not found",
        )

    if scenario.last_run_id:
        active_run = _get_active_run(scenario.last_run_id)
        if active_run is not None:
            return active_run

    # Feature 094 (T020): report the persisted scenario status faithfully —
    # never fabricate completed/100% for scenarios that failed or never ran.
    persisted = (
        scenario.status
        if scenario.status in ("running", "completed", "failed", "cancelled")
        else "pending"
    )
    return SimulationRun(
        id=scenario.last_run_id or "unknown",
        scenario_id=scenario_id,
        status=persisted,
        progress=100 if persisted == "completed" else 0,
        started_at=scenario.last_run_at or datetime.now(timezone.utc),
        completed_at=(
            scenario.last_run_at
            if persisted in ("completed", "failed", "cancelled")
            else None
        ),
    )


@router.get("/{scenario_id}/run/telemetry", response_model=RunTelemetryResponse)
def get_run_telemetry(
    scenario_id: str,
    storage: WorkspaceStorage = Depends(get_storage),
) -> RunTelemetryResponse:
    """Full run telemetry snapshot (feature 094).

    Canonical state for page-refresh restore and the degraded polling
    fallback. Reads only in-memory state — never touches the scenario
    DuckDB, so it is always safe to call during a run.
    """
    _, scenario = _find_scenario_and_workspace(storage, scenario_id)
    if not scenario:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Scenario {scenario_id} not found",
        )

    telemetry = get_telemetry_service()
    snapshot = telemetry.get_snapshot_for_scenario(scenario_id)
    if snapshot is not None:
        registry_run = _get_active_run(snapshot.run_id)
        return RunTelemetryResponse(
            run={
                "run_id": snapshot.run_id,
                "status": snapshot.status,
                "error_message": registry_run.error_message if registry_run else None,
            },
            telemetry=snapshot,
        )

    # No in-memory state (no run since API start, or API restarted mid-run):
    # report status from the run registry / persisted scenario, telemetry null.
    run_id = scenario.last_run_id
    run = _get_active_run(run_id) if run_id else None
    if run is not None:
        return RunTelemetryResponse(
            run={
                "run_id": run_id,
                "status": run.status,
                "error_message": run.error_message,
            },
            telemetry=None,
        )

    persisted = (
        scenario.status
        if scenario.status in ("pending", "running", "completed", "failed", "cancelled")
        else "not_run"
    )
    return RunTelemetryResponse(
        run={"run_id": run_id, "status": persisted, "error_message": None},
        telemetry=None,
    )


@router.post("/{scenario_id}/run/cancel")
async def cancel_simulation(
    scenario_id: str,
    storage: WorkspaceStorage = Depends(get_storage),
    simulation_service: SimulationService = Depends(get_simulation_service),
) -> Dict[str, bool]:
    """
    Cancel a running simulation, or one still queued for a simulation slot.
    """
    # Use a detached snapshot while awaiting the subprocess, then publish the
    # terminal state through the lock-aware registry helper.
    run = _find_active_run(scenario_id, {"running"})
    if run is not None:
        run_id = run.id
        cancelled = await simulation_service.cancel_simulation(run_id)
        if not cancelled:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=(
                    f"No active subprocess found for run {run_id}; it may have "
                    "finished or the API was restarted"
                ),
            )

        _update_active_run(
            run_id,
            status="cancelled",
            completed_at=datetime.now(timezone.utc),
        )

        # Persisted scenario/run metadata remains the durable status source.
        workspace, scenario = _find_scenario_and_workspace(storage, scenario_id)
        if workspace and scenario:
            storage.update_scenario_status(workspace.id, scenario_id, "cancelled")

        get_telemetry_service().set_terminal(run_id, "cancelled")

        return {"success": True}

    queued = _find_active_run(scenario_id, {"pending", "queued"})
    if queued is not None:
        _cancel_queued_run(storage, scenario_id, queued.id)
        return {"success": True}

    raise HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail=(
            f"No running simulation found for scenario {scenario_id}; it may have "
            "finished or the API was restarted"
        ),
    )


def _cancel_queued_run(
    storage: WorkspaceStorage, scenario_id: str, run_id: str
) -> None:
    """Cancel a run still waiting for a slot; it never starts a subprocess.

    Evicting the run from the registry is what stops it: the slot wrapper in
    ``run_slots`` skips any run that is no longer registered. The run has no
    telemetry yet, so clients read the persisted ``cancelled`` status.
    """
    _update_active_run(
        run_id, status="cancelled", completed_at=datetime.now(timezone.utc)
    )
    workspace, scenario = _find_scenario_and_workspace(storage, scenario_id)
    if workspace and scenario:
        storage.update_scenario_status(workspace.id, scenario_id, "cancelled")


@router.post("/{scenario_id}/run/reset")
def reset_simulation_status(
    scenario_id: str,
    storage: WorkspaceStorage = Depends(get_storage),
) -> Dict[str, Any]:
    """Force reset a stuck simulation status."""
    workspace, scenario = _find_scenario_and_workspace(storage, scenario_id)
    if not scenario or not workspace:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Scenario {scenario_id} not found",
        )

    # Only allow reset if status is "running" or "queued"
    if scenario.status not in ("running", "queued"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Scenario status is '{scenario.status}', not stuck",
        )

    # Check if actually running (has active process)
    if scenario.last_run_id and _get_active_run(scenario.last_run_id) is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Simulation is actively running. Use cancel instead.",
        )

    # Reset the status
    previous_status = scenario.status
    storage.update_scenario_status(workspace.id, scenario_id, "failed", None)

    return {
        "success": True,
        "scenario_id": scenario_id,
        "previous_status": previous_status,
        "new_status": "failed",
        "message": "Simulation status reset from stuck state",
    }


@router.get("/{scenario_id}/runs", response_model=List[RunSummary])
def list_runs(
    scenario_id: str,
    storage: WorkspaceStorage = Depends(get_storage),
) -> List[RunSummary]:
    """
    List all runs for a scenario.
    """
    import json

    workspace, scenario = _find_scenario_and_workspace(storage, scenario_id)
    if not scenario or not workspace:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Scenario {scenario_id} not found",
        )

    # Get scenario path and look for runs
    scenario_path = storage._scenario_path(workspace.id, scenario_id)
    runs_path = scenario_path / "runs"

    runs: List[RunSummary] = []

    if runs_path.exists():
        for run_dir in sorted(runs_path.iterdir(), reverse=True):
            if run_dir.is_dir():
                metadata_file = run_dir / "run_metadata.json"
                if metadata_file.exists():
                    try:
                        with open(metadata_file) as f:
                            metadata = json.load(f)

                        # Count artifacts
                        artifact_count = sum(
                            1 for f in run_dir.iterdir() if f.is_file()
                        )

                        runs.append(
                            RunSummary(
                                id=run_dir.name,
                                scenario_id=scenario_id,
                                status=metadata.get("status", "completed"),
                                started_at=datetime.fromisoformat(
                                    metadata["started_at"]
                                ),
                                completed_at=(
                                    datetime.fromisoformat(metadata["completed_at"])
                                    if metadata.get("completed_at")
                                    else None
                                ),
                                duration_seconds=metadata.get("duration_seconds"),
                                start_year=metadata.get("start_year"),
                                end_year=metadata.get("end_year"),
                                total_events=metadata.get("events_generated"),
                                final_headcount=metadata.get("final_headcount"),
                                artifact_count=artifact_count,
                            )
                        )
                    except Exception as e:
                        logger.warning(
                            f"Error loading run metadata from {run_dir}: {e}"
                        )
                        continue

    # Legacy runs stored in the pre-run-archive `results/` folder are
    # intentionally not listed: the details/log endpoints require a canonical
    # run UUID and cannot address those entries. Migrate them to
    # `runs/<uuid>/` to restore access.

    # Sort all runs by started_at descending (most recent first)
    runs.sort(key=lambda r: r.started_at, reverse=True)

    return runs


def _config_for_client(
    storage: WorkspaceStorage, workspace_id: str, config: Any
) -> Optional[Dict[str, Any]]:
    """A run or scenario config with its census path relative to the workspace."""
    if not isinstance(config, dict):
        return None
    return workspace_paths(storage, workspace_id).config_for_client(config)


@router.get("/{scenario_id}/runs/{run_id}", response_model=RunDetails)
def get_run(
    scenario_id: str,
    run_id: str,
    storage: WorkspaceStorage = Depends(get_storage),
) -> RunDetails:
    """
    Get details for a specific run.
    """
    import json

    workspace, scenario = _find_scenario_and_workspace(storage, scenario_id)
    if not scenario or not workspace:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Scenario {scenario_id} not found",
        )

    scenario_path = storage._scenario_path(workspace.id, scenario_id)

    try:
        run_path = resolve_run_directory(scenario_path, run_id)
    except RunPathError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="run_id must be a canonical UUID",
        )
    except RunNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Run {run_id} not found",
        )
    canonical_run_id = run_path.name

    # Load run metadata
    metadata_file = run_path / "run_metadata.json"
    metadata = {}
    if metadata_file.exists():
        try:
            with open(metadata_file) as f:
                metadata = json.load(f)
        except Exception:
            pass

    # Load config used for this run
    config = None
    config_file = run_path / "config.yaml"
    if not config_file.exists():
        # Try scenario name pattern
        for candidate in run_path.glob("*_config.yaml"):
            config_file = candidate
            break

    if config_file.exists():
        try:
            import yaml  # type: ignore[import]  # types-PyYAML not in CI deps

            with open(config_file) as config_fh:
                config = yaml.safe_load(config_fh)
        except Exception:
            pass

    # List artifacts
    artifacts = []
    for file_path in run_path.iterdir():
        if file_path.is_file():
            stat = file_path.stat()
            artifacts.append(
                Artifact(
                    name=file_path.name,
                    type=_get_artifact_type(file_path.name),
                    size_bytes=stat.st_size,
                    path=f"runs/{canonical_run_id}/{file_path.name}",
                    created_at=datetime.fromtimestamp(stat.st_ctime),
                )
            )

    return RunDetails(
        id=canonical_run_id,
        scenario_id=scenario_id,
        scenario_name=scenario.name,
        workspace_id=workspace.id,
        workspace_name=workspace.name,
        status=metadata.get("status", "completed"),
        started_at=(
            datetime.fromisoformat(metadata["started_at"])
            if metadata.get("started_at")
            else None
        ),
        completed_at=(
            datetime.fromisoformat(metadata["completed_at"])
            if metadata.get("completed_at")
            else None
        ),
        duration_seconds=metadata.get("duration_seconds"),
        start_year=metadata.get("start_year"),
        end_year=metadata.get("end_year"),
        total_years=metadata.get("total_years"),
        total_events=metadata.get("events_generated"),
        final_headcount=metadata.get("final_headcount"),
        participation_rate=metadata.get("participation_rate"),
        config=_config_for_client(storage, workspace.id, config),
        artifacts=sorted(artifacts, key=lambda a: a.name),
        error_message=_shown_error(metadata.get("error_message")),
    )


@router.get("/{scenario_id}/runs/{run_id}/logs", response_model=LogPage)
def get_run_logs(
    scenario_id: str,
    run_id: str,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=200, ge=1, le=500),
    severity: Optional[str] = Query(default=None),
    storage: WorkspaceStorage = Depends(get_storage),
) -> LogPage:
    """Get paginated log lines for a simulation run."""
    workspace, scenario = _find_scenario_and_workspace(storage, scenario_id)
    if not scenario or not workspace:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Scenario {scenario_id} not found",
        )

    scenario_path = storage._scenario_path(workspace.id, scenario_id)

    try:
        run_path = resolve_run_directory(scenario_path, run_id)
    except RunPathError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )
    except RunNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Run {run_id} not found",
        )
    canonical_run_id = run_path.name
    log_file = run_path / "simulation.log"

    active_run = _get_active_run(canonical_run_id)
    is_active = (
        active_run is not None and active_run.status in _NON_TERMINAL_RUN_STATUSES
    )

    if not log_file.exists():
        return LogPage(
            run_id=canonical_run_id,
            lines=[],
            total_lines=0,
            page=page,
            page_size=page_size,
            has_more=False,
            is_running=is_active,
            log_available=False,
        )

    lines = _parse_log_file(log_file)

    if severity:
        severity_upper = severity.upper()
        lines = [ln for ln in lines if ln.severity == severity_upper]

    total = len(lines)
    offset = (page - 1) * page_size
    page_lines = lines[offset : offset + page_size]

    return LogPage(
        run_id=canonical_run_id,
        lines=page_lines,
        total_lines=total,
        page=page,
        page_size=page_size,
        has_more=(offset + page_size) < total,
        is_running=is_active,
        log_available=True,
    )


@router.get("/{scenario_id}/runs/{run_id}/health", response_model=RunHealthReport)
def get_run_health(
    scenario_id: str,
    run_id: str,
    storage: WorkspaceStorage = Depends(get_storage),
) -> RunHealthReport:
    """Summarize archived validation outcomes for one specific run."""
    workspace, scenario = _find_scenario_and_workspace(storage, scenario_id)
    if not scenario or not workspace:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Scenario {scenario_id} not found",
        )

    scenario_path = storage._scenario_path(workspace.id, scenario_id)

    try:
        run_path = resolve_run_directory(scenario_path, run_id)
    except RunPathError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )
    except RunNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Run {run_id} not found",
        )
    report = build_run_health(scenario_id, run_path.name, run_path)
    return with_census_tie_out(
        report,
        _tie_out_loader(storage, workspace.id, scenario, scenario_path, report.run_id),
    )


@router.get("/{scenario_id}/run-health", response_model=RunHealthReport)
def get_scenario_run_health(
    scenario_id: str,
    storage: WorkspaceStorage = Depends(get_storage),
) -> RunHealthReport:
    """Summarize validation outcomes for the scenario's selected result run.

    The target run is resolved server-side from the atomic latest-success
    pointer, so a stale or replaced result can never present another
    run's validation evidence.
    """
    workspace, scenario = _find_scenario_and_workspace(storage, scenario_id)
    if not scenario or not workspace:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Scenario {scenario_id} not found",
        )

    scenario_path = storage._scenario_path(workspace.id, scenario_id)

    try:
        context = resolve_scenario_read_context(scenario_path, verify_database=False)
    except CurrentResultIntegrityError as exc:
        logger.warning("Current result integrity failure: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Current result integrity failure",
        ) from exc
    if context.result_run_id is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No completed result available for scenario {scenario_id}",
        )
    try:
        run_path = resolve_run_directory(scenario_path, str(context.result_run_id))
    except (RunPathError, RunNotFoundError) as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        )
    report = build_run_health(scenario_id, run_path.name, run_path)
    return with_census_tie_out(
        report,
        _tie_out_loader(storage, workspace.id, scenario, scenario_path, report.run_id),
    )


def _tie_out_loader(
    storage: WorkspaceStorage,
    workspace_id: str,
    scenario: Scenario,
    scenario_path: Path,
    run_id: str,
) -> TieOutLoader:
    """Tie out only the selected result run of the scenario marked as the
    current plan; any other scenario gets no line and its DB is not opened.

    That run is complete and its database is never written again (a new run
    gets its own directory), so the read-only open can't meet a writer's lock.
    The Overview panel shows the same run, which the Run Health line links to.
    """

    def load() -> Optional[CensusTieOut]:
        if not scenario.models_current_plan:
            return None
        context = resolve_scenario_read_context(scenario_path, verify_database=False)
        if str(context.result_run_id) != run_id:
            return None
        return CensusTieOutService(storage).get_tie_out(
            workspace_id, scenario.id, scenario.name
        )

    return load


def _shown_error(message: Optional[str]) -> Optional[str]:
    """A stored failure message, relabelled in case it predates redaction."""
    return redact_server_paths(message) if message else message


def _parse_log_file(log_file: Path) -> List[SimulationLogLine]:
    """Read simulation.log and return a list of SimulationLogLine objects."""
    from datetime import datetime, timezone

    lines: List[SimulationLogLine] = []
    try:
        raw = log_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return lines

    for seq, raw_line in enumerate(raw.splitlines(), start=1):
        raw_line = raw_line.strip()
        if not raw_line:
            continue
        try:
            # Format: 2025-01-15T10:30:00.123456Z [SEVERITY] message
            bracket_open = raw_line.index(" [")
            bracket_close = raw_line.index("] ", bracket_open)
            ts_str = raw_line[:bracket_open]
            sev = raw_line[bracket_open + 2 : bracket_close]
            msg = raw_line[bracket_close + 2 :]
            # Parse timestamp — strip trailing Z and add UTC
            ts_str_clean = ts_str.rstrip("Z")
            ts = datetime.fromisoformat(ts_str_clean).replace(tzinfo=timezone.utc)
            if sev not in ("INFO", "WARNING", "ERROR"):
                sev = "INFO"
        except (ValueError, IndexError):
            ts = datetime.now(timezone.utc)
            sev = "INFO"
            msg = raw_line

        lines.append(
            SimulationLogLine(
                sequence=seq,
                timestamp=ts,
                severity=sev,
                # Logs written before lines were redacted at the source.
                message=redact_server_paths(msg),
            )
        )

    return lines


@router.get("/{scenario_id}/results", response_model=SimulationResults)
def get_results(
    scenario_id: str,
    population: str = Query("all"),
    storage: WorkspaceStorage = Depends(get_storage),
    simulation_service: SimulationService = Depends(get_simulation_service),
) -> SimulationResults:
    """
    Get simulation results for a completed scenario.

    Will return results if either:
    - The scenario status is "completed", OR
    - There is a completed run in the run history
    """
    workspace, scenario = _find_scenario_and_workspace(storage, scenario_id)
    if not scenario or not workspace:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Scenario {scenario_id} not found",
        )

    # First check if results exist (this also validates scenario has completed runs)
    results = simulation_service.get_results(workspace.id, scenario_id, population)
    if results:
        return results

    # If no results and scenario status is not completed, return appropriate error
    if scenario.status != "completed":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Scenario {scenario_id} has not completed successfully (status: {scenario.status})",
        )

    raise HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail=f"Results not found for scenario {scenario_id}",
    )


@router.get("/{scenario_id}/results/export")
def export_results(
    scenario_id: str,
    format: str = "excel",
    storage: WorkspaceStorage = Depends(get_storage),
) -> FileResponse:
    """
    Export simulation results as Excel or CSV.

    Will attempt export if results files exist, regardless of scenario status.
    """
    workspace, scenario = _find_scenario_and_workspace(storage, scenario_id)
    if not scenario or not workspace:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Scenario {scenario_id} not found",
        )

    scenario_path = storage._scenario_path(workspace.id, scenario_id)

    if format == "excel":
        media_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        ext = "xlsx"
    else:
        media_type = "text/csv"
        ext = "csv"

    context = storage.get_scenario_read_context(workspace.id, scenario_id)
    selected_run_dir = (
        context.database_path.parent if context.database_path is not None else None
    )
    results_file = find_results_export(
        scenario_path, scenario.name, ext, selected_run_dir
    )

    if results_file and results_file.exists():
        return FileResponse(
            path=results_file,
            media_type=media_type,
            filename=f"{scenario.name}_results.{ext}",
        )

    raise HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail=f"Export file not found for scenario {scenario_id}. Run the simulation first to generate results.",
    )


@router.get(
    "/active",
    response_model=ActiveSimulationsResponse,
    summary="Get active simulation runs",
)
def get_active_simulations() -> ActiveSimulationsResponse:
    """Return all currently active simulation runs for page-refresh recovery."""
    return ActiveSimulationsResponse(active_runs=get_active_runs())


def get_active_runs() -> list:
    """Return all currently active simulation runs.

    Note: started_at is always present because SimulationRun requires it
    at creation time (see start_simulation endpoint).
    """
    return [
        {
            "run_id": run.id,
            "scenario_id": run.scenario_id,
            "status": run.status,
            "progress": run.progress,
            "current_stage": run.current_stage,
            "started_at": run.started_at.isoformat(),
        }
        for run in _active_runs_snapshot()
        if run.status in ("pending", "queued", "running")
    ]


def update_run_status(run_id: str, **updates: Any) -> None:
    """Update an active run's status (called by simulation service)."""
    _update_active_run(run_id, **updates)


def _get_artifact_type(filename: str) -> str:
    """Determine artifact type from filename."""
    ext = Path(filename).suffix.lower()
    return ARTIFACT_TYPE_MAP.get(ext, "other")


def _list_artifacts(scenario_path: Path) -> List[Artifact]:
    """List all artifacts in a scenario's results directory."""
    artifacts = []

    # Check results directory
    results_path = scenario_path / "results"
    if results_path.exists():
        for file_path in results_path.iterdir():
            if file_path.is_file():
                stat = file_path.stat()
                artifacts.append(
                    Artifact(
                        name=file_path.name,
                        type=_get_artifact_type(file_path.name),
                        size_bytes=stat.st_size,
                        path=f"results/{file_path.name}",
                        created_at=datetime.fromtimestamp(stat.st_ctime),
                    )
                )

    # Also check for files directly in scenario dir
    for file_path in scenario_path.iterdir():
        if file_path.is_file() and file_path.name != "metadata.json":
            stat = file_path.stat()
            artifacts.append(
                Artifact(
                    name=file_path.name,
                    type=_get_artifact_type(file_path.name),
                    size_bytes=stat.st_size,
                    path=file_path.name,
                    created_at=datetime.fromtimestamp(stat.st_ctime),
                )
            )

    return sorted(artifacts, key=lambda a: a.name)


def _run_metadata_paths(
    workspaces_root: Path, scenario_path: Path, last_run_id: Optional[str]
) -> Iterator[Path]:
    """Where a scenario's last run metadata may be, best first.

    The last run's folder, then the newest run folder, then the legacy
    ``results/`` folder. Linked or unreadable run folders are left out.
    """
    runs_dir = scenario_path / "runs"
    if last_run_id and is_safe_path_component(last_run_id):
        yield runs_dir / last_run_id / RUN_METADATA_FILENAME
    if is_unlinked_within(workspaces_root, runs_dir) and runs_dir.is_dir():
        try:
            run_dirs = sorted(
                (d for d in runs_dir.iterdir() if d.is_dir() and not d.is_symlink()),
                key=lambda d: d.stat().st_mtime,
                reverse=True,
            )
        except OSError:
            logger.warning("Skipping unreadable runs folder of %s", scenario_path.name)
            run_dirs = []
        for run_dir in run_dirs:
            yield run_dir / RUN_METADATA_FILENAME
    yield scenario_path / "results" / RUN_METADATA_FILENAME


def _read_run_metadata(
    workspaces_root: Path, scenario_path: Path, last_run_id: Optional[str]
) -> Optional[Dict[str, Any]]:
    """The first non-empty run metadata with no symlink on the way to it."""
    tried: set[Path] = set()
    for path in _run_metadata_paths(workspaces_root, scenario_path, last_run_id):
        if path in tried:
            continue
        tried.add(path)
        if not is_unlinked_within(workspaces_root, path) or not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            logger.warning("Skipping unreadable run metadata in %s", path.parent.name)
            continue
        if isinstance(data, dict) and data:
            return data
    return None


@router.get("/{scenario_id}/details", response_model=RunDetails)
def get_run_details(
    scenario_id: str,
    storage: WorkspaceStorage = Depends(get_storage),
) -> RunDetails:
    """
    Get detailed information about a scenario's last simulation run.

    Includes timing, configuration, artifacts, and results summary.
    """
    try:
        workspace, scenario = _find_scenario_and_workspace(storage, scenario_id)
        if not scenario or not workspace:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Scenario {scenario_id} not found",
            )

        # Get merged config
        config = storage.get_merged_config(workspace.id, scenario_id)

        # Get scenario path
        scenario_path = storage._scenario_path(workspace.id, scenario_id)

        run_metadata = _read_run_metadata(
            storage.workspaces_root, scenario_path, scenario.last_run_id
        )

        # Calculate duration - prefer metadata file, then active run
        duration_seconds = None
        started_at = scenario.last_run_at
        completed_at = None
        total_events = None

        error_message = None
        final_headcount_from_metadata = None
        if run_metadata:
            duration_seconds = run_metadata.get("duration_seconds")
            total_events = run_metadata.get("events_generated")
            final_headcount_from_metadata = run_metadata.get("final_headcount")
            error_message = _shown_error(run_metadata.get("error_message"))
            if run_metadata.get("started_at"):
                started_at = datetime.fromisoformat(run_metadata["started_at"])
            if run_metadata.get("completed_at"):
                completed_at = datetime.fromisoformat(run_metadata["completed_at"])
        elif scenario.last_run_at:
            # Check if still running
            if scenario.last_run_id:
                active_run = _get_active_run(scenario.last_run_id)
            else:
                active_run = None
            if active_run is not None:
                if active_run.started_at:
                    duration_seconds = (
                        datetime.now() - active_run.started_at
                    ).total_seconds()

        # Get simulation years from config
        sim_config = config.get("simulation", {}) if config else {}
        start_year = sim_config.get("start_year")
        end_year = sim_config.get("end_year")
        # Convert to int if they're strings
        if start_year is not None:
            start_year = int(start_year)
        if end_year is not None:
            end_year = int(end_year)
        total_years = (end_year - start_year + 1) if start_year and end_year else None

        # Get artifacts
        artifacts = _list_artifacts(scenario_path) if scenario_path.exists() else []

        # Get results summary if completed
        final_headcount = final_headcount_from_metadata  # Start with run_metadata value
        participation_rate = None

        if scenario.status == "completed" and scenario.results_summary:
            # Prefer results_summary values if available
            if scenario.results_summary.final_headcount:
                final_headcount = scenario.results_summary.final_headcount
            if not total_events:
                total_events = scenario.results_summary.total_events
            participation_rate = scenario.results_summary.participation_rate

        return RunDetails(
            id=scenario.last_run_id or "none",
            scenario_id=scenario_id,
            scenario_name=scenario.name,
            workspace_id=workspace.id,
            workspace_name=workspace.name,
            status=scenario.status if scenario.status != "not_run" else "not_run",
            started_at=started_at,
            completed_at=completed_at,  # Already set from run_metadata if available
            duration_seconds=duration_seconds,
            start_year=start_year,
            end_year=end_year,
            total_years=total_years,
            final_headcount=final_headcount,
            total_events=total_events,
            participation_rate=participation_rate,
            config=_config_for_client(storage, workspace.id, config),
            artifacts=artifacts,
            error_message=error_message,
            storage_path=(
                relative_to_root(scenario_path, storage._workspace_path(workspace.id))
                if scenario_path.exists()
                else None
            ),
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=sanitize_error(logger, "Internal server error"),
        ) from e


@router.post("/{scenario_id}/artifact-download-url/{artifact_path:path}")
def create_artifact_download_url(
    scenario_id: str,
    artifact_path: str,
    request: Request,
    storage: WorkspaceStorage = Depends(get_storage),
) -> dict[str, str]:
    """Authorize an artifact and issue a single-use, short-lived download URL."""
    download_artifact(scenario_id, artifact_path, storage)
    ticket = create_artifact_ticket(
        scenario_id, artifact_path, session_id=request_session_id(request)
    )
    return {"url": f"/api/artifact-download/{ticket}"}


@router.get("/{scenario_id}/artifacts/{artifact_path:path}")
def download_artifact(
    scenario_id: str,
    artifact_path: str,
    storage: WorkspaceStorage = Depends(get_storage),
) -> FileResponse:
    """
    Download a specific artifact file.
    """
    workspace, scenario = _find_scenario_and_workspace(storage, scenario_id)
    if not scenario or not workspace:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Scenario {scenario_id} not found",
        )

    scenario_path = storage._scenario_path(workspace.id, scenario_id)
    resolved_scenario_path = scenario_path.resolve()
    file_path = (scenario_path / artifact_path).resolve()

    try:
        file_path.relative_to(resolved_scenario_path)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Artifact {artifact_path} not found",
        )

    if file_path.exists() and file_path.is_file():
        # Determine media type
        ext = file_path.suffix.lower()
        media_type = MEDIA_TYPE_MAP.get(ext, "application/octet-stream")

        return FileResponse(
            path=file_path,
            media_type=media_type,
            filename=file_path.name,
        )

    raise HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail=f"Artifact {artifact_path} not found",
    )


def _check_run_config(config: Dict[str, Any], scenario_path: Path) -> None:
    """422 for a config or applied pack the run would refuse.

    A missing pack only warns, and the run reports that itself.
    """
    try:
        validate_studio_config(config)
        resolve_scenario_pack(scenario_path, warn=_ignore)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc
    seed_errors = validate_seed_configs(config)
    if seed_errors:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Invalid promotion hazard or band settings: "
            + describe_seed_errors(seed_errors),
        )


def _ignore(_message: str) -> None:
    """Drop a message the run itself reports."""
