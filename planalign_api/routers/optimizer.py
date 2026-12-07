"""FastAPI router for the plan-design optimizer (Roadmap 7/8, issue #461/#557).

Backs the Studio Optimizer panel. A search evaluates up to ``max_runs``
isolated scenario simulations (``planalign_optimizer.search.run_optimizer``),
so like calibration this takes minutes: POST endpoints enqueue a background
job and return a ``run_id`` immediately (202); clients poll
``GET /optimizer/runs/{run_id}`` for status and results.

Unlike calibration, a run cannot serialize on a lock: ``run_optimizer``
requires ``database_dir``/``output_dir`` to be empty *before* it starts, so a
second request targeting the same directory can never usefully wait its turn
-- it is rejected outright (409) via an in-memory directory reservation set
instead of calibration's per-DB ``threading.Lock`` queue.
"""

from __future__ import annotations

import logging
import re
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Coroutine, Dict, List, Literal, Optional
from uuid import uuid4

import yaml  # type: ignore[import]
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import Field, ValidationError, field_validator

from planalign_optimizer.baseline import load_baseline, stale_baseline_warning
from planalign_optimizer.design_space import sample_candidates
from planalign_optimizer.evaluate import (
    resolve_candidate_config,
    validate_levers_against_baseline,
)
from planalign_optimizer.export import write_exports
from planalign_optimizer.models import LeverValue, OptimizerRun, OptimizerSpec
from planalign_optimizer.paths import require_fresh_directory, resolve_output_paths
from planalign_optimizer.report import write_report
from planalign_optimizer.search import run_optimizer, seed_phase_count
from planalign_optimizer.spec_io import (
    OptimizerSpecError,
    dump_resolved_spec,
    parse_spec,
)
from planalign_orchestrator.config import SimulationConfig

from ..config import APISettings, get_settings
from ..errors import sanitize_job_error
from ..models.base import APIModel
from ..models.scenario import Scenario, ScenarioCreate
from ..models.studio_config import validate_studio_config
from ..services.client_paths import (
    redact_server_paths,
    relative_to_root,
    scenario_for_client,
)
from ..services.path_guard import (
    ProtectedPathError,
    PathGuardError,
    require_canonical_uuid,
    resolve_within_roots,
)
from ..services.seed_config_validator import (
    describe_seed_errors,
    validate_seed_configs,
)
from ..services.simulation.run_execution import resolve_census_path
from ..services.simulation.run_slots import (
    queue_capacity_exceeded,
    simulation_slot_sync,
)
from ..services.sql_security import SQLSecurityError
from ..storage.workspace_storage import WorkspaceStorage

logger = logging.getLogger(__name__)

# /optimizer/validate samples the full seed phase and returns at most this
# many of its first candidates. At the default run limit (200 runs -> 120
# seed candidates) the whole seed phase is returned.
OPTIMIZER_PREVIEW_MAX_CANDIDATES = 200
# Request field bounds. `parallel` is ignored by API runs; this only keeps it sane.
MAX_REQUEST_PARALLEL = 64
MAX_SPEC_YAML_CHARS = 256_000
MAX_REQUEST_BODY_BYTES = 1024 * 1024


def _check_content_length(value: Optional[str]) -> None:
    """Bound a POST body from its declared length, before it is read."""
    if value is None:
        raise HTTPException(
            status_code=status.HTTP_411_LENGTH_REQUIRED,
            detail="A Content-Length header is required",
        )
    if not value.isdigit():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid Content-Length header",
        )
    if int(value) > MAX_REQUEST_BODY_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"Request body must be at most {MAX_REQUEST_BODY_BYTES // (1024 * 1024)} MiB",
        )


class _BoundedBodyRoute(APIRoute):
    """Checks a POST body's Content-Length before FastAPI reads the body.

    A dependency would run only after FastAPI has read and decoded the JSON.
    """

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def bounded_handler(request: Request) -> Response:
            if request.method == "POST":
                _check_content_length(request.headers.get("content-length"))
            return await handler(request)

        return bounded_handler


router = APIRouter(route_class=_BoundedBodyRoute)


