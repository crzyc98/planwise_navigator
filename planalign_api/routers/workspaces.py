"""Workspace management endpoints."""

import logging
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any, BinaryIO, Dict, Iterator, List, Literal, Optional
from urllib.parse import quote

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    UploadFile,
    status,
)
from fastapi.responses import FileResponse, Response, StreamingResponse
from starlette.background import BackgroundTask

from ..config import APISettings, get_settings
from ..errors import sanitize_error, sanitize_job_error
from ..models.export import (
    BulkExportRequest,
    BulkExportStatus,
    BulkImportStatus,
    ConflictResolution,
    ExportStatus,
    ImportResponse,
    ImportStatus,
    ImportValidationResponse,
)
from ..models.workspace import (
    Workspace,
    WorkspaceCreate,
    WorkspacePage,
    WorkspaceResponse,
    WorkspaceSummary,
    WorkspaceUpdate,
)
from ..services.bulk_export_store import (
    BulkExportBusyError,
    DeleteOutcome,
    remove_orphan_export_dirs,
)
from ..services.export_service import (
    ExportService,
    ExportWorkspaceNotFoundError,
    ExportWorkspaceRunningError,
    MAX_IMPORT_SIZE_BYTES,
    SINGLE_EXPORT_DIR_PREFIX,
)
from ..services.client_paths import workspace_paths
from ..services.seed_config_validator import (
    seed_errors_for_client,
    new_hazard_band_mismatches,
    validate_seed_configs,
)
from ..services.path_guard import PathGuardError, ProtectedPathError
from ..services.upload_stream import stream_upload_to_tempfile
from ..services.workspace_service import new_workspace_defaults
from ..storage.workspace_storage import WorkspaceStorage

router = APIRouter()

logger = logging.getLogger(__name__)

# Request-level ceiling for /bulk-import, independent of the 1 GiB per-archive
# limit: a bulk request may legitimately carry several max-size archives, so
# this bounds total temp-disk consumption per request rather than per file.
MAX_BULK_IMPORT_SIZE_BYTES = 8 * 1024 * 1024 * 1024


_export_services: Dict[Path, ExportService] = {}
_ARCHIVE_CHUNK_BYTES = 1024 * 1024


def get_storage(settings: APISettings = Depends(get_settings)) -> WorkspaceStorage:
    """Dependency to get workspace storage."""
    return WorkspaceStorage(settings.workspaces_root)


def get_export_service(
    storage: WorkspaceStorage = Depends(get_storage),
    settings: APISettings = Depends(get_settings),
) -> ExportService:
    """Dependency to get export service, retaining bulk operation state."""
    root = storage.workspaces_root.resolve()
    service = _export_services.get(root)
    if service is None:
        service = ExportService(storage, settings)
        _export_services[root] = service
    else:
        service.storage = storage
        service.settings = settings
    return service


async def get_default_config(
    settings: APISettings = Depends(get_settings),
) -> Dict[str, Any]:
    """Get default configuration for new workspaces."""
    import yaml  # type: ignore[import]  # types-PyYAML not in CI deps

    if settings.default_config_path.exists():
        with open(settings.default_config_path) as f:
            return new_workspace_defaults(yaml.safe_load(f))

    # Built-in defaults
    return new_workspace_defaults(
        {
            "simulation": {
                "start_year": 2025,
                "end_year": 2027,
                "random_seed": 42,
                "target_growth_rate": 0.03,
            },
            "compensation": {
                "cola_rate": 0.02,
                "merit_budget": 0.035,
            },
            "workforce": {
                "total_termination_rate": 0.12,
            },
            "enrollment": {
                "auto_enrollment": {"enabled": True},
            },
            "employer_match": {
                "active_formula": "simple_match",
                "formulas": {
                    "simple_match": {
                        "name": "Simple Match",
                        "type": "simple",
                        "match_rate": 0.50,
                        "max_match_percentage": 0.06,
                    },
                },
                # E046: New match mode defaults (empty tiers = not configured)
                "tenure_match_tiers": [],
                "points_match_tiers": [],
                # Feature 099: tenure-graded multi-tier defaults (empty bands = not configured)
                "tenure_graded_bands": [],
            },
            "employer_core_contribution": {
                "enabled": True,
                "status": "flat",
                "contribution_rate": 0.03,
            },
        }
    )


