"""Scenario management endpoints."""

import logging
from typing import Any, Dict, List

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import FileResponse
from pydantic import ValidationError
from planalign_orchestrator.config.loader import SimulationConfig
from planalign_orchestrator.config.export import to_dbt_vars
from planalign_orchestrator.config.dbt_var_validation import validate_dbt_vars

from ..config import APISettings, get_settings
from ..models.scenario import (
    Scenario,
    ConfigPreviewRequest,
    ConfigPreview,
    ScenarioCreate,
    ScenarioUpdate,
    WorkforceParamsApplyRequest,
    WorkforceParamsApplyResult,
)
from ..services.client_paths import scenario_for_client, workspace_paths
from ..services.scenario_service import ScenarioService
from ..services.database_path_resolver import (
    create_api_database_path_resolver,
    is_selected_result,
)
from ..services.current_result import CurrentResultIntegrityError
from ..services.run_trust import engine_version_gap, read_engine_version
from ..services.seed_config_validator import (
    SeedConfigValidationError,
    seed_errors_for_client,
    new_hazard_band_mismatches,
    validate_seed_configs,
)
from ..services.path_guard import PathGuardError, ProtectedPathError
from ..storage.workspace_storage import WorkspaceStorage
from ..services.simulation.result_handlers import find_results_export

router = APIRouter()

logger = logging.getLogger(__name__)


def _with_result_selection(storage: WorkspaceStorage, scenario: Scenario) -> Scenario:
    """Expose selected success independently of the latest attempt status."""
    try:
        resolved = create_api_database_path_resolver(storage).resolve(
            scenario.workspace_id, scenario.id, verify_database=False
        )
    except CurrentResultIntegrityError as exc:
        raise HTTPException(
            status_code=500, detail="Current result integrity failure"
        ) from exc
    available = is_selected_result(resolved, scenario.status)
    # Read from the run's provenance JSON: this runs for every scenario on each
    # list call, so it must not open scenario databases.
    engine_version = (
        read_engine_version(resolved.path.parent)
        if available and resolved.source == "run" and resolved.path is not None
        else None
    )
    return scenario_for_client(storage, scenario).model_copy(
        update={
            "has_selected_result": available,
            "selected_result_run_id": (
                (resolved.run_id or scenario.last_run_id) if available else None
            ),
            "result_engine_version": engine_version,
            "result_engine_version_gap": engine_version_gap(engine_version),
        }
    )


def _refuse_seed_errors(errors: List[SeedConfigValidationError]) -> None:
    if errors:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "message": "Validation failed",
                "errors": seed_errors_for_client(errors),
            },
        )


def _require_valid_seed_configs(config: Dict[str, Any]) -> None:
    """Answer 422, naming each field, when a seed section is invalid."""
    _refuse_seed_errors(validate_seed_configs(config))


def _require_paired_band_labels(
    storage: WorkspaceStorage,
    workspace_id: str,
    stored: Dict[str, Any],
    overrides: Dict[str, Any],
) -> None:
    """Answer 422 when saving ``overrides`` leaves a band without a promotion
    multiplier row that it had under the ``stored`` overrides (#1397)."""
    _refuse_seed_errors(
        new_hazard_band_mismatches(
            storage.merge_overrides(workspace_id, stored),
            storage.merge_overrides(workspace_id, overrides),
        )
    )


def get_storage(settings: APISettings = Depends(get_settings)) -> WorkspaceStorage:
    """Dependency to get workspace storage."""
    return WorkspaceStorage(settings.workspaces_root)


@router.get("/{workspace_id}/scenarios", response_model=List[Scenario])
def list_scenarios(
    workspace_id: str,
    storage: WorkspaceStorage = Depends(get_storage),
) -> List[Scenario]:
    """
    List all scenarios in a workspace.
    """
    # Verify workspace exists
    workspace = storage.get_workspace(workspace_id)
    if not workspace:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Workspace {workspace_id} not found",
        )

    return [
        _with_result_selection(storage, scenario)
        for scenario in storage.list_scenarios(workspace_id)
    ]


@router.post(
    "/{workspace_id}/scenarios",
    response_model=Scenario,
    status_code=status.HTTP_201_CREATED,
)
def create_scenario(
    workspace_id: str,
    data: ScenarioCreate,
    storage: WorkspaceStorage = Depends(get_storage),
) -> Scenario:
    """
    Create a new scenario in a workspace.

    The scenario will inherit the workspace's base configuration,
    with config_overrides applied on top.
    """
    _require_valid_seed_configs(data.config_overrides)
    _require_paired_band_labels(storage, workspace_id, {}, data.config_overrides)
    overrides = _overrides_from_client(storage, workspace_id, data.config_overrides)
    data = data.model_copy(update={"config_overrides": overrides})
    scenario = storage.create_scenario(workspace_id, data)
    if not scenario:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Workspace {workspace_id} not found",
        )
    return scenario_for_client(storage, scenario)