# Generic messages: a response never echoes a server path or file contents, and
# a path outside the allowed roots fails exactly like a missing one.
_OUTPUT_DIR_ERROR = (
    "optimizer output directories must be inside the optimizer runs directory"
)
_SAFE_OUTPUT_COMPONENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_BASELINE_CONFIG_ERROR = "baseline configuration not found or not allowed"
_COMPARE_BASELINE_ERROR = "comparison baseline not found or not allowed"
_ENSEMBLE_DATABASE_ERROR = "ensemble database not found or not allowed"


def get_storage(settings: APISettings = Depends(get_settings)) -> WorkspaceStorage:
    """Dependency to get workspace storage."""
    return WorkspaceStorage(settings.workspaces_root)


# ---------------------------------------------------------------------------
# Background job registry
# ---------------------------------------------------------------------------


class OptimizerJob(APIModel):
    """Status/result record for a background optimizer job."""

    run_id: str
    status: Literal["queued", "running", "completed", "failed"]
    created_at: datetime
    completed_at: Optional[datetime] = None
    result: Optional[OptimizerRun] = None
    output_dir: Optional[str] = None
    error: Optional[str] = None
    error_status: Optional[int] = None


_jobs: Dict[str, OptimizerJob] = {}
_jobs_lock = threading.Lock()
_MAX_FINISHED_JOBS = 20

# Directories reserved by an in-flight run: a second request targeting the
# same database_dir/output_dir must be rejected, not queued (see module
# docstring) -- there is no lock a caller can usefully wait on here.
_reserved_dirs: set[Path] = set()
_reserved_dirs_guard = threading.Lock()


def _client_run(run: OptimizerRun, runs_root: Path) -> OptimizerRun:
    """``run`` with each candidate database named relative to ``runs_root``.

    Only the copy kept for responses changes; the exports and report written
    to the output directory keep the full paths (#1311).
    """
    candidates = tuple(
        (
            candidate.model_copy(
                update={"db_path": Path(relative_to_root(candidate.db_path, runs_root))}
            )
            if candidate.db_path is not None
            else candidate
        )
        for candidate in run.candidates
    )
    return run.model_copy(update={"candidates": candidates})


def _register_job() -> OptimizerJob:
    job = OptimizerJob(
        run_id=f"opt_{uuid4().hex[:12]}",
        status="queued",
        created_at=datetime.now(),
    )
    with _jobs_lock:
        queued = sum(1 for item in _jobs.values() if item.status == "queued")
        if queue_capacity_exceeded(queued):
            raise HTTPException(
                status_code=429,
                detail=(
                    "Too many optimizer jobs are already queued. Wait for one "
                    "to finish before starting another."
                ),
            )
        _jobs[job.run_id] = job
        _prune_finished_jobs_locked()
    return job


def _prune_finished_jobs_locked() -> None:
    """Drop the oldest finished jobs beyond the retention cap (holds _jobs_lock)."""
    finished = [j for j in _jobs.values() if j.status in ("completed", "failed")]
    excess = len(finished) - _MAX_FINISHED_JOBS
    if excess <= 0:
        return
    finished.sort(key=lambda j: j.created_at)
    for job in finished[:excess]:
        del _jobs[job.run_id]


def _update_job(run_id: str, **updates: object) -> None:
    with _jobs_lock:
        job = _jobs.get(run_id)
        if job is None:  # pruned while running -- nothing to record
            return
        for key, value in updates.items():
            setattr(job, key, value)


def _reserve_fresh_directories(database_dir: Path, output_dir: Path) -> None:
    """Claim both directories for one run, or 409 if either can't be fresh."""
    targets = {database_dir, output_dir}
    with _reserved_dirs_guard:
        collisions = targets & _reserved_dirs
        if collisions:
            raise HTTPException(
                status_code=409,
                detail="optimizer run already in progress for the requested directory",
            )
        for path in targets:
            try:
                require_fresh_directory(path, "optimizer output")
            except (ValueError, NotADirectoryError) as exc:
                raise HTTPException(
                    status_code=409,
                    detail="optimizer output target is not an empty directory",
                ) from exc
        _reserved_dirs.update(targets)


def _release_reserved_directories(database_dir: Path, output_dir: Path) -> None:
    with _reserved_dirs_guard:
        _reserved_dirs.discard(database_dir)
        _reserved_dirs.discard(output_dir)


