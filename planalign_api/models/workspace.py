"""Workspace models."""

from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional

from pydantic import Field, field_validator
from .base import APIModel
from .studio_config import validate_studio_config

WorkspaceLifecycle = Literal["active", "archived"]

# Checked by the workspaces router's seed validator, whose 422 names each field.
_SEED_SECTIONS = frozenset({"promotion_hazard", "age_bands", "tenure_bands"})


def _validate_base_config_value(value: Dict[str, Any]) -> None:
    """Full Studio model check for a saved base config, seed sections aside."""
    validate_studio_config(
        {key: item for key, item in value.items() if key not in _SEED_SECTIONS}
    )


class WorkspaceCreate(APIModel):
    """Request model for creating a workspace."""

    name: str = Field(..., min_length=1, max_length=100, description="Workspace name")
    description: Optional[str] = Field(
        None, max_length=500, description="Workspace description"
    )
    base_config: Optional[Dict[str, Any]] = Field(
        None, description="Base configuration (uses defaults if not provided)"
    )

    @field_validator("base_config")
    @classmethod
    def _validate_base_config(
        cls, value: Optional[Dict[str, Any]]
    ) -> Optional[Dict[str, Any]]:
        if value is not None:
            _validate_base_config_value(value)
        return value


class WorkspaceUpdate(APIModel):
    """Request model for updating a workspace."""

    name: Optional[str] = Field(None, min_length=1, max_length=100)
    description: Optional[str] = Field(None, max_length=500)
    base_config: Optional[Dict[str, Any]] = None
    lifecycle: Optional[WorkspaceLifecycle] = None

    @field_validator("base_config")
    @classmethod
    def _validate_base_config(
        cls, value: Optional[Dict[str, Any]]
    ) -> Optional[Dict[str, Any]]:
        if value is not None:
            _validate_base_config_value(value)
        return value


class Workspace(APIModel):
    """Full workspace model.

    Internal domain representation used by ``WorkspaceStorage`` and services
    that need the on-disk location (e.g. export). ``storage_path`` is an
    absolute server filesystem path and MUST NOT be serialized in API
    responses — routes use :class:`WorkspaceResponse` instead.
    """

    id: str = Field(..., description="Unique workspace ID (UUID)")
    name: str = Field(..., description="Workspace name")
    description: Optional[str] = Field(None, description="Workspace description")
    lifecycle: WorkspaceLifecycle = Field(
        default="active", description="Workspace lifecycle state"
    )
    created_at: datetime = Field(..., description="Creation timestamp")
    updated_at: datetime = Field(..., description="Last update timestamp")
    base_config: Dict[str, Any] = Field(
        ..., description="Base simulation configuration"
    )
    storage_path: str = Field(..., description="Absolute path to workspace directory")

    class Config:
        json_encoders = {
            datetime: lambda v: v.isoformat(),
            Path: str,
        }


class WorkspaceResponse(APIModel):
    """Public workspace representation returned by the API.

    Same shape as :class:`Workspace` minus ``storage_path``: the absolute
    server filesystem path is internal deployment detail the Studio UI does
    not need (issue #532).
    """

    id: str = Field(..., description="Unique workspace ID (UUID)")
    name: str = Field(..., description="Workspace name")
    description: Optional[str] = Field(None, description="Workspace description")
    lifecycle: WorkspaceLifecycle = Field(
        default="active", description="Workspace lifecycle state"
    )
    created_at: datetime = Field(..., description="Creation timestamp")
    updated_at: datetime = Field(..., description="Last update timestamp")
    base_config: Dict[str, Any] = Field(
        ..., description="Base simulation configuration"
    )

    class Config:
        json_encoders = {
            datetime: lambda v: v.isoformat(),
        }


class WorkspaceSummary(APIModel):
    """Lightweight workspace model for list views."""

    id: str = Field(..., description="Unique workspace ID")
    name: str = Field(..., description="Workspace name")
    description: Optional[str] = Field(None, description="Workspace description")
    lifecycle: WorkspaceLifecycle = Field(
        default="active", description="Workspace lifecycle state"
    )
    created_at: datetime = Field(..., description="Creation timestamp")
    updated_at: datetime = Field(..., description="Last workspace update timestamp")
    scenario_count: int = Field(default=0, description="Number of scenarios")
    last_run_at: Optional[datetime] = Field(
        None, description="Last simulation run timestamp"
    )
    storage_used_mb: Optional[float] = Field(
        None,
        description=(
            "Storage used in MB, or null when not currently cached. Listing "
            "workspaces never walks the filesystem; call /api/system/status "
            "for authoritative storage figures."
        ),
    )

    class Config:
        json_encoders = {
            datetime: lambda v: v.isoformat(),
        }


class WorkspacePage(APIModel):
    """Paginated workspace navigation result."""

    items: List[WorkspaceSummary]
    total: int = Field(..., ge=0)
    limit: int = Field(..., ge=1)
    offset: int = Field(..., ge=0)