@router.get("/{workspace_id}/scenarios/{scenario_id}", response_model=Scenario)
def get_scenario(
    workspace_id: str,
    scenario_id: str,
    storage: WorkspaceStorage = Depends(get_storage),
) -> Scenario:
    """
    Get a scenario by ID.
    """
    scenario = storage.get_scenario(workspace_id, scenario_id)
    if not scenario:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Scenario {scenario_id} not found in workspace {workspace_id}",
        )
    return _with_result_selection(storage, scenario)


@router.get(
    "/{workspace_id}/scenarios/{scenario_id}/config",
    response_model=Dict[str, Any],
)
def get_scenario_config(
    workspace_id: str,
    scenario_id: str,
    storage: WorkspaceStorage = Depends(get_storage),
) -> Dict[str, Any]:
    """
    Get the fully merged configuration for a scenario.

    This returns the workspace's base configuration with the scenario's
    config_overrides applied.
    """
    config = storage.get_merged_config(workspace_id, scenario_id)
    if not config:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Scenario {scenario_id} not found in workspace {workspace_id}",
        )
    return workspace_paths(storage, workspace_id).config_for_client(config)


@router.post("/{workspace_id}/config-preview", response_model=ConfigPreview)
def preview_configuration(
    workspace_id: str,
    data: ConfigPreviewRequest,
    storage: WorkspaceStorage = Depends(get_storage),
) -> Dict[str, Any]:
    """Resolve an unsaved draft using production merge and export, without running."""
    try:
        draft = _overrides_from_client(storage, workspace_id, data.config)
        config = (
            storage.merge_overrides(workspace_id, draft)
            if data.target == "scenario"
            else storage.preview_base_config(workspace_id, draft)
        )
        if config is None:
            raise HTTPException(status_code=404, detail="Workspace not found")
        _require_valid_seed_configs(config)
        resolved = SimulationConfig(**config)
        variables = to_dbt_vars(resolved)
        var_errors = validate_dbt_vars(variables)
        if var_errors:
            raise HTTPException(
                status_code=422,
                detail={"message": "Invalid engine variables", "errors": var_errors},
            )
    except ValidationError as exc:
        details = "; ".join(
            f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}"
            for error in exc.errors(include_input=False, include_url=False)
        )
        raise HTTPException(status_code=422, detail=details) from exc
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    shown = workspace_paths(storage, workspace_id).config_for_client(config)
    if "census_parquet_path" in variables:
        # The engine's absolute path, named as the configuration names it.
        variables["census_parquet_path"] = (shown.get("setup") or {}).get(
            "census_parquet_path"
        )
    return {
        "configuration": shown,
        "engine_variables": variables,
        "scope": "Configuration merge and engine export; runtime environment overrides and census validation are not evaluated.",
    }


@router.put("/{workspace_id}/scenarios/{scenario_id}", response_model=Scenario)
def update_scenario(
    workspace_id: str,
    scenario_id: str,
    data: ScenarioUpdate,
    storage: WorkspaceStorage = Depends(get_storage),
) -> Scenario:
    """
    Update a scenario.

    Allows updating name, description, config_overrides and the
    current-plan mark (marking one scenario unmarks the workspace's others).
    Validates seed config sections (promotion_hazard, age_bands, tenure_bands)
    atomically — if any section is invalid, the entire update is rejected.
    """
    # Validate seed config sections in config_overrides if present
    if data.config_overrides:
        _require_valid_seed_configs(data.config_overrides)
        stored = storage.get_scenario(workspace_id, scenario_id)
        if stored is not None:
            _require_paired_band_labels(
                storage, workspace_id, stored.config_overrides, data.config_overrides
            )

    scenario = storage.update_scenario(
        workspace_id,
        scenario_id,
        name=data.name,
        description=data.description,
        config_overrides=_scenario_overrides_from_client(
            storage, workspace_id, scenario_id, data.config_overrides
        ),
        models_current_plan=data.models_current_plan,
    )
    if not scenario:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Scenario {scenario_id} not found in workspace {workspace_id}",
        )
    return scenario_for_client(storage, scenario)


def _overrides_from_client(
    storage: WorkspaceStorage,
    workspace_id: str,
    overrides: Dict[str, Any],
    saved: Dict[str, Any] | None = None,
) -> Dict[str, Any]:
    """A client's config with census paths as stored (#1311).

    ``saved`` is the scenario's stored overrides, when there is one. The
    workspace's base config and every scenario's overrides are checked after
    it, so a config copied between scenarios keeps its census, even one shown
    only by its file name.
    """
    workspace = storage.get_workspace(workspace_id)
    if workspace is None:
        return overrides
    scenarios = [s.config_overrides for s in storage.list_scenarios(workspace_id)]
    return workspace_paths(storage, workspace_id).config_from_client(
        overrides, saved, workspace.base_config, *scenarios
    )


def _scenario_overrides_from_client(
    storage: WorkspaceStorage,
    workspace_id: str,
    scenario_id: str,
    overrides: Dict[str, Any] | None,
) -> Dict[str, Any] | None:
    scenario = storage.get_scenario(workspace_id, scenario_id)
    if overrides is None or scenario is None:
        return overrides
    return _overrides_from_client(
        storage, workspace_id, overrides, scenario.config_overrides
    )


