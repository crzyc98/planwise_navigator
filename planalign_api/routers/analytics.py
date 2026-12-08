"""Analytics endpoints: DC Plan and Winners & Losers."""

import logging
import shutil
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Literal, Optional
from urllib.parse import quote

from ..services.vesting_evidence import VestingEvidenceError
from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import FileResponse, Response
from starlette.background import BackgroundTask

from ..config import APISettings, get_settings
from ..constants import MAX_SCENARIO_COMPARISON
from ..models.analytics import (
    DCPlanAnalytics,
    DCPlanComparisonResponse,
    GrandfatheredCostComparisonResponse,
)
from ..models.census_tie_out import CensusTieOut
from ..models.comparison import ComparisonIntegrityResponse, RunChangesResponse
from ..models.cost_summary import CostSummaryExportRequest
from ..models.employer_cost import ForfeiturePolicy
from ..models.vesting import VestingScheduleConfig, VestingScheduleType
from ..models.winners_losers import EmployeeImpactPage, WinnersLosersResponse
from ..models.workspace import Workspace
from ..services.analytics_service import AnalyticsService
from ..services.census_tie_out import CensusTieOutService
from ..services.comparison_integrity import ComparisonIntegrityService
from ..services.current_result import CurrentResultIntegrityError
from ..services.effective_year import history_warnings
from ..services.comparison_export_service import (
    ComparisonExportError,
    ComparisonExportService,
    ExportEffectiveYear,
    ExportFormat,
    ExportScenario,
    HyperUnavailableError,
)
from ..services.comparison_summary_export import (
    MEDIA_TYPE as SUMMARY_MEDIA_TYPE,
    ComparisonSummaryExportService,
    StaleSummaryError,
    SummaryExportError,
    build_summary_workbook,
    effective_year_active,
    validate_request,
)
from ..services.vesting_service import SCHEDULE_INFO
from ..services.winners_losers_service import (
    ComparisonEvidenceChangedError,
    IncompatibleSimulationYearsError,
    WinnersLosersService,
)
from ..services.scenario_read_warning import has_selected_result
from ..storage.workspace_storage import WorkspaceStorage

router = APIRouter()
logger = logging.getLogger(__name__)


def get_storage(settings: APISettings = Depends(get_settings)) -> WorkspaceStorage:
    """Dependency to get workspace storage."""
    return WorkspaceStorage(settings.workspaces_root)


def get_analytics_service(
    storage: WorkspaceStorage = Depends(get_storage),
) -> AnalyticsService:
    """Dependency to get analytics service."""
    return AnalyticsService(storage)


def get_comparison_export_service(
    storage: WorkspaceStorage = Depends(get_storage),
) -> ComparisonExportService:
    """Dependency to get the multi-scenario export service."""
    return ComparisonExportService(storage)


def get_comparison_integrity_service(
    storage: WorkspaceStorage = Depends(get_storage),
) -> ComparisonIntegrityService:
    """Dependency to get the like-for-like comparison check."""
    return ComparisonIntegrityService(storage)


def get_comparison_summary_export_service(
    storage: WorkspaceStorage = Depends(get_storage),
) -> ComparisonSummaryExportService:
    """Dependency to get the Cost Comparison summary workbook service."""
    return ComparisonSummaryExportService(storage)


def _completed_scenario_names(
    storage: WorkspaceStorage, workspace_id: str, scenario_ids: List[str]
) -> Dict[str, str]:
    """Map each scenario ID to its name, rejecting unknown or unfinished scenarios."""
    scenario_names = {}
    for scenario_id in scenario_ids:
        scenario = storage.get_scenario(workspace_id, scenario_id)
        if not scenario:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Scenario {scenario_id} not found",
            )
        if not has_selected_result(storage, workspace_id, scenario_id, scenario.status):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Scenario {scenario_id} has not completed successfully",
            )
        scenario_names[scenario_id] = scenario.name
    return scenario_names