@router.get("", response_model=WorkspacePage)
def list_workspaces(
    q: Optional[str] = Query(None, max_length=200),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    sort: Literal["name", "updated", "last_activity"] = Query("name"),
    lifecycle: Literal["active", "archived", "all"] = Query("all"),
    storage: WorkspaceStorage = Depends(get_storage),
) -> WorkspacePage:
    """
    List all workspaces.

    Returns summary information for each workspace including scenario count
    and storage usage.
    """
    items, total = storage.search_workspaces(
        query=q,
        limit=limit,
        offset=offset,
        sort=sort,
        lifecycle=lifecycle,
    )
    return WorkspacePage(items=items, total=total, limit=limit, offset=offset)


@router.get("/recent", response_model=List[WorkspaceSummary])
def list_recent_workspaces(
    limit: int = Query(5, ge=1, le=20),
    storage: WorkspaceStorage = Depends(get_storage),
) -> List[WorkspaceSummary]:
    """Return a cheap active-workspace page ordered by recorded activity."""
    items, _ = storage.search_workspaces(
        lifecycle="active", limit=limit, sort="last_activity"
    )
    return items


def _validate_base_config_seeds(
    base_config: Optional[Dict[str, Any]],
    stored: Optional[Dict[str, Any]] = None,
    resolved: Optional[Dict[str, Any]] = None,
) -> None:
    """Validate seed config sections in base_config atomically.

    Also refuses a band left without a promotion multiplier row, unless the
    ``stored`` config already had that mismatch (#1397). ``resolved`` is
    ``base_config`` as the engine resolves it, so a section left out counts
    with the defaults it falls back to.
    """
    if not base_config:
        return
    errors = validate_seed_configs(base_config) or new_hazard_band_mismatches(
        stored, resolved or base_config
    )
    if errors:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "message": "Validation failed",
                "errors": seed_errors_for_client(errors),
            },
        )


@router.post("", response_model=WorkspaceResponse, status_code=status.HTTP_201_CREATED)
def create_workspace(
    data: WorkspaceCreate,
    storage: WorkspaceStorage = Depends(get_storage),
    default_config: Dict[str, Any] = Depends(get_default_config),
) -> Workspace:
    """
    Create a new workspace.

    If no base_config is provided, uses the system default configuration.
    """
    _validate_base_config_seeds(data.base_config)
    workspace = storage.create_workspace(data, default_config)
    if data.base_config is not None:
        workspace = _store_census_as_checked(storage, workspace, default_config)
    return _for_client(storage, workspace)


def _store_census_as_checked(
    storage: WorkspaceStorage, workspace: Workspace, default_config: Dict[str, Any]
) -> Workspace:
    """Apply the save-time census check to a new workspace's base config.

    The check resolves paths against the workspace folder, so it runs once the
    workspace exists; a refused path removes the new workspace again. A census
    path left as the defaults give it is kept as it is.
    """
    try:
        base_config = workspace_paths(storage, workspace.id).config_from_client(
            workspace.base_config, default_config
        )
    except PathGuardError:
        storage.delete_workspace(workspace.id)
        raise
    if base_config == workspace.base_config:
        return workspace
    updated = storage.update_workspace(workspace.id, base_config=base_config)
    return updated or workspace


@router.get("/{workspace_id}", response_model=WorkspaceResponse)
def get_workspace(
    workspace_id: str,
    storage: WorkspaceStorage = Depends(get_storage),
) -> Workspace:
    """
    Get a workspace by ID.

    Returns the full workspace including base configuration.
    """
    workspace = storage.get_workspace(workspace_id)
    if not workspace:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Workspace {workspace_id} not found",
        )
    return _for_client(storage, workspace)