def _start_job_thread(
    job: OptimizerJob,
    build: Callable[[], None],
    database_dir: Path,
    output_dir: Path,
    workspace_config: Optional[Path],
) -> None:
    def _execute() -> None:
        try:
            with simulation_slot_sync():
                _update_job(job.run_id, status="running")
                build()
                _update_job(job.run_id, status="completed", completed_at=datetime.now())
        except (OptimizerSpecError, ValueError) as e:
            _update_job(
                job.run_id,
                status="failed",
                error=redact_server_paths(str(e)),
                error_status=409,
                completed_at=datetime.now(),
            )
        except Exception:  # noqa: BLE001 -- surfaced on the job record
            _update_job(
                job.run_id,
                status="failed",
                error=sanitize_job_error(
                    logger, job.run_id, event="Optimizer job failed"
                ),
                error_status=500,
                completed_at=datetime.now(),
            )
        finally:
            _release_reserved_directories(database_dir, output_dir)
            _remove_temp_config(workspace_config)

    threading.Thread(
        target=_execute, name=f"optimizer-{job.run_id}", daemon=True
    ).start()


# ---------------------------------------------------------------------------
# Request/response models
# ---------------------------------------------------------------------------


class OptimizerValidateRequest(APIModel):
    """Exactly one of ``spec``/``spec_yaml`` must be given."""

    spec: Optional[dict] = None
    spec_yaml: Optional[str] = Field(default=None, max_length=MAX_SPEC_YAML_CHARS)
    max_runs: Optional[int] = Field(
        default=None,
        ge=1,
        description=(
            "If given, also return a seed-phase dry-run preview. At most the "
            "server's optimizer_max_runs (PLANALIGN_API_OPTIMIZER_MAX_RUNS, "
            "default 200); the preview lists at most "
            f"{OPTIMIZER_PREVIEW_MAX_CANDIDATES} candidates."
        ),
    )

    @field_validator("spec_yaml", mode="before")
    @classmethod
    def _replace_unpaired_surrogates(cls, value: object) -> object:
        """JSON may carry lone surrogates, which are not encodable text."""
        if isinstance(value, str):
            return value.encode("utf-8", "replace").decode("utf-8")
        return value


class OptimizerValidateResponse(APIModel):
    valid: bool
    error: Optional[str] = None
    resolved_spec: Optional[OptimizerSpec] = Field(
        default=None,
        description=(
            "The parsed, validated spec on success, so the builder can populate "
            "itself from an imported YAML file."
        ),
    )
    seed_phase_candidates: Optional[List[Dict[str, LeverValue]]] = None
    seed_phase_count: Optional[int] = None
    baseline_drift_warning: Optional[str] = None


class OptimizerRunRequest(APIModel):
    spec: dict
    max_runs: int = Field(
        ...,
        ge=1,
        description=(
            "At most the server's optimizer_max_runs "
            "(PLANALIGN_API_OPTIMIZER_MAX_RUNS, default 200)."
        ),
    )
    search_seed: Optional[int] = None
    parallel: Optional[int] = Field(
        default=None,
        ge=1,
        le=MAX_REQUEST_PARALLEL,
        description=(
            "Accepted for CLI parity and ignored: an API optimizer job runs one "
            "simulation at a time in its simulation slot."
        ),
    )
    workspace_id: Optional[str] = None
    database_dir: Optional[str] = None
    output_dir: Optional[str] = None
    compare_baseline_to: Optional[str] = None


class OptimizerStartResponse(APIModel):
    run_id: str
    status: Literal["queued"]
    database_dir: str
    output_dir: str


class OptimizerPromoteRequest(APIModel):
    """Request to materialize an optimizer candidate as an editable scenario."""

    workspace_id: str
    source_scenario_id: str
    name: str = Field(..., min_length=1, max_length=100)
    description: Optional[str] = None
    force: bool = False


# ---------------------------------------------------------------------------
# Config materialization helpers (mirrors calibration.py's workspace-config
# materialization -- reimplemented here rather than imported since that
# helper is private to the calibration router).
# ---------------------------------------------------------------------------