@router.get(
    "/{workspace_id}/scenarios/{scenario_id}/analytics/dc-plan",
    response_model=DCPlanAnalytics,
)
def get_dc_plan_analytics(
    workspace_id: str,
    scenario_id: str,
    active_only: bool = Query(
        False,
        description="If true, include only active employees in participation metrics",
    ),
    population: Optional[
        Literal["all_eligible", "active_eligible", "terminated_eligible"]
    ] = Query(
        None,
        description=(
            "Explicit eligible population for analytics trends. Omit to retain "
            "legacy active_only behavior."
        ),
    ),
    effective_rate: bool = Query(
        False,
        description="If true, use effective_annual_deferral_rate for the deferral distribution (matches contribution calculation). If false, use current_deferral_rate (year-end snapshot).",
    ),
    cohort: Literal["all", "new_hires", "baseline"] = Query(
        "all",
        description="Population filter: all employees, employees hired during the simulation, or the starting census.",
    ),
    exclude_zeros: bool = Query(
        False,
        description=(
            "If true, average deferral covers enrolled participants only and each "
            "contribution rate divides by the compensation of employees who received "
            "that contribution. By default non-participants count as 0."
        ),
    ),
    storage: WorkspaceStorage = Depends(get_storage),
    analytics_service: AnalyticsService = Depends(get_analytics_service),
) -> DCPlanAnalytics:
    """
    Get DC Plan contribution analytics for a single scenario.

    Returns participation rates, contribution totals, deferral distributions,
    and escalation metrics.
    """
    # Verify workspace exists
    workspace = storage.get_workspace(workspace_id)
    if not workspace:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Workspace {workspace_id} not found",
        )

    # Verify scenario exists and is completed
    scenario = storage.get_scenario(workspace_id, scenario_id)
    if not scenario:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Scenario {scenario_id} not found",
        )

    if not has_selected_result(storage, workspace_id, scenario_id, scenario.status):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Scenario {scenario_id} has not completed successfully",
        )

    if population is not None and active_only:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Use population or active_only, not both",
        )

    # Get analytics
    analytics = analytics_service.get_dc_plan_analytics(
        workspace_id,
        scenario_id,
        scenario.name,
        active_only=active_only,
        effective_rate=effective_rate,
        cohort=cohort,
        population=population,
        exclude_zeros=exclude_zeros,
    )

    if not analytics:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to generate DC plan analytics",
        )

    return analytics


def _integrity_failure(exc: CurrentResultIntegrityError) -> HTTPException:
    """Same fail-closed answer as other scenario reads; never echo pointer text."""
    logger.error("Current result integrity failure: %s", type(exc).__name__)
    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="Current result integrity failure",
    )


def _integrity_selection(
    scenarios: str, anchor: Optional[str]
) -> tuple[List[str], str]:
    """Validate the compared scenario IDs and resolve the anchor."""
    scenario_ids = list(
        dict.fromkeys(s.strip() for s in scenarios.split(",") if s.strip())
    )
    if not 2 <= len(scenario_ids) <= MAX_SCENARIO_COMPARISON:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Select between 2 and {MAX_SCENARIO_COMPARISON} scenarios",
        )
    anchor_id = anchor or scenario_ids[0]
    if anchor_id not in scenario_ids:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The anchor must be one of the compared scenarios",
        )
    return scenario_ids, anchor_id


@router.get(
    "/{workspace_id}/analytics/compare/integrity",
    response_model=ComparisonIntegrityResponse,
)
def compare_scenario_integrity(
    workspace_id: str,
    scenarios: str = Query(
        ...,
        description=f"Comma-separated scenario IDs (2 to {MAX_SCENARIO_COMPARISON})",
    ),
    anchor: Optional[str] = Query(
        None, description="Scenario the others are compared against (default: first)"
    ),
    storage: WorkspaceStorage = Depends(get_storage),
    service: ComparisonIntegrityService = Depends(get_comparison_integrity_service),
) -> ComparisonIntegrityResponse:
    """Say whether each scenario differs from the anchor only in plan design."""
    workspace = storage.get_workspace(workspace_id)
    if not workspace:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Workspace {workspace_id} not found",
        )
    scenario_ids, anchor_id = _integrity_selection(scenarios, anchor)
    try:
        names = _completed_scenario_names(storage, workspace_id, scenario_ids)
        return service.evaluate(workspace, names, anchor_id)
    except CurrentResultIntegrityError as exc:
        raise _integrity_failure(exc) from exc


