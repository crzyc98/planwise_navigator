"""File upload and validation router."""

import json
import logging
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Optional

import duckdb
from fastapi import APIRouter, File, Form, HTTPException, UploadFile, status

from ..config import get_settings
from ..errors import sanitize_error
from ..models.files import (
    AgeDistributionResponse,
    CompensationAnalysisRequest,
    CompensationByLevelResponse,
    CompensationSolverRequest,
    CompensationSolverResponse,
    FileUploadResponse,
    FileValidationRequest,
    FileValidationResponse,
    HireDateSplitRequest,
    HireDateSplitResponse,
    HoursDistributionResponse,
    LevelDistributionResponse,
    MinimumWagePreviewRequest,
    MinimumWagePreviewResponse,
    PartTimePctResponse,
    SetCensusPathRequest,
    SetCensusPathResponse,
)
from ..services.compensation_solver import CompensationSolver, WorkforceDynamics
from ..services.census_activation import activate_census, prefill_as_of
from ..services.census_as_of import suggest_census_as_of_date
from ..services.file_service import FileService
from ..services.import_service import ImportService
from ..services.path_guard import resolve_workspace_file_path
from ..services.sql_security import SQLSecurityError
from ..services.upload_stream import (
    UPLOAD_TEMP_PREFIX,
    stream_upload_to_tempfile,
    upload_suffix,
)
from ..storage.workspace_storage import WorkspaceStorage

logger = logging.getLogger(__name__)

MAX_UPLOAD_SIZE = (
    50 * 1024 * 1024
)  # 50 MB — router-level limit (tighter than service limit)


def get_workspace_storage() -> WorkspaceStorage:
    """Get workspace storage instance."""
    settings = get_settings()
    return WorkspaceStorage(settings.workspaces_root)


router = APIRouter()


def get_compensation_solver() -> CompensationSolver:
    """Get compensation solver instance."""
    settings = get_settings()
    return CompensationSolver(settings.workspaces_root)


def get_file_service() -> FileService:
    """Get file service instance."""
    settings = get_settings()
    return FileService(settings.workspaces_root)


def _invalid_census_path_http_error(exc: SQLSecurityError) -> HTTPException:
    """Return a uniform 400 response when a census path fails containment."""
    logger.warning("Rejected invalid census path: %s", exc)
    return HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail="Invalid census file path",
    )


@router.post(
    "/{workspace_id}/upload",
    response_model=FileUploadResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Upload census file",
    description="Upload a census file (Parquet or CSV) to a workspace's data directory",
)
async def upload_census_file(
    workspace_id: str,
    file: UploadFile = File(..., description="Census file (.parquet or .csv)"),
    date_formats: str = Form("{}"),
) -> FileUploadResponse:
    """Upload a census file to a workspace."""
    if get_workspace_storage().get_workspace(workspace_id) is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Workspace {workspace_id} not found",
        )
    service = get_file_service()

    # Validate file extension early
    if not file.filename:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No filename provided",
        )

    suffix = upload_suffix(file.filename)
    if suffix not in service.SUPPORTED_EXTENSIONS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"File must be .parquet or .csv, got: {suffix or 'no extension'}",
        )

    # Fast-reject via Content-Length header (can be missing or spoofed)
    if file.size and file.size > MAX_UPLOAD_SIZE:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"File exceeds {MAX_UPLOAD_SIZE // (1024 * 1024)}MB limit",
        )

    upload_path = await _stream_census_upload(
        file, service.upload_directory(workspace_id)
    )
    try:
        relative_path, metadata, absolute_path = _save_census_upload(
            service, workspace_id, upload_path, file.filename, date_formats
        )
    finally:
        upload_path.unlink(missing_ok=True)

    census_file_id, suggested_as_of = _register_and_activate_upload(
        workspace_id, absolute_path, metadata, file.filename
    )

    return FileUploadResponse(
        success=True,
        file_path=relative_path,
        file_name=file.filename,
        file_size_bytes=metadata["file_size_bytes"],
        row_count=metadata["row_count"],
        columns=metadata["columns"],
        upload_timestamp=datetime.now(timezone.utc),
        validation_warnings=metadata.get("validation_warnings", []),
        structured_warnings=metadata.get("structured_warnings", []),
        data_quality_warnings=metadata.get("data_quality_warnings", []),
        column_renames=metadata.get("column_renames", []),
        original_filename=metadata.get("original_filename"),
        hourly_rate_summary=metadata.get("hourly_rate_summary"),
        census_file_id=census_file_id,
        census_as_of_date=suggested_as_of,
    )


