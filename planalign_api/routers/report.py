"""Scenario report download endpoints."""

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse

from ..config import APISettings, get_settings
from ..models.report import ReportCohort, ReportCostView
from ..services.report_service import (
    ReportNotFoundError,
    ReportOptions,
    ReportRequestError,
    build_scenario_report,
    render_report,
)
from ..storage.workspace_storage import WorkspaceStorage

router = APIRouter()


def _report_options(
    cohort: ReportCohort = Query(
        "all", description="Employee cohort included in the report"
    ),
    cost_view: ReportCostView = Query(
        "gross", description="Whether to include net-of-forfeiture slides and figures"
    ),
    vesting_schedule: str | None = Query(
        None, description="Vesting schedule type used when cost_view is net"
    ),
    forfeiture_policy: str | None = Query(
        None, description="Forfeiture policy used when cost_view is net"
    ),
    grandfather_existing: bool = Query(
        False, description="Keep existing employees on the anchor design"
    ),
    grandfather_cutoff_year: int | None = Query(
        None, description="Cutoff year separating existing employees from new hires"
    ),
    effective_year: int | None = Query(
        None, description="First year alternative designs take effect"
    ),
    subtitle: str | None = Query(
        None,
        max_length=160,
        description="Optional neutral presentation subtitle shown on slide headers",
    ),
    include_appendix: bool = Query(
        True,
        description="Include detailed audit tables, census tie-out, notes, and provenance",
    ),
) -> ReportOptions:
    return ReportOptions(
        cohort=cohort,
        cost_view=cost_view,
        vesting_schedule=vesting_schedule,
        forfeiture_policy=forfeiture_policy,
        grandfather_existing=grandfather_existing,
        grandfather_cutoff_year=grandfather_cutoff_year,
        effective_year=effective_year,
        subtitle=subtitle,
        include_appendix=include_appendix,
    )


@router.get(
    "/{workspace_id}/scenarios/{scenario_id}/report",
    response_class=FileResponse,
)
def download_scenario_report(
    workspace_id: str,
    scenario_id: str,
    format: str = Query("pdf", pattern="^(pdf|pptx|html)$"),
    compare: str | None = Query(
        None, description="Comma-separated comparison scenario IDs"
    ),
    anchor: str | None = Query(
        None,
        description=(
            "Scenario that differences are measured against; must be one of the "
            "selected scenarios. Defaults to the scenario in the path."
        ),
    ),
    options: ReportOptions = Depends(_report_options),
    settings: APISettings = Depends(get_settings),
) -> FileResponse:
    if options.cost_view == "net" and format != "pptx":
        raise HTTPException(
            status_code=400,
            detail=(
                "Net-of-forfeiture reporting is only supported for PowerPoint "
                "(pptx) exports; use format=pptx or cost_view=gross."
            ),
        )
    storage = WorkspaceStorage(settings.workspaces_root)
    try:
        report = build_scenario_report(
            storage,
            workspace_id,
            scenario_id,
            (
                [item.strip() for item in compare.split(",") if item.strip()]
                if compare
                else None
            ),
            anchor=anchor,
            options=options,
        )
    except ReportNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ReportRequestError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    directory = TemporaryDirectory(prefix="planalign-report-")
    output = Path(directory.name) / f"{scenario_id}-report.{format}"
    try:
        render_report(report, output, format)
    except RuntimeError as exc:
        directory.cleanup()
        raise HTTPException(status_code=501, detail=str(exc)) from exc
    response = FileResponse(
        output,
        filename=output.name,
        media_type={
            "pdf": "application/pdf",
            "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
            "html": "text/html",
        }[format],
    )
    response.background = _cleanup(directory)
    return response


def _cleanup(directory: TemporaryDirectory):
    from starlette.background import BackgroundTask

    return BackgroundTask(directory.cleanup)