def _check_studio_config(config: Dict[str, Any]) -> None:
    try:
        validate_studio_config(config)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _check_seed_settings(overrides: Dict[str, Any]) -> None:
    """422, naming each field, for band or promotion hazard settings."""
    errors = validate_seed_configs(overrides)
    if errors:
        raise HTTPException(
            status_code=422,
            detail="source scenario has invalid promotion hazard or band "
            f"settings: {describe_seed_errors(errors)}",
        )


def _workspace_baseline_path(
    workspace_id: str, storage: WorkspaceStorage
) -> Optional[Path]:
    try:
        require_canonical_uuid(workspace_id, label="workspace_id")
    except PathGuardError as exc:
        raise HTTPException(status_code=404, detail="Workspace not found") from exc
    workspace = storage.get_workspace(workspace_id)
    if workspace is None:
        raise HTTPException(status_code=404, detail="Workspace not found")
    config = dict(workspace.base_config or {})
    if not config:
        return None
    _check_studio_config(config)

    setup = config.get("setup", {}) or {}
    census = setup.get("census_parquet_path")
    if census:
        try:
            resolved = resolve_census_path(storage, str(census), workspace_id)
        except SQLSecurityError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if resolved is not None:
            config.setdefault("setup", {})["census_parquet_path"] = str(resolved)

    tmp = tempfile.NamedTemporaryFile(
        mode="w", suffix=".yaml", prefix="optimizer_baseline_", delete=False
    )
    with tmp:
        yaml.dump(config, tmp, default_flow_style=False)
    return Path(tmp.name)


def _remove_temp_config(path: Optional[Path]) -> None:
    if path is None:
        return
    try:
        path.unlink(missing_ok=True)
    except OSError as e:
        logger.warning("Could not remove temp optimizer baseline %s: %s", path, e)


# ---------------------------------------------------------------------------
# API path containment. The CLI accepts any path; API callers are confined to
# server-controlled roots (see planalign_api.services.path_guard).
# ---------------------------------------------------------------------------


def _contained(raw: str | Path, roots: List[Path], error: str) -> Path:
    try:
        return resolve_within_roots(raw, roots, anchor=roots[0])
    except PathGuardError as exc:
        raise ValueError(error) from exc


def _validate_output_components(raw: str, resolved: Path, root: Path) -> None:
    """Require every client-supplied directory component to match the safe pattern."""
    raw_path = Path(raw)
    if ".." in raw_path.parts:
        raise ValueError(_OUTPUT_DIR_ERROR)
    components = (
        resolved.relative_to(root).parts if raw_path.is_absolute() else raw_path.parts
    )
    if not components or any(
        not _SAFE_OUTPUT_COMPONENT.fullmatch(part) for part in components
    ):
        raise ValueError(_OUTPUT_DIR_ERROR)


def _api_output_paths(
    database_dir: Optional[str], output_dir: Optional[str], settings: APISettings
) -> tuple[Path, Path]:
    """Resolve run directories strictly below ``optimizer_runs_root``."""
    root = settings.optimizer_runs_root.resolve()
    requested: list[Optional[Path]] = []
    for raw in (database_dir, output_dir):
        if raw:
            path = _contained(raw, [root], _OUTPUT_DIR_ERROR)
            if path == root:
                raise ValueError(_OUTPUT_DIR_ERROR)
            _validate_output_components(raw, path, root)
        else:
            path = None
        requested.append(path)
    database, output = requested
    if database is None and output is None:
        database = root / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    return resolve_output_paths(database, output)


def _api_baseline_config(raw: Path, settings: APISettings) -> Path:
    """A caller-named baseline config must be a file in the server config dir."""
    config_root = settings.default_config_path.resolve().parent
    path = _contained(raw, [config_root], _BASELINE_CONFIG_ERROR)
    if not path.is_file():
        raise ValueError(_BASELINE_CONFIG_ERROR)
    return path


def _load_api_baseline(path: Path) -> SimulationConfig:
    try:
        return load_baseline(path)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        logger.warning("Optimizer baseline config could not be loaded: %s", exc)
        raise ValueError(_BASELINE_CONFIG_ERROR) from exc


def _api_ensemble_database(spec: OptimizerSpec, settings: APISettings) -> OptimizerSpec:
    """Swap the spec's ensemble database for its contained, resolved path."""
    raw = spec.baseline.ensemble_database
    if raw is None:
        return spec
    contained = _contained(raw, settings.ensemble_roots, _ENSEMBLE_DATABASE_ERROR)
    baseline = spec.baseline.model_copy(update={"ensemble_database": contained})
    return spec.model_copy(update={"baseline": baseline})