async def _stream_census_upload(file: UploadFile, directory: Path) -> Path:
    """Stream an upload to a uniquely named file in the workspace data folder."""
    suffix = upload_suffix(file.filename or "")
    try:
        path, _ = await stream_upload_to_tempfile(
            file,
            suffix=suffix,
            max_file_bytes=MAX_UPLOAD_SIZE,
            directory=directory,
            prefix=UPLOAD_TEMP_PREFIX,
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=sanitize_error(logger, "Failed to read file"),
        ) from e
    return path


def _save_census_upload(
    service: FileService,
    workspace_id: str,
    upload_path: Path,
    filename: str,
    date_formats: str,
) -> tuple[str, dict, str]:
    """Convert and validate a streamed census upload; map failures to HTTP."""
    try:
        selected_formats = json.loads(date_formats)
        if not isinstance(selected_formats, dict) or not all(
            isinstance(key, str) and isinstance(value, str)
            for key, value in selected_formats.items()
        ):
            raise ValueError("Date formats must map column names to format strings")
        return service.save_uploaded_path(
            workspace_id=workspace_id,
            source=upload_path,
            filename=filename,
            date_formats=selected_formats,
        )
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(e),
        )
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=sanitize_error(logger, "Failed to save file"),
        ) from e


def _suggested_as_of(census_path: str) -> Optional[date]:
    """The prefill for the as-of prompt: Dec 31 of the engine's census year."""
    with duckdb.connect(":memory:") as conn:
        conn.read_parquet(census_path).create_view("census")
        columns = {r[0] for r in conn.execute("DESCRIBE census").fetchall()}
        if "employee_hire_date" not in columns:
            return None
        return suggest_census_as_of_date(conn, "census", "employee_hire_date")


def _register_and_activate_upload(
    workspace_id: str, absolute_path: str, metadata: dict, filename: str
) -> tuple[Optional[str], Optional[date]]:
    """List the upload in Imported Files and make it the workspace census.

    The suggested as-of date is stored until the analyst confirms or changes
    it. Neither step fails the upload: the file is saved either way.
    """
    storage = get_workspace_storage()
    try:
        inferred = _suggested_as_of(absolute_path)
    except duckdb.Error as e:
        logger.warning(f"Could not suggest a census as-of date: {e}")
        inferred = None
    suggested = prefill_as_of(storage, workspace_id, inferred)
    file_id: Optional[str] = None
    try:
        file_id = (
            ImportService(workspaces_root=get_settings().workspaces_root)
            .register_external_parquet(
                workspace_id=workspace_id,
                storage_path=absolute_path,
                original_filename=metadata.get("original_filename") or filename,
                row_count=metadata["row_count"],
                columns=metadata["columns"],
                file_size_bytes=metadata["file_size_bytes"],
                census_as_of_date=suggested,
            )
            .file_id
        )
    except Exception as e:
        logger.warning(f"Failed to register uploaded census in imports index: {e}")
    try:
        if not activate_census(storage, workspace_id, absolute_path, suggested):
            logger.warning(f"Workspace {workspace_id} not found; census not set")
    except Exception as e:
        logger.warning(f"Failed to update workspace config with census path: {e}")
    return file_id, suggested


@router.post(
    "/{workspace_id}/validate-path",
    response_model=FileValidationResponse,
    summary="Validate file path",
    description="Validate a file path and return metadata if valid",
)
def validate_file_path(
    workspace_id: str,
    request: FileValidationRequest,
) -> FileValidationResponse:
    """Validate a file path and return metadata."""
    service = get_file_service()

    try:
        result = service.validate_path(
            workspace_id=workspace_id,
            file_path=request.file_path,
        )
    except SQLSecurityError as e:
        raise _invalid_census_path_http_error(e) from e

    return FileValidationResponse(
        file_path=request.file_path,
        **result,
    )