@router.get(
    "/{workspace_id}/scenarios/{scenario_id}/run-changes",
    response_model=RunChangesResponse,
)
def get_scenario_run_changes(
    workspace_id: str,
    scenario_id: str,
    storage: WorkspaceStorage = Depends(get_storage),
    service: ComparisonIntegrityService = Depends(get_comparison_integrity_service),
) -> RunChangesResponse:
    """Say what changed between a scenario's previous run and its selected result."""
    if not storage.get_workspace(workspace_id):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Workspace {workspace_id} not found",
        )
    scenario = storage.get_scenario(workspace_id, scenario_id)
    if not scenario:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Scenario {scenario_id} not found",
        )
    try:
        return service.run_changes(workspace_id, scenario_id, scenario.name)
    except CurrentResultIntegrityError as exc:
        raise _integrity_failure(exc) from exc


@router.get(
    "/{workspace_id}/scenarios/{scenario_id}/analytics/census-tie-out",
    response_model=CensusTieOut,
)
def get_census_tie_out(
    workspace_id: str,
    scenario_id: str,
    storage: WorkspaceStorage = Depends(get_storage),
) -> CensusTieOut:
    """Compare the run's archived census with its first simulated year.

    Returns one row per metric (headcount, eligibility, participation,
    deferral, pay, match, core) with a status of ``ties``, ``gap`` or
    ``not_in_census``. A run without an archived census returns
    ``available: false`` with a reason.
    """
    names = _completed_scenario_names(storage, workspace_id, [scenario_id])
    return CensusTieOutService(storage).get_tie_out(
        workspace_id, scenario_id, names[scenario_id]
    )


@router.get(
    "/{workspace_id}/analytics/dc-plan/compare",
    response_model=DCPlanComparisonResponse,
)
def compare_dc_plan_analytics(
    workspace_id: str,
    scenarios: str = Query(
        ..., description=f"Comma-separated scenario IDs (max {MAX_SCENARIO_COMPARISON})"
    ),
    active_only: bool = Query(
        False,
        description="If true, include only active employees in participation metrics",
    ),
    population: Optional[
        Literal["all_eligible", "active_eligible", "terminated_eligible"]
    ] = Query(
        None,
        description=(
            "Explicit eligible population for analytics trends. Omit to retain "
            "legacy active_only behavior."
        ),
    ),
    effective_rate: bool = Query(
        False,
        description="If true, use effective_annual_deferral_rate for the deferral distribution.",
    ),
    cohort: Literal["all", "new_hires", "baseline"] = Query(
        "all",
        description="Population filter: all employees, employees hired during the simulation, or the starting census.",
    ),
    exclude_zeros: bool = Query(
        False,
        description=(
            "If true, average deferral covers enrolled participants only and each "
            "contribution rate divides by the compensation of employees who received "
            "that contribution. By default non-participants count as 0."
        ),
    ),
    anchor: Optional[str] = Query(
        None, description="Scenario whose years come before the effective year"
    ),
    effective_year: Optional[int] = Query(
        None,
        ge=1900,
        le=2200,
        description=(
            "Year the other scenarios' designs take effect (#791). Before it they "
            "show the anchor's contribution years. On or before the anchor's first "
            "simulation year it changes nothing."
        ),
    ),
    storage: WorkspaceStorage = Depends(get_storage),
    analytics_service: AnalyticsService = Depends(get_analytics_service),
) -> DCPlanComparisonResponse:
    """
    Compare DC Plan analytics across multiple scenarios (max {MAX_SCENARIO_COMPARISON}).

    Returns side-by-side analytics for comparison.
    """
    # Verify workspace exists
    workspace = storage.get_workspace(workspace_id)
    if not workspace:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Workspace {workspace_id} not found",
        )

    # Parse and validate scenario IDs
    scenario_ids = [s.strip() for s in scenarios.split(",")]

    if len(scenario_ids) < 2:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="At least 2 scenarios required for comparison",
        )

    if len(scenario_ids) > MAX_SCENARIO_COMPARISON:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Maximum {MAX_SCENARIO_COMPARISON} scenarios allowed for comparison",
        )

    if population is not None and active_only:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Use population or active_only, not both",
        )

    scenario_names = _completed_scenario_names(storage, workspace_id, scenario_ids)

    # Get analytics for each scenario
    analytics_list: List[DCPlanAnalytics] = []
    for scenario_id in scenario_ids:
        analytics = analytics_service.get_dc_plan_analytics(
            workspace_id,
            scenario_id,
            scenario_names[scenario_id],
            active_only=active_only,
            effective_rate=effective_rate,
            cohort=cohort,
            population=population,
            exclude_zeros=exclude_zeros,
        )
        if analytics:
            analytics_list.append(analytics)

    if len(analytics_list) < 2:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to generate analytics for comparison",
        )

    response = DCPlanComparisonResponse(
        scenarios=scenario_ids,
        scenario_names=scenario_names,
        analytics=analytics_list,
    )
    if effective_year is None:
        return response
    return _with_effective_year(
        analytics_service, workspace_id, response, anchor, effective_year
    )


