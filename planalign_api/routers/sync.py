"""Sync API endpoints for workspace cloud synchronization (E083)."""

import logging
from typing import List

from fastapi import APIRouter, HTTPException

from ..errors import sanitize_error
from ..models.sync import (
    SyncConfig,
    SyncStatus,
    SyncLogEntry,
    SyncPushResult,
    SyncPullResult,
    SyncInitRequest,
    WorkspaceSyncInfo,
)
from ..services.sync_service import (
    SyncService,
    SyncError,
    SyncAuthError,
    SyncConflictError,
    SyncValidationError,
    GIT_AVAILABLE,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/sync", tags=["sync"])


def get_sync_service() -> SyncService:
    """Get sync service instance."""
    if not GIT_AVAILABLE:
        raise HTTPException(
            status_code=503,
            detail="GitPython is required for sync functionality. Install with: pip install GitPython",
        )
    return SyncService()


@router.get("/status", response_model=SyncStatus)
def get_sync_status():
    """Get current sync status.

    Returns information about:
    - Whether sync is initialized
    - Configured remote and branch
    - Number of local changes
    - Ahead/behind remote status
    """
    try:
        service = get_sync_service()
        return service.get_status()
    except SyncValidationError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=sanitize_error(logger, "Failed to retrieve sync status"),
        ) from e


@router.get("/config", response_model=SyncConfig)
def get_sync_config():
    """Get sync configuration."""
    try:
        service = get_sync_service()
        return service.get_sync_config()
    except SyncValidationError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=sanitize_error(logger, "Failed to retrieve sync configuration"),
        ) from e


@router.post("/init", response_model=SyncStatus)
def init_sync(request: SyncInitRequest):
    """Initialize sync with a Git remote.

    Sets up Git-based synchronization for all workspaces.
    Creates necessary .gitignore and configuration files.
    """
    try:
        service = get_sync_service()
        return service.init(
            remote_url=request.remote_url,
            branch=request.branch,
            auto_sync=request.auto_sync,
        )
    except SyncAuthError as e:
        raise HTTPException(status_code=401, detail=str(e))
    except SyncValidationError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except SyncError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=sanitize_error(logger, "Failed to initialize sync"),
        ) from e


@router.post("/push", response_model=SyncPushResult)
def push_changes(message: str = None):  # type: ignore[assignment]
    """Push local changes to remote.

    Stages all workspace metadata files and pushes to the configured remote.
    Large files (databases, exports) are automatically excluded.
    """
    try:
        service = get_sync_service()

        if not service.is_initialized():
            raise HTTPException(
                status_code=400,
                detail="Sync not initialized. Call POST /api/sync/init first.",
            )

        return service.push(message=message)
    except SyncAuthError as e:
        raise HTTPException(status_code=401, detail=str(e))
    except SyncError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=sanitize_error(logger, "Failed to push changes"),
        ) from e


@router.post("/pull", response_model=SyncPullResult)
def pull_changes():
    """Pull remote changes to local workspaces.

    Fetches and merges changes from the remote repository.
    Conflicts are handled according to the configured strategy.
    """
    try:
        service = get_sync_service()

        if not service.is_initialized():
            raise HTTPException(
                status_code=400,
                detail="Sync not initialized. Call POST /api/sync/init first.",
            )

        return service.pull()
    except SyncAuthError as e:
        raise HTTPException(status_code=401, detail=str(e))
    except SyncConflictError as e:
        raise HTTPException(
            status_code=409,
            detail={
                "message": str(e),
                "conflicts": e.conflicting_files,
            },
        )
    except SyncError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=sanitize_error(logger, "Failed to pull changes"),
        ) from e


@router.get("/log", response_model=List[SyncLogEntry])
def get_sync_log(limit: int = 20):
    """Get sync operation history.

    Returns recent push, pull, and other sync operations.
    """
    try:
        service = get_sync_service()
        return service.get_sync_log(limit=limit)
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=sanitize_error(logger, "Failed to read sync log"),
        ) from e


@router.get("/workspaces", response_model=List[WorkspaceSyncInfo])
def get_workspace_sync_info():
    """Get sync information for all workspaces.

    Returns status of each workspace including whether
    it has local changes pending sync.
    """
    try:
        service = get_sync_service()
        return service.get_workspace_sync_info()
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=sanitize_error(logger, "Failed to retrieve workspace sync info"),
        ) from e


@router.post("/disconnect")
def disconnect_sync():
    """Disconnect sync from remote.

    Removes Git remote configuration but preserves local files.
    """
    try:
        service = get_sync_service()

        if not service.is_initialized():
            return {"success": True, "message": "Sync was not initialized"}

        success = service.disconnect()
        if success:
            return {
                "success": True,
                "message": "Sync disconnected. Local files preserved.",
            }
        else:
            raise HTTPException(
                status_code=500,
                detail=sanitize_error(logger, "Failed to disconnect sync"),
            )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=sanitize_error(logger, "Failed to disconnect sync"),
        ) from e