def _validated_census(
    service: FileService, workspace_id: str, file_path: str
) -> tuple[dict, str]:
    """The file's validation result and its resolved path in the workspace.

    The census is stored by that resolved path (#1349).
    """
    try:
        result = service.validate_path(workspace_id=workspace_id, file_path=file_path)
        resolved = resolve_workspace_file_path(
            service.workspaces_root, workspace_id, file_path
        )
    except SQLSecurityError as e:
        raise _invalid_census_path_http_error(e) from e
    if not result.get("valid"):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=result.get("error_message", "Invalid or unreadable file path"),
        )
    return result, str(resolved)


@router.post(
    "/{workspace_id}/set-census-path",
    response_model=SetCensusPathResponse,
    summary="Set census path",
    description="Assign an existing Parquet file as the workspace census data source",
)
def set_census_path(
    workspace_id: str,
    request: SetCensusPathRequest,
) -> SetCensusPathResponse:
    """Validate an existing file path and write it to the workspace census config."""
    storage = get_workspace_storage()
    if storage.get_workspace(workspace_id) is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Workspace {workspace_id} not found",
        )
    service = get_file_service()
    result, resolved = _validated_census(service, workspace_id, request.file_path)
    # The file's own as-of date, or none, so the old census's date never stays.
    record = ImportService(
        workspaces_root=service.workspaces_root
    ).find_parquet_by_path(workspace_id, resolved)
    activate_census(
        storage,
        workspace_id,
        resolved,
        record.census_as_of_date if record else None,
    )

    return SetCensusPathResponse(
        success=True,
        file_path=request.file_path,
        row_count=result.get("row_count") or 0,
    )


@router.post(
    "/{workspace_id}/analyze-age-distribution",
    summary="Analyze age distribution from census",
    description="Analyze the age distribution of employees in a census file to match hiring patterns",
)
def analyze_age_distribution(
    workspace_id: str,
    request: FileValidationRequest,
) -> AgeDistributionResponse:
    """Analyze age distribution from census data."""
    service = get_file_service()

    try:
        result = service.analyze_age_distribution(
            workspace_id=workspace_id,
            file_path=request.file_path,
            as_of_date=request.as_of_date,
        )
        return AgeDistributionResponse(**result)
    except SQLSecurityError as e:
        raise _invalid_census_path_http_error(e) from e
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(e),
        )
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=sanitize_error(logger, "Failed to analyze census"),
        ) from e


@router.post(
    "/{workspace_id}/analyze-part-time-pct",
    summary="Analyze part-time percentage from census",
    description=(
        "Compute the fraction of census employees whose annualized hours "
        "(scheduled_hours_per_week * 52 or annualized hours_worked) fall below 1,000. "
        "Returns column_present=false when the census file lacks both columns."
    ),
)
def analyze_part_time_pct(
    workspace_id: str,
    request: FileValidationRequest,
) -> PartTimePctResponse:
    """Analyze part-time percentage from census data."""
    service = get_file_service()

    try:
        result = service.analyze_part_time_pct(
            workspace_id=workspace_id,
            file_path=request.file_path,
        )
        return PartTimePctResponse(**result)
    except SQLSecurityError as e:
        raise _invalid_census_path_http_error(e) from e
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(e),
        )
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=sanitize_error(logger, "Failed to analyze census"),
        ) from e


@router.post(
    "/{workspace_id}/analyze-hours-distribution",
    summary="Analyze annual hours distribution from census",
    description=(
        "Compute annual-hours bands and empirical pay factors from "
        "scheduled_hours_per_week or annualized hours_worked."
    ),
)
def analyze_hours_distribution(
    workspace_id: str,
    request: FileValidationRequest,
) -> HoursDistributionResponse:
    """Analyze annual-hours bands from census data for new-hire schedule fitting."""
    service = get_file_service()
    pay_basis = "earnings"
    try:
        storage = get_workspace_storage()
        workspace = storage.get_workspace(workspace_id)
        if workspace is not None:
            setup = workspace.base_config.get("setup", {})
            if (
                isinstance(setup, dict)
                and setup.get("census_pay_basis") == "annual_rate"
            ):
                pay_basis = "annual_rate"
    except Exception:
        pay_basis = "earnings"

    try:
        result = service.analyze_hours_distribution(
            workspace_id=workspace_id,
            file_path=request.file_path,
            census_pay_basis=pay_basis,
        )
        return HoursDistributionResponse(**result)
    except SQLSecurityError as e:
        raise _invalid_census_path_http_error(e) from e
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(e),
        )
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=sanitize_error(logger, "Failed to analyze census"),
        ) from e