def _effective_year_anchor(anchor: Optional[str], names: Dict[str, str]) -> str:
    if anchor is None or anchor not in names:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="An effective year needs an anchor among the compared scenarios",
        )
    return anchor


def _with_effective_year(
    analytics_service: AnalyticsService,
    workspace_id: str,
    response: DCPlanComparisonResponse,
    anchor: Optional[str],
    effective_year: int,
) -> DCPlanComparisonResponse:
    """Combine non-anchor scenarios with the anchor before ``effective_year``."""
    anchor_id = _effective_year_anchor(anchor, response.scenario_names)
    try:
        combined = analytics_service.apply_effective_year(
            workspace_id, response.analytics, anchor_id, effective_year
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc
    except FileNotFoundError as exc:
        logger.warning("Scenario result not found: %s", exc)
        raise HTTPException(
            status_code=404, detail="Scenario result not found"
        ) from exc
    if combined is None:
        return response
    return response.model_copy(
        update={
            "analytics": combined,
            "effective_year": effective_year,
            "warnings": history_warnings(
                analytics_service.db_resolver,
                workspace_id,
                anchor_id,
                response.scenario_names,
                effective_year,
            ),
        }
    )


def _with_export_verdicts(
    selected: List[ExportScenario],
    integrity_service: ComparisonIntegrityService,
    workspace: Workspace,
    names: Dict[str, str],
    anchor: Optional[str],
) -> List[ExportScenario]:
    """Add like-for-like verdicts; never fail the export over them.

    An anchor outside the selection falls back to the first scenario. When the
    check itself fails the export is still written, with blank verdicts.
    """
    if len(names) < 2:
        return selected
    anchor_id = anchor if anchor in names else next(iter(names))
    try:
        integrity = integrity_service.evaluate(workspace, names, anchor_id)
    except (CurrentResultIntegrityError, OSError, ValueError) as exc:
        logger.warning("Like-for-like check failed for comparison export", exc_info=exc)
        return selected
    return ComparisonExportService.with_verdicts(selected, integrity)


def _resolve_export(
    export_service: ComparisonExportService,
    workspace_id: str,
    scenario_ids: List[str],
    names: Dict[str, str],
) -> List[ExportScenario]:
    try:
        return export_service.resolve_scenarios(workspace_id, scenario_ids, names)
    except ComparisonExportError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc


def _build_export(
    export_service: ComparisonExportService,
    selected: List[ExportScenario],
    workspace_name: str,
    export_format: ExportFormat,
    output_dir: Path,
    effective_year: Optional[ExportEffectiveYear] = None,
) -> Path:
    try:
        return export_service.build(
            selected, workspace_name, export_format, output_dir, effective_year
        )
    except ComparisonExportError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc
    except HyperUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED, detail=str(exc)
        ) from exc