@router.put("/{workspace_id}", response_model=WorkspaceResponse)
def update_workspace(
    workspace_id: str,
    data: WorkspaceUpdate,
    storage: WorkspaceStorage = Depends(get_storage),
) -> Workspace:
    """
    Update a workspace.

    Allows updating name, description, and base configuration.
    Validates seed config sections (promotion_hazard, age_bands, tenure_bands)
    atomically — if any section is invalid, the entire update is rejected.
    """
    if data.base_config and storage.get_workspace(workspace_id) is not None:
        _validate_base_config_seeds(
            data.base_config,
            storage.merge_overrides(workspace_id, {}),
            storage.preview_base_config(workspace_id, data.base_config),
        )

    workspace = storage.update_workspace(
        workspace_id,
        name=data.name,
        description=data.description,
        base_config=_base_config_from_client(storage, workspace_id, data.base_config),
        lifecycle=data.lifecycle,
    )
    if not workspace:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Workspace {workspace_id} not found",
        )
    return _for_client(storage, workspace)


def _for_client(storage: WorkspaceStorage, workspace: Workspace) -> Workspace:
    """``workspace`` with its census path relative to the workspace (#1311)."""
    paths = workspace_paths(storage, workspace.id)
    return workspace.model_copy(
        update={"base_config": paths.config_for_client(workspace.base_config)}
    )


def _base_config_from_client(
    storage: WorkspaceStorage, workspace_id: str, base_config: Optional[Dict[str, Any]]
) -> Optional[Dict[str, Any]]:
    """A client's base config with the census path as it is stored."""
    saved = storage.get_workspace(workspace_id)
    if base_config is None or saved is None:
        return base_config
    return workspace_paths(storage, workspace_id).config_from_client(
        base_config, saved.base_config
    )


@router.delete("/{workspace_id}")
def delete_workspace(
    workspace_id: str,
    storage: WorkspaceStorage = Depends(get_storage),
) -> Dict[str, bool]:
    """
    Delete a workspace.

    WARNING: This deletes all scenarios and results in the workspace.
    """
    try:
        success = storage.delete_workspace(workspace_id)
    except PathGuardError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )
    except ProtectedPathError as exc:
        logger.warning("Refused workspace deletion for %s: %s", workspace_id, exc)
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Workspace {workspace_id} not found",
        )
    if not success:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Workspace {workspace_id} not found",
        )
    return {"success": True}


# ==================== Export Endpoints ====================


def _export_into(
    export_service: ExportService, workspace_id: str, export_dir: Path
) -> tuple[Path, str]:
    """Write a workspace archive into ``export_dir``; map failures to HTTP errors."""
    try:
        archive_path, result = export_service.export_workspace(
            workspace_id, output_dir=export_dir
        )
    except ExportWorkspaceNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Workspace not found",
        ) from exc
    except ExportWorkspaceRunningError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Cannot export workspace while simulation is running",
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=sanitize_error(logger, "Failed to export workspace"),
        ) from exc
    if result.status != ExportStatus.SUCCESS or not archive_path.exists():
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=sanitize_error(logger, "Failed to export workspace"),
        )
    return archive_path, result.filename


@router.post("/{workspace_id}/export")
def export_workspace(
    workspace_id: str,
    export_service: ExportService = Depends(get_export_service),
) -> FileResponse:
    """
    Export a workspace as a 7z archive.

    Returns a downloadable archive containing the workspace data and manifest.
    The archive filename includes the workspace name and timestamp.

    Raises:
        404: Workspace not found
        409: Simulation is currently running
    """
    export_dir = Path(tempfile.mkdtemp(prefix=SINGLE_EXPORT_DIR_PREFIX))
    try:
        archive_path, filename = _export_into(export_service, workspace_id, export_dir)
    except BaseException:
        shutil.rmtree(export_dir, ignore_errors=True)
        raise

    return FileResponse(
        path=archive_path,
        filename=filename,
        media_type="application/x-7z-compressed",
        background=BackgroundTask(shutil.rmtree, export_dir, ignore_errors=True),
    )


@router.post(
    "/bulk-export",
    response_model=BulkExportStatus,
    responses={429: {"description": "Too many bulk exports are running"}},
)
def start_bulk_export(
    request: BulkExportRequest,
    export_service: ExportService = Depends(get_export_service),
) -> BulkExportStatus:
    """
    Start a bulk export operation.

    Returns an operation ID for tracking progress.
    Use GET /bulk-export/{operation_id} to check status.
    """
    try:
        status_obj = export_service.start_bulk_export(request.workspace_ids)
    except BulkExportBusyError as exc:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=str(exc)
        ) from exc

    # Execute export in background (synchronously for now)
    finished = export_service.execute_bulk_export(
        status_obj.operation_id, request.workspace_ids
    )
    if finished is None:  # removed by shutdown while it ran
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="The API shut down while the export ran.",
        )
    return finished