@router.post(
    "/{workspace_id}/analyze-minimum-wage",
    response_model=MinimumWagePreviewResponse,
    summary="Preview minimum wage steps on a census",
    description=(
        "Hourly rates of the census's active employees and, for each step, how "
        "many are below the new minimum and the annual pay it adds, as of the "
        "census date. hourly_rate_summary is null when the census has no hourly columns."
    ),
)
def analyze_minimum_wage(
    workspace_id: str,
    request: MinimumWagePreviewRequest,
) -> MinimumWagePreviewResponse:
    """Preview minimum wage steps from census data."""
    service = get_file_service()

    try:
        result = service.analyze_minimum_wage(
            workspace_id=workspace_id,
            file_path=request.file_path,
            steps=[(step.hourly_rate, step.effective_date) for step in request.steps],
        )
        return MinimumWagePreviewResponse(**result)
    except SQLSecurityError as e:
        raise _invalid_census_path_http_error(e) from e
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(e),
        )
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=sanitize_error(logger, "Failed to analyze census"),
        ) from e


@router.post(
    "/{workspace_id}/analyze-hire-date-split",
    response_model=HireDateSplitResponse,
    summary="Preview how a census splits on a hire-date cutoff",
    description=(
        "Aggregate headcount, pay, and share of total pay for the workforce a "
        "run starts with (marked active, no termination date), split into hired "
        "before, hired on or after, and no hire date, around an inclusive "
        "YYYY-MM-DD cutoff. Parses hire dates and deduplicates employees as in "
        "stg_census_data. Also counts every deduplicated census employee with no "
        "hire date, including those a run does not start with. "
        "Returns aggregates only."
    ),
)
def analyze_hire_date_split(
    workspace_id: str,
    request: HireDateSplitRequest,
) -> HireDateSplitResponse:
    """Preview how the workforce a run starts with splits on a hire-date cutoff."""
    service = get_file_service()

    try:
        result = service.analyze_hire_date_split(
            workspace_id=workspace_id,
            file_path=request.file_path,
            cutoff_date=request.cutoff_date,
        )
        return HireDateSplitResponse(**result)
    except SQLSecurityError as e:
        raise _invalid_census_path_http_error(e) from e
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(e),
        )
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=sanitize_error(logger, "Failed to analyze census"),
        ) from e


@router.post(
    "/{workspace_id}/analyze-compensation-by-level",
    summary="Analyze compensation ranges by job level",
    description=(
        "Analyze compensation min/max/median/percentiles by job level from census data. "
        "By default, focuses on employees hired in the last 4 years for more relevant new hire targeting. "
        "Use lookback_years=0 to analyze all employees."
    ),
)
def analyze_compensation_by_level(
    workspace_id: str,
    request: CompensationAnalysisRequest,
) -> CompensationByLevelResponse:
    """Analyze compensation ranges by job level from census data."""
    service = get_file_service()

    try:
        result = service.analyze_compensation_by_level(
            workspace_id=workspace_id,
            file_path=request.file_path,
            lookback_years=request.lookback_years,
            full_time_only=request.full_time_only,
        )
        return CompensationByLevelResponse(**result)
    except SQLSecurityError as e:
        raise _invalid_census_path_http_error(e) from e
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(e),
        )
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=sanitize_error(logger, "Failed to analyze census"),
        ) from e