def _export_effective_year(
    export_service: ComparisonExportService,
    workspace_id: str,
    names: Dict[str, str],
    anchor: Optional[str],
    effective_year: Optional[int],
) -> Optional[ExportEffectiveYear]:
    if effective_year is None:
        return None
    anchor_id = _effective_year_anchor(anchor, names)
    return ExportEffectiveYear(
        anchor_scenario_id=anchor_id,
        year=effective_year,
        notes=tuple(
            history_warnings(
                export_service.db_resolver,
                workspace_id,
                anchor_id,
                names,
                effective_year,
            )
        ),
    )


_EXPORT_MEDIA_TYPES = {
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "hyper": "application/octet-stream",
    "parquet": "application/zip",
}


@router.get(
    "/{workspace_id}/analytics/compare/export",
    response_class=FileResponse,
    responses={
        200: {
            "content": {media_type: {} for media_type in _EXPORT_MEDIA_TYPES.values()},
            "description": "Workforce snapshot and census for the selected scenarios.",
        }
    },
)
def export_scenario_comparison(
    workspace_id: str,
    scenarios: str = Query(
        ..., description=f"Comma-separated scenario IDs (max {MAX_SCENARIO_COMPARISON})"
    ),
    format: ExportFormat = Query(
        "xlsx",
        description="xlsx (Excel), hyper (Tableau), or parquet (ZIP of datasets)",
    ),
    anchor: Optional[str] = Query(
        None,
        description="Scenario the like-for-like verdicts use (default: first)",
    ),
    effective_year: Optional[int] = Query(
        None,
        ge=1900,
        le=2200,
        description=(
            "Year the other scenarios' designs take effect (#791): their rows "
            "before it come from the anchor's run. Needs anchor."
        ),
    ),
    storage: WorkspaceStorage = Depends(get_storage),
    export_service: ComparisonExportService = Depends(get_comparison_export_service),
    integrity_service: ComparisonIntegrityService = Depends(
        get_comparison_integrity_service
    ),
) -> FileResponse:
    """Download every selected scenario's workforce snapshot plus the census."""
    workspace = storage.get_workspace(workspace_id)
    if not workspace:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Workspace {workspace_id} not found",
        )
    scenario_ids = list(
        dict.fromkeys(s.strip() for s in scenarios.split(",") if s.strip())
    )
    if not scenario_ids or len(scenario_ids) > MAX_SCENARIO_COMPARISON:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Select between 1 and {MAX_SCENARIO_COMPARISON} scenarios to export",
        )
    names = _completed_scenario_names(storage, workspace_id, scenario_ids)
    requested_year = _export_effective_year(
        export_service, workspace_id, names, anchor, effective_year
    )

    output_dir = Path(tempfile.mkdtemp(prefix="planalign-compare-export-"))
    try:
        selected = _resolve_export(export_service, workspace_id, scenario_ids, names)
        selected = _with_export_verdicts(
            selected, integrity_service, workspace, names, anchor
        )
        path = _build_export(
            export_service,
            selected,
            workspace.name,
            format,
            output_dir,
            requested_year,
        )
    except BaseException:
        shutil.rmtree(output_dir, ignore_errors=True)
        raise

    date_str = datetime.now().strftime("%Y%m%d")
    extension = "zip" if format == "parquet" else format
    filename = (
        f"{workspace.name.replace(' ', '_')}_scenario_comparison_{date_str}.{extension}"
    )
    return FileResponse(
        path=path,
        media_type=_EXPORT_MEDIA_TYPES[format],
        filename=filename,
        background=BackgroundTask(shutil.rmtree, output_dir, ignore_errors=True),
    )