@router.get("/bulk-export/{operation_id}", response_model=BulkExportStatus)
def get_bulk_export_status(
    operation_id: str,
    export_service: ExportService = Depends(get_export_service),
) -> BulkExportStatus:
    """
    Get status of a bulk export operation.

    Returns progress information including completed exports.
    """
    status_obj = export_service.get_bulk_export_status(operation_id)
    if status_obj is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Operation {operation_id} not found",
        )
    return status_obj


def _attachment_header(filename: str) -> str:
    """Content-Disposition for a download, as Starlette's FileResponse builds it."""
    quoted = quote(filename)
    if quoted != filename:
        return f"attachment; filename*=utf-8''{quoted}"
    return f'attachment; filename="{filename}"'


def _iter_archive(handle: BinaryIO) -> Iterator[bytes]:
    with handle:
        while chunk := handle.read(_ARCHIVE_CHUNK_BYTES):
            yield chunk


@router.get("/bulk-export/{operation_id}/download/{workspace_id}")
def download_bulk_export(
    operation_id: str,
    workspace_id: str,
    export_service: ExportService = Depends(get_export_service),
) -> StreamingResponse:
    """
    Download an individual archive from a bulk export operation.

    Each workspace in a bulk export generates its own archive. Archives can be
    downloaded again until an hour after the export finished, or until the
    operation is deleted.
    """
    opened = export_service.open_bulk_export_archive(operation_id, workspace_id)
    if opened is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Archive not found for workspace {workspace_id} in operation {operation_id}",
        )
    handle, filename = opened
    return StreamingResponse(
        _iter_archive(handle),
        media_type="application/x-7z-compressed",
        headers={
            "Content-Disposition": _attachment_header(filename),
            "Content-Length": str(os.fstat(handle.fileno()).st_size),
        },
        background=BackgroundTask(handle.close),
    )


@router.delete(
    "/bulk-export/{operation_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={
        404: {"description": "Operation not found"},
        409: {"description": "Operation is still running"},
    },
)
def delete_bulk_export(
    operation_id: str,
    export_service: ExportService = Depends(get_export_service),
) -> Response:
    """Remove a finished bulk export's archives before they expire."""
    outcome = export_service.delete_bulk_export(operation_id)
    if outcome == DeleteOutcome.NOT_FOUND:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Operation {operation_id} not found",
        )
    if outcome == DeleteOutcome.RUNNING:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Operation {operation_id} is still running",
        )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def prune_bulk_exports() -> None:
    """Remove expired bulk exports and leftover export directories.

    Runs at startup and periodically; leftovers are removed even before any
    export service exists.
    """
    for service in list(_export_services.values()):
        service.prune_stale_bulk_exports()
    remove_orphan_export_dirs()


def clear_bulk_exports() -> None:
    """Remove every bulk export archive (shutdown)."""
    for service in list(_export_services.values()):
        service.clear_bulk_exports()


# ==================== Import Endpoints ====================


@router.post("/import/validate", response_model=ImportValidationResponse)
async def validate_import(
    file: UploadFile = File(...),
    export_service: ExportService = Depends(get_export_service),
) -> ImportValidationResponse:
    """
    Validate an archive before import.

    Checks archive integrity, manifest validity, and name conflicts.
    Returns validation result with any conflicts or warnings.
    """
    temp_path, file_size = await stream_upload_to_tempfile(
        file,
        suffix=".7z",
        max_file_bytes=MAX_IMPORT_SIZE_BYTES,
    )

    try:
        result = export_service.validate_archive(temp_path, file_size)
        return result
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=sanitize_error(logger, "Failed to validate archive"),
        ) from exc
    finally:
        temp_path.unlink(missing_ok=True)