@router.post(
    "/{workspace_id}/solve-compensation-growth",
    response_model=CompensationSolverResponse,
    summary="Solve for compensation parameters",
    description=(
        "Given a target average compensation growth rate (e.g., 2% per year), "
        "solve for the COLA, merit budget, promotion increase, and promotion budget "
        "that achieve that target. IMPORTANTLY, this solver accounts for workforce "
        "dynamics (turnover and new hire compensation) which significantly impact "
        "average compensation growth."
    ),
)
def solve_compensation_growth(
    workspace_id: str,
    request: CompensationSolverRequest,
) -> CompensationSolverResponse:
    """
    Solve for compensation parameters given a target growth rate.

    This is the "magic button" that clients can use to say "I want 2% average
    compensation growth" and get back the recommended COLA, merit, and promotion
    settings to achieve that target.

    The solver uses the CORRECT formula that accounts for workforce dynamics:
        Next_Year_Avg = (Stayers × Avg × (1 + raise_rate) + NewHires × NH_Avg) / Total
        Growth = (Next_Year_Avg / Current_Avg) - 1

    This is critical because turnover and new hires often have a significant
    (usually negative) impact on average compensation growth, even with generous
    raises for existing employees.
    """
    solver = get_compensation_solver()

    # Build workforce dynamics from request parameters
    dynamics = None
    if any(
        [
            request.turnover_rate is not None,
            request.workforce_growth_rate is not None,
            request.new_hire_comp_ratio is not None,
        ]
    ):
        dynamics = WorkforceDynamics(
            turnover_rate=(
                request.turnover_rate if request.turnover_rate is not None else 0.15
            ),
            workforce_growth_rate=(
                request.workforce_growth_rate
                if request.workforce_growth_rate is not None
                else 0.03
            ),
            new_hire_comp_ratio=(
                request.new_hire_comp_ratio
                if request.new_hire_comp_ratio is not None
                else 0.85
            ),
        )

    try:
        if request.file_path:
            result = solver.solve_with_census(
                workspace_id=workspace_id,
                file_path=request.file_path,
                target_growth_rate=request.target_growth_rate,
                promotion_increase=request.promotion_increase,
                cola_to_merit_ratio=request.cola_to_merit_ratio,
                workforce_dynamics=dynamics,
            )
            # Get level distribution for response
            try:
                distributions, _, _ = solver.analyze_workforce_for_solver(
                    workspace_id, request.file_path
                )
                level_dist = [
                    LevelDistributionResponse(
                        level=d.level,
                        name=d.name,
                        headcount=d.headcount,
                        percentage=round(d.percentage * 100, 1),
                        avg_compensation=round(d.avg_compensation, 2),
                        promotion_rate=round(d.promotion_rate * 100, 1),
                    )
                    for d in distributions
                ]
            except SQLSecurityError:
                raise
            except Exception:
                level_dist = None
        else:
            result = solver.solve_for_target_growth(
                target_growth_rate=request.target_growth_rate,
                promotion_increase=request.promotion_increase,
                cola_to_merit_ratio=request.cola_to_merit_ratio,
                workforce_dynamics=dynamics,
            )
            level_dist = None

        return CompensationSolverResponse(
            target_growth_rate=round(request.target_growth_rate * 100, 2),
            cola_rate=result.cola_rate,
            merit_budget=result.merit_budget,
            promotion_increase=result.promotion_increase,
            promotion_budget=result.promotion_budget,
            achieved_growth_rate=result.achieved_growth_rate,
            growth_gap=result.growth_gap,
            cola_contribution=result.cola_contribution,
            merit_contribution=result.merit_contribution,
            promo_contribution=result.promo_contribution,
            turnover_contribution=result.turnover_contribution,
            total_headcount=result.total_headcount,
            avg_compensation=result.avg_compensation,
            weighted_promotion_rate=result.weighted_promotion_rate,
            turnover_rate=result.turnover_rate,
            workforce_growth_rate=result.workforce_growth_rate,
            new_hire_comp_ratio=result.new_hire_comp_ratio,
            recommended_new_hire_ratio=result.recommended_new_hire_ratio,
            recommended_scale_factor=result.recommended_scale_factor,
            level_distribution=level_dist,
            warnings=result.warnings,
        )

    except SQLSecurityError as e:
        logger.warning("Rejected invalid census path in compensation solver: %s", e)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid census file path",
        ) from e
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(e),
        )
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=sanitize_error(logger, "Failed to solve compensation growth"),
        ) from e