@router.post(
    "/{workspace_id}/analytics/compare/summary-export",
    response_class=Response,
    responses={
        200: {
            "content": {SUMMARY_MEDIA_TYPE: {}},
            "description": "The Cost Comparison tables for the posted view.",
        },
        409: {"description": "A scenario has a newer run than the page loaded"},
    },
)
def export_comparison_summary(
    workspace_id: str,
    request: CostSummaryExportRequest,
    storage: WorkspaceStorage = Depends(get_storage),
    service: ComparisonSummaryExportService = Depends(
        get_comparison_summary_export_service
    ),
) -> Response:
    """Download the Cost Comparison page's tables as a small workbook.

    The page posts the figures it renders; the server adds scenario names, view
    labels and run provenance, and rejects figures from a superseded run.
    """
    workspace = storage.get_workspace(workspace_id)
    if not workspace:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Workspace {workspace_id} not found",
        )
    try:
        validate_request(request)
    except SummaryExportError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    scenario_ids = [item.scenario_id for item in request.scenarios]
    names = _completed_scenario_names(storage, workspace_id, scenario_ids)
    try:
        sources = service.sources(workspace_id, request, names)
    except StaleSummaryError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    notes: tuple[str, ...] = ()
    if request.view.effective_year is not None and effective_year_active(request.view):
        notes = tuple(
            history_warnings(
                service.db_resolver,
                workspace_id,
                request.view.anchor_scenario_id,
                names,
                request.view.effective_year,
            )
        )
    content = build_summary_workbook(
        request, sources, workspace.name, accuracy_notes=notes
    )
    date_str = datetime.now().strftime("%Y%m%d")
    filename = (
        f"{workspace.name.replace(' ', '_')}_cost_comparison_summary_{date_str}.xlsx"
    )
    return Response(
        content=content,
        media_type=SUMMARY_MEDIA_TYPE,
        # RFC 5987 form: workspace names may hold quotes or non-ASCII text.
        headers={
            "Content-Disposition": f"attachment; filename*=utf-8''{quote(filename)}"
        },
    )


@router.get(
    "/{workspace_id}/analytics/dc-plan/grandfathered-cost",
    response_model=GrandfatheredCostComparisonResponse,
)
def compare_grandfathered_cost(
    workspace_id: str,
    baseline_scenario: str = Query(...),
    scenarios: str = Query(...),
    cutoff_year: int = Query(..., ge=1900, le=2200),
    schedule_type: VestingScheduleType = Query(VestingScheduleType.IMMEDIATE),
    forfeiture_policy: ForfeiturePolicy = Query(
        ForfeiturePolicy.OFFSET_EMPLOYER_CONTRIBUTIONS
    ),
    storage: WorkspaceStorage = Depends(get_storage),
    analytics_service: AnalyticsService = Depends(get_analytics_service),
) -> GrandfatheredCostComparisonResponse:
    """Compose gross cost from baseline and proposed hire-date cohorts."""
    if not storage.get_workspace(workspace_id):
        raise HTTPException(
            status_code=404, detail=f"Workspace {workspace_id} not found"
        )

    scenario_ids = [item.strip() for item in scenarios.split(",") if item.strip()]
    if baseline_scenario not in scenario_ids:
        raise HTTPException(
            status_code=400, detail="Baseline scenario must be included in scenarios"
        )
    if not scenario_ids or len(scenario_ids) > MAX_SCENARIO_COMPARISON:
        raise HTTPException(
            status_code=400,
            detail=f"Select between 1 and {MAX_SCENARIO_COMPARISON} scenarios",
        )

    scenario_names = {}
    for scenario_id in scenario_ids:
        scenario = storage.get_scenario(workspace_id, scenario_id)
        if not scenario:
            raise HTTPException(
                status_code=404, detail=f"Scenario {scenario_id} not found"
            )
        if not has_selected_result(storage, workspace_id, scenario_id, scenario.status):
            raise HTTPException(
                status_code=400,
                detail=f"Scenario {scenario_id} has not completed successfully",
            )
        scenario_names[scenario_id] = scenario.name

    try:
        return analytics_service.get_grandfathered_cost_comparison(
            workspace_id,
            baseline_scenario,
            scenario_names,
            cutoff_year,
            VestingScheduleConfig(
                schedule_type=schedule_type,
                name=SCHEDULE_INFO[schedule_type].name,
            ),
            forfeiture_policy,
        )
    except VestingEvidenceError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        logger.warning("Scenario result not found: %s", exc)
        raise HTTPException(
            status_code=404, detail="Scenario result not found"
        ) from exc