@router.post("/import", response_model=ImportResponse)
async def import_workspace(
    file: UploadFile = File(...),
    conflict_resolution: Optional[str] = Form(None),
    new_name: Optional[str] = Form(None),
    export_service: ExportService = Depends(get_export_service),
) -> ImportResponse:
    """
    Import a workspace from a 7z archive.

    If a name conflict exists, provide conflict_resolution:
    - 'rename': Use new_name or auto-generated unique name
    - 'replace': Delete existing workspace and import
    - 'skip': Skip this import (not applicable for single import)
    """
    temp_path, _ = await stream_upload_to_tempfile(
        file,
        suffix=".7z",
        max_file_bytes=MAX_IMPORT_SIZE_BYTES,
    )

    try:
        # Parse conflict resolution
        resolution = None
        if conflict_resolution:
            try:
                resolution = ConflictResolution(conflict_resolution)
            except ValueError:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Invalid conflict_resolution: {conflict_resolution}. "
                    f"Valid values: rename, replace, skip",
                )

        # Import workspace
        result = export_service.import_workspace(
            archive_path=temp_path,
            conflict_resolution=resolution,
            new_name=new_name,
        )

        return result

    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        )
    finally:
        # Clean up temp file
        temp_path.unlink(missing_ok=True)


def _failed_import(filename: Optional[str], warning: str) -> ImportResponse:
    """Build the result entry for an archive that could not be imported."""
    return ImportResponse(
        workspace_id="",
        name=filename or "Unknown",
        scenario_count=0,
        status=ImportStatus.PARTIAL,
        warnings=[warning],
    )


@router.post("/bulk-import", response_model=BulkImportStatus)
async def start_bulk_import(
    files: List[UploadFile] = File(...),
    default_resolution: Optional[str] = Form("rename"),
    export_service: ExportService = Depends(get_export_service),
) -> BulkImportStatus:
    """
    Start a bulk import operation.

    Uploads multiple archives and imports them sequentially.
    Default conflict resolution is 'rename' (auto-generate unique names).
    """
    # Start bulk import operation
    status_obj = export_service.start_bulk_import(file_count=len(files))

    # Parse default resolution
    resolution = ConflictResolution.RENAME
    if default_resolution:
        try:
            resolution = ConflictResolution(default_resolution)
        except ValueError:
            pass

    total_upload_bytes = 0

    # Process each file
    for file in files:
        # Update current file in status
        status_obj.current_file = file.filename

        # Upload failures are recorded per file rather than aborting the
        # request: earlier archives are already imported, so raising here
        # would strand them with no report of what landed.
        temp_path: Optional[Path] = None
        try:
            temp_path, file_size = await stream_upload_to_tempfile(
                file,
                suffix=".7z",
                max_file_bytes=MAX_IMPORT_SIZE_BYTES,
                request_bytes_so_far=total_upload_bytes,
                max_request_bytes=MAX_BULK_IMPORT_SIZE_BYTES,
            )
            total_upload_bytes += file_size

            result = export_service.import_workspace(
                archive_path=temp_path,
                conflict_resolution=resolution,
            )
            status_obj.results.append(result)
        except HTTPException as exc:
            status_obj.results.append(_failed_import(file.filename, str(exc.detail)))
        except Exception:
            status_obj.results.append(
                _failed_import(
                    file.filename,
                    sanitize_job_error(
                        logger,
                        file.filename or "archive",
                        event="Bulk import failed",
                    ),
                )
            )
        finally:
            # Clean up temp file
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)

        status_obj.completed += 1

    # Update final status
    from ..models.export import BulkOperationStatus

    status_obj.current_file = None
    status_obj.status = BulkOperationStatus.COMPLETED
    export_service.complete_bulk_import(status_obj.operation_id)

    return status_obj


@router.get("/bulk-import/{operation_id}", response_model=BulkImportStatus)
def get_bulk_import_status(
    operation_id: str,
    export_service: ExportService = Depends(get_export_service),
) -> BulkImportStatus:
    """
    Get status of a bulk import operation.

    Returns progress information including imported workspaces. Expired
    terminal operations are treated as not found (404); active operations are
    never evicted by in-memory retention.
    """
    status_obj = export_service.get_bulk_import_status(operation_id)
    if status_obj is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Operation {operation_id} not found",
        )
    return status_obj