def _log_baseline_drift(
    baseline: SimulationConfig, raw: Optional[str], settings: APISettings
) -> None:
    """Compare against a prior run's results file under ``optimizer_runs_root``."""
    if raw is None:
        return
    root = settings.optimizer_runs_root.resolve()
    path = _contained(raw, [root], _COMPARE_BASELINE_ERROR)
    try:
        drift_warning = stale_baseline_warning(baseline, path)
    except (OSError, ValueError, AttributeError) as exc:
        raise ValueError(_COMPARE_BASELINE_ERROR) from exc
    if drift_warning:
        logger.warning("Optimizer run baseline drift: %s", drift_warning)


def _with_workspace_baseline(
    spec: OptimizerSpec, workspace_id: Optional[str], storage: WorkspaceStorage
) -> tuple[OptimizerSpec, Optional[Path]]:
    """Point the spec at the workspace's base config, when it has one."""
    if workspace_id is None:
        return spec, None
    workspace_config = _workspace_baseline_path(workspace_id, storage)
    if workspace_config is None:
        return spec, None
    baseline = spec.baseline.model_copy(update={"config_path": workspace_config})
    return spec.model_copy(update={"baseline": baseline}), workspace_config


def _run_baseline(
    spec: OptimizerSpec,
    workspace_config: Optional[Path],
    compare_baseline_to: Optional[str],
    settings: APISettings,
) -> SimulationConfig:
    """Load the run's baseline: the workspace's, else a contained config file."""
    path = workspace_config or _api_baseline_config(spec.baseline.config_path, settings)
    baseline = _load_api_baseline(path)
    validate_levers_against_baseline(baseline, spec.design_space.levers)
    _log_baseline_drift(baseline, compare_baseline_to, settings)
    return baseline


def _spec_from_request(spec: Optional[dict], spec_yaml: Optional[str]) -> OptimizerSpec:
    """Parse exactly one of ``spec``/``spec_yaml``; raises OptimizerSpecError."""
    if spec_yaml is not None and spec is None:
        return parse_spec(spec_yaml)
    if spec is not None and spec_yaml is None:
        return parse_spec(spec)
    raise OptimizerSpecError("exactly one of `spec` or `spec_yaml` is required")


def _parse_spec(spec: Optional[dict], spec_yaml: Optional[str]) -> OptimizerSpec:
    try:
        return _spec_from_request(spec, spec_yaml)
    except OptimizerSpecError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _check_max_runs(max_runs: Optional[int], settings: APISettings) -> None:
    """Reject a budget over the server's run limit with a 422."""
    if max_runs is not None and max_runs > settings.optimizer_max_runs:
        raise HTTPException(
            status_code=422,
            detail=(
                f"max_runs must be at most {settings.optimizer_max_runs}, "
                "the server's run limit"
            ),
        )


def _check_spec_baseline(spec: OptimizerSpec, settings: APISettings) -> None:
    """Resolve the spec's baseline and ensemble paths the way a run would."""
    _api_ensemble_database(spec, settings)
    config_path = _api_baseline_config(spec.baseline.config_path, settings)
    baseline = _load_api_baseline(config_path)
    validate_levers_against_baseline(baseline, spec.design_space.levers)


def _seed_preview(
    spec: OptimizerSpec, max_runs: int
) -> tuple[int, List[Dict[str, LeverValue]]]:
    """The run's seed-phase candidates (search seed 0), cut to the preview cap.

    The full seed phase is sampled so the preview is always its prefix;
    ``optimizer_max_runs`` keeps that bounded.
    """
    seed_count = seed_phase_count(max_runs)
    candidates = sample_candidates(spec.design_space, seed_count, seed=0)
    return seed_count, candidates[:OPTIMIZER_PREVIEW_MAX_CANDIDATES]