@router.post(
    "/{workspace_id}/scenarios/{scenario_id}/apply-workforce-params",
    response_model=WorkforceParamsApplyResult,
)
def apply_workforce_params(
    workspace_id: str,
    scenario_id: str,
    request: WorkforceParamsApplyRequest,
    storage: WorkspaceStorage = Depends(get_storage),
) -> WorkforceParamsApplyResult:
    """
    Apply workforce parameters from this scenario to target scenarios.

    Copies workforce assumptions (compensation, turnover, hiring,
    demographics, seed configs) while preserving DC plan parameters
    in each target scenario.
    """
    # Validate source scenario in target list
    if scenario_id in request.target_scenario_ids:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Source scenario cannot be in the target list",
        )

    # Verify workspace exists
    workspace = storage.get_workspace(workspace_id)
    if not workspace:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Workspace {workspace_id} not found",
        )

    service = ScenarioService(storage)
    result = service.apply_workforce_params(
        workspace_id, scenario_id, request.target_scenario_ids
    )

    if result is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Source scenario {scenario_id} not found in workspace {workspace_id}",
        )

    return result


@router.delete("/{workspace_id}/scenarios/{scenario_id}")
def delete_scenario(
    workspace_id: str,
    scenario_id: str,
    storage: WorkspaceStorage = Depends(get_storage),
) -> Dict[str, bool]:
    """
    Delete a scenario.

    WARNING: This deletes all simulation results for this scenario.
    """
    try:
        success = storage.delete_scenario(workspace_id, scenario_id)
    except PathGuardError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )
    except ProtectedPathError as exc:
        logger.warning(
            "Refused scenario deletion for %s/%s: %s",
            workspace_id,
            scenario_id,
            exc,
        )
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Scenario {scenario_id} not found in workspace {workspace_id}",
        )
    if not success:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Scenario {scenario_id} not found in workspace {workspace_id}",
        )
    return {"success": True}


@router.delete("/{workspace_id}/scenarios/{scenario_id}/database")
def delete_scenario_database(
    workspace_id: str,
    scenario_id: str,
    storage: WorkspaceStorage = Depends(get_storage),
) -> Dict[str, Any]:
    """
    Delete only the scenario's simulation database, keeping configuration intact.

    This allows re-running the simulation from scratch without losing config.
    """
    scenario = storage.get_scenario(workspace_id, scenario_id)
    if not scenario:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Scenario {scenario_id} not found in workspace {workspace_id}",
        )

    try:
        deleted = storage.delete_scenario_database(workspace_id, scenario_id)
    except PathGuardError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    except ProtectedPathError as exc:
        logger.warning(
            "Refused scenario database deletion for %s/%s: %s",
            workspace_id,
            scenario_id,
            exc,
        )
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Scenario {scenario_id} not found in workspace {workspace_id}",
        ) from exc

    # Reset scenario status since results are gone
    if deleted:
        storage.update_scenario_status(workspace_id, scenario_id, "pending", None)

    return {
        "success": True,
        "deleted": deleted,
        "message": (
            "Database deleted. Scenario is ready for a fresh simulation."
            if deleted
            else "No database files found to delete."
        ),
    }


@router.get("/{workspace_id}/scenarios/{scenario_id}/results/export")
def export_scenario_results(
    workspace_id: str,
    scenario_id: str,
    format: str = "excel",
    storage: WorkspaceStorage = Depends(get_storage),
) -> FileResponse:
    """
    Export simulation results as Excel or CSV (workspace-scoped endpoint).

    E087: This endpoint eliminates ambiguity in multi-workspace environments
    by requiring the workspace_id, avoiding the need to search all workspaces.
    """
    # Verify workspace and scenario exist
    workspace = storage.get_workspace(workspace_id)
    if not workspace:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Workspace {workspace_id} not found",
        )

    scenario = storage.get_scenario(workspace_id, scenario_id)
    if not scenario:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Scenario {scenario_id} not found in workspace {workspace_id}",
        )

    # Determine file format
    if format == "excel":
        media_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        ext = "xlsx"
    else:
        media_type = "text/csv"
        ext = "csv"

    # Get scenario path and look for results
    scenario_path = storage._scenario_path(workspace_id, scenario_id)

    context = storage.get_scenario_read_context(workspace_id, scenario_id)
    selected_run_dir = (
        context.database_path.parent if context.database_path is not None else None
    )
    results_file = find_results_export(
        scenario_path, scenario.name, ext, selected_run_dir
    )

    if results_file and results_file.exists():
        # Build descriptive filename: {workspace}_{scenario}_results_{date}.xlsx
        from datetime import datetime

        date_str = datetime.now().strftime("%Y%m%d")
        # Sanitize names for filename (replace spaces with underscores)
        ws_name = workspace.name.replace(" ", "_")
        sc_name = scenario.name.replace(" ", "_")
        download_filename = f"{ws_name}_{sc_name}_results_{date_str}.{ext}"
        return FileResponse(
            path=results_file,
            media_type=media_type,
            filename=download_filename,
        )

    raise HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail=f"Export file not found for scenario {scenario_id}. Run the simulation first to generate results.",
    )