# ---------------------------------------------------------------------------
# Winners & Losers
# ---------------------------------------------------------------------------


def get_winners_losers_service(
    storage: WorkspaceStorage = Depends(get_storage),
) -> WinnersLosersService:
    """Dependency to get winners/losers service."""
    return WinnersLosersService(storage)


@router.get(
    "/{workspace_id}/analytics/winners-losers",
    response_model=WinnersLosersResponse,
)
def get_winners_losers(
    workspace_id: str,
    plan_a: str = Query(..., description="Scenario ID for Plan A (reference)"),
    plan_b: str = Query(..., description="Scenario ID for Plan B (alternative)"),
    storage: WorkspaceStorage = Depends(get_storage),
    service: WinnersLosersService = Depends(get_winners_losers_service),
) -> WinnersLosersResponse:
    """
    Compare two scenarios and classify employees as winners, losers, or
    neutral based on total employer contributions (match + core).
    Uses the latest shared snapshot year; disjoint horizons return HTTP 422.
    """
    _validate_comparison_scenarios(storage, workspace_id, plan_a, plan_b)
    try:
        result = service.analyze(workspace_id, plan_a, plan_b)
    except IncompatibleSimulationYearsError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not result:
        raise HTTPException(
            status_code=500, detail="Failed to generate winners/losers analysis"
        )
    return result


def _validate_comparison_scenarios(
    storage: WorkspaceStorage,
    workspace_id: str,
    plan_a: str,
    plan_b: str,
) -> None:
    """Use identical result availability rules for summary and employee detail."""
    # Validate workspace
    workspace = storage.get_workspace(workspace_id)
    if not workspace:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Workspace {workspace_id} not found",
        )

    # Validate both scenarios exist and are completed
    for label, sid in [("Plan A", plan_a), ("Plan B", plan_b)]:
        scenario = storage.get_scenario(workspace_id, sid)
        if not scenario:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"{label} scenario {sid} not found",
            )
        if not has_selected_result(storage, workspace_id, sid, scenario.status):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"{label} scenario {sid} has not completed successfully",
            )


@router.get(
    "/{workspace_id}/analytics/winners-losers/employees",
    response_model=EmployeeImpactPage,
    responses={409: {"description": "Selected run or comparison year changed"}},
)
def get_winners_losers_employees(
    workspace_id: str,
    plan_a: str = Query(...),
    plan_b: str = Query(...),
    comparison_year: int = Query(
        ..., description="Year returned by the comparison summary"
    ),
    plan_a_run_id: str | None = Query(
        None, description="Run ID returned by the summary; omit for legacy results"
    ),
    plan_b_run_id: str | None = Query(
        None, description="Run ID returned by the summary; omit for legacy results"
    ),
    age_band: str | None = Query(None),
    tenure_band: str | None = Query(None),
    offset: int = Query(0, ge=0),
    limit: int = Query(25, ge=1, le=100),
    storage: WorkspaceStorage = Depends(get_storage),
    service: WinnersLosersService = Depends(get_winners_losers_service),
) -> EmployeeImpactPage:
    """Page compared employees by band/cell; changed evidence returns HTTP 409."""
    _validate_comparison_scenarios(storage, workspace_id, plan_a, plan_b)
    try:
        return service.employee_impacts(
            workspace_id,
            plan_a,
            plan_b,
            comparison_year,
            plan_a_run_id,
            plan_b_run_id,
            age_band,
            tenure_band,
            offset,
            limit,
        )
    except ComparisonEvidenceChangedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except IncompatibleSimulationYearsError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