def _generate_unique_scenario_name(base_name: str, scenarios: list[Scenario]) -> str:
    """Mirror export name-collision suffixing for scenario promotion."""
    existing_names = {scenario.name.lower() for scenario in scenarios}
    counter = 2
    while True:
        suggested_name = f"{base_name} ({counter})"
        if suggested_name.lower() not in existing_names:
            return suggested_name
        counter += 1


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.post("/optimizer/validate", response_model=OptimizerValidateResponse)
def validate_optimizer_spec(
    request: OptimizerValidateRequest,
    settings: APISettings = Depends(get_settings),
) -> OptimizerValidateResponse:
    """Cheap, synchronous spec validation + optional seed-phase dry-run preview.

    A bad spec is reported via `valid`/`error` with a 200, not raised, since
    this endpoint exists precisely to preview invalid input. A `max_runs` over
    the server's run limit is a 422. The preview lists at most 200 candidates.
    """
    _check_max_runs(request.max_runs, settings)
    try:
        parsed = _spec_from_request(request.spec, request.spec_yaml)
        _check_spec_baseline(parsed, settings)
    except ValueError as exc:
        return OptimizerValidateResponse(valid=False, error=str(exc))

    response = OptimizerValidateResponse(valid=True, resolved_spec=parsed)
    if request.max_runs is not None:
        response.seed_phase_count, response.seed_phase_candidates = _seed_preview(
            parsed, request.max_runs
        )
    return response


@router.post("/optimizer/run", response_model=OptimizerStartResponse, status_code=202)
def start_optimizer_run(
    request: OptimizerRunRequest,
    storage: WorkspaceStorage = Depends(get_storage),
    settings: APISettings = Depends(get_settings),
) -> OptimizerStartResponse:
    """Enqueue a plan-design optimizer search; poll /optimizer/runs/{run_id}.

    Request validation fails fast (404 unknown workspace, 422 bad spec, 409
    non-fresh output directory); build-time failures surface on the job
    record instead (409 spec/baseline resolution issue, 500 unexpected).
    """
    _check_max_runs(request.max_runs, settings)
    spec = _parse_spec(request.spec, None)
    runs_root = settings.optimizer_runs_root
    try:
        database_dir, output_dir = _api_output_paths(
            request.database_dir, request.output_dir, settings
        )
        spec = _api_ensemble_database(spec, settings)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    spec, workspace_config = _with_workspace_baseline(
        spec, request.workspace_id, storage
    )
    try:
        _reserve_fresh_directories(database_dir, output_dir)
    except HTTPException:
        _remove_temp_config(workspace_config)
        raise

    try:
        baseline = _run_baseline(
            spec, workspace_config, request.compare_baseline_to, settings
        )
    except ValueError as exc:
        _release_reserved_directories(database_dir, output_dir)
        _remove_temp_config(workspace_config)
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    try:
        job = _register_job()
    except HTTPException:
        _release_reserved_directories(database_dir, output_dir)
        _remove_temp_config(workspace_config)
        raise
    search_seed = request.search_seed if request.search_seed is not None else 0

    def _build() -> None:
        run, _budget = run_optimizer(
            spec,
            baseline,
            max_runs=request.max_runs,
            search_seed=search_seed,
            database_dir=database_dir,
            # One slot is one simulation: never fan candidates out inside it.
            parallel=1,
        )
        output_dir.mkdir(parents=True, exist_ok=True)
        dump_resolved_spec(spec, output_dir / "spec.yaml")
        write_exports(run, output_dir)
        write_report(run, output_dir)
        _update_job(
            job.run_id,
            result=_client_run(run, runs_root),
            output_dir=relative_to_root(output_dir, runs_root),
        )

    _start_job_thread(job, _build, database_dir, output_dir, workspace_config)
    return OptimizerStartResponse(
        run_id=job.run_id,
        status="queued",
        database_dir=relative_to_root(database_dir, runs_root),
        output_dir=relative_to_root(output_dir, runs_root),
    )


@router.get("/optimizer/runs/{run_id}", response_model=OptimizerJob)
def get_optimizer_run(run_id: str) -> OptimizerJob:
    """Poll an optimizer job: status, then result or error."""
    with _jobs_lock:
        job = _jobs.get(run_id)
        if job is None:
            raise HTTPException(
                status_code=404, detail=f"Optimizer run {run_id} not found"
            )
        return job.model_copy(deep=True)


