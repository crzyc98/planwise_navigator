"""Promotion hazard configuration management router.

API endpoints for viewing promotion hazard parameters
(base rate, level dampener, age/tenure multipliers) in PlanAlign Studio.

Note: PUT endpoint removed in 039-per-scenario-seed-config.
Promotion hazard saves now go through the unified scenario/workspace update endpoints.
"""

import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status

from ..config import APISettings, get_settings
from ..errors import sanitize_error
from ..models.promotion_hazard import (
    PromotionHazardConfig,
)
from ..services.promotion_hazard_service import PromotionHazardService
from ..storage.workspace_storage import WorkspaceStorage

logger = logging.getLogger(__name__)

router = APIRouter()


def get_promotion_hazard_service() -> PromotionHazardService:
    """Get promotion hazard service instance."""
    return PromotionHazardService()


def get_storage(settings: APISettings = Depends(get_settings)) -> WorkspaceStorage:
    """Dependency to get workspace storage."""
    return WorkspaceStorage(settings.workspaces_root)


def _stored_number(value: object) -> object:
    """A stored number, read as a number when it was saved as text.

    Workspaces saved by older versions, or edited by hand with quoted YAML
    values, can hold ``"0.02"``. Reading it keeps the workspace's own values
    on screen; anything else is left for the models to accept or refuse.
    """
    return float(value) if isinstance(value, str) else value


def _stored_hazards(ph: dict[str, Any]) -> PromotionHazardConfig:
    """The workspace's stored promotion hazards as the API model."""
    return PromotionHazardConfig.model_validate(
        {
            "base": {
                "base_rate": _stored_number(ph["base_rate"]),
                "level_dampener_factor": _stored_number(ph["level_dampener_factor"]),
            },
            "age_multipliers": [
                {**m, "multiplier": _stored_number(m["multiplier"])}
                for m in ph["age_multipliers"]
            ],
            "tenure_multipliers": [
                {**m, "multiplier": _stored_number(m["multiplier"])}
                for m in ph["tenure_multipliers"]
            ],
        }
    )


@router.get(
    "/{workspace_id}/config/promotion-hazards",
    response_model=PromotionHazardConfig,
    summary="Get promotion hazard configuration",
    description="Retrieve current promotion hazard parameters from dbt seed files",
)
def get_promotion_hazard_config(
    workspace_id: str,
    storage: WorkspaceStorage = Depends(get_storage),
) -> PromotionHazardConfig:
    """
    Get current promotion hazard configuration.

    Follows the fallback chain: workspace base_config > global CSV defaults.
    """
    # Try workspace base_config first
    workspace = storage.get_workspace(workspace_id)

    if workspace is not None and workspace.base_config:
        ph = workspace.base_config.get("promotion_hazard")
        if ph is not None:
            try:
                config = _stored_hazards(ph)
                logger.info(
                    f"Loaded promotion hazard config from workspace "
                    f"'{workspace_id}' base_config"
                )
                return config
            except Exception as e:
                logger.warning(
                    f"Failed to parse promotion hazard from workspace base_config, "
                    f"falling back to global CSV: {e}"
                )

    # Fall back to global CSV
    service = get_promotion_hazard_service()
    logger.info("Loaded promotion hazard config from global CSV (fallback)")

    try:
        return service.read_all()
    except FileNotFoundError as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=sanitize_error(
                logger,
                "Promotion hazard configuration file not found",
                event="Promotion hazard config file not found",
            ),
        ) from e
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=sanitize_error(
                logger,
                "Invalid promotion hazard configuration",
                event="Invalid promotion hazard config data",
            ),
        ) from e
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=sanitize_error(
                logger, "Failed to read promotion hazard configuration"
            ),
        ) from e