@router.get("/optimizer/runs/{run_id}/candidates/{candidate_id}")
def get_optimizer_candidate(run_id: str, candidate_id: str) -> dict:
    """Drill down to one candidate's already-computed result (no new query)."""
    with _jobs_lock:
        job = _jobs.get(run_id)
    if job is None or job.result is None:
        raise HTTPException(
            status_code=404, detail=f"Optimizer run {run_id} not found or incomplete"
        )
    for candidate in job.result.candidates:
        if candidate.candidate_id == candidate_id:
            return candidate.model_dump(mode="json")
    raise HTTPException(
        status_code=404,
        detail=f"Candidate {candidate_id} not found in run {run_id}",
    )


@router.post(
    "/optimizer/runs/{run_id}/candidates/{candidate_id}/promote",
    response_model=Scenario,
    status_code=201,
)
def promote_optimizer_candidate(
    run_id: str,
    candidate_id: str,
    request: OptimizerPromoteRequest,
    storage: WorkspaceStorage = Depends(get_storage),
) -> Scenario | JSONResponse:
    """Create a managed scenario from a completed optimizer candidate."""
    with _jobs_lock:
        job = _jobs.get(run_id)
        if job is not None:
            job = job.model_copy(deep=True)
    if job is None or job.status != "completed" or job.result is None:
        raise HTTPException(
            status_code=404, detail="optimizer run not found or expired"
        )

    candidate = next(
        (item for item in job.result.candidates if item.candidate_id == candidate_id),
        None,
    )
    if candidate is None:
        raise HTTPException(
            status_code=404,
            detail=f"candidate {candidate_id} not found in run {run_id}",
        )
    if candidate.status != "feasible" and not request.force:
        raise HTTPException(
            status_code=422,
            detail=(
                f"candidate status is '{candidate.status}'; "
                "pass force=true to promote anyway"
            ),
        )

    workspace = storage.get_workspace(request.workspace_id)
    if workspace is None:
        raise HTTPException(status_code=404, detail="workspace not found")
    source_scenario = storage.get_scenario(
        request.workspace_id, request.source_scenario_id
    )
    if source_scenario is None:
        raise HTTPException(status_code=404, detail="source scenario not found")
    merged = storage.get_merged_config(request.workspace_id, request.source_scenario_id)
    if merged is None:
        raise HTTPException(status_code=404, detail="source scenario not found")
    _check_studio_config(merged)

    try:
        source_config = SimulationConfig.model_validate(merged)
    except ValidationError as exc:
        raise HTTPException(
            status_code=422,
            detail=f"source scenario configuration is invalid: {exc}",
        ) from exc
    try:
        candidate_config, dbt_delta = resolve_candidate_config(
            source_config, candidate.lever_values
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail=f"candidate is stale relative to source scenario: {exc}",
        ) from exc

    scenarios = storage.list_scenarios(request.workspace_id)
    if any(scenario.name.lower() == request.name.lower() for scenario in scenarios):
        return JSONResponse(
            status_code=409,
            content={
                "detail": "scenario name already exists",
                "suggested_name": _generate_unique_scenario_name(
                    request.name, scenarios
                ),
            },
        )

    provenance = {
        "source": "optimizer_candidate",
        "optimizer_run_id": run_id,
        "candidate_id": candidate_id,
        "source_scenario_id": request.source_scenario_id,
        "candidate_status": candidate.status,
        "override_used": bool(request.force and candidate.status != "feasible"),
        "applied_lever_values": candidate.lever_values,
        "config_delta": dbt_delta,
        "promoted_at": datetime.now(timezone.utc).isoformat(),
    }
    overrides = candidate_config.model_dump(mode="json")
    _check_seed_settings(overrides)
    create_data = ScenarioCreate(
        name=request.name,
        description=request.description,
        config_overrides=overrides,
        provenance=provenance,
    )
    try:
        scenario = storage.create_scenario(request.workspace_id, create_data)
    except ProtectedPathError:
        raise  # Answered as "not found", like creating a scenario directly.
    except Exception as exc:  # Storage rolls back its allocated directory.
        logger.exception("Failed to promote optimizer candidate %s", candidate_id)
        raise HTTPException(
            status_code=500, detail="failed to create scenario"
        ) from exc
    if scenario is None:
        raise HTTPException(status_code=404, detail="workspace not found")
    return scenario_for_client(storage, scenario)
