"""Promotion hazard rows are checked before they are saved or written to seeds."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from planalign_api.routers import workspaces as workspaces_router
from planalign_api.services import promotion_hazard_service
from planalign_api.services.seed_config_validator import (
    MAX_BAND_LABEL_LENGTH,
    MAX_MULTIPLIER_ROWS,
    validate_promotion_hazard,
)
from planalign_api.storage.workspace_storage import WorkspaceStorage

pytestmark = pytest.mark.fast


def _hazard() -> dict[str, Any]:
    return {
        "base_rate": 0.1,
        "level_dampener_factor": 0.15,
        "age_multipliers": [
            {"age_band": "< 25", "multiplier": 1.6},
            {"age_band": "25-34", "multiplier": 1.4},
        ],
        "tenure_multipliers": [
            {"tenure_band": "< 2", "multiplier": 0.5},
            {"tenure_band": "2-4", "multiplier": 1.5},
        ],
    }


def _fields(config: dict[str, Any]) -> list[str]:
    return [error.field for error in validate_promotion_hazard(config)]


def test_valid_rows_pass() -> None:
    assert _fields(_hazard()) == []


@pytest.mark.parametrize(
    "label",
    ["a'b", "bad\nlabel", "bad\x00label", "x" * (MAX_BAND_LABEL_LENGTH + 1), 7, None],
)
def test_band_label_follows_band_label_rules(label: object) -> None:
    config = _hazard()
    config["age_multipliers"][0]["age_band"] = label
    assert _fields(config) == ["age_multipliers[0].age_band"]


def test_band_label_listed_twice_is_rejected() -> None:
    config = _hazard()
    config["tenure_multipliers"][1]["tenure_band"] = "< 2"
    errors = validate_promotion_hazard(config)
    assert [e.field for e in errors] == ["tenure_multipliers[1].tenure_band"]
    assert "listed twice" in errors[0].message


def test_row_count_is_bounded() -> None:
    config = _hazard()
    config["age_multipliers"] = [
        {"age_band": f"band {idx}", "multiplier": 1.0}
        for idx in range(MAX_MULTIPLIER_ROWS + 1)
    ]
    assert _fields(config) == ["age_multipliers"]


@pytest.mark.parametrize("value", [True, math.nan, math.inf, "1.0"])
def test_multiplier_must_be_a_finite_number(value: object) -> None:
    config = _hazard()
    config["age_multipliers"][1]["multiplier"] = value
    assert _fields(config) == ["age_multipliers[1].multiplier"]


@pytest.mark.parametrize("value", [True, math.nan, -math.inf])
def test_base_rate_must_be_a_finite_number(value: object) -> None:
    config = _hazard()
    config["base_rate"] = value
    assert _fields(config) == ["base_rate"]


def test_service_has_no_writer_for_shared_seeds() -> None:
    """Saved settings go to workspace or scenario config, never dbt/seeds."""
    service = promotion_hazard_service.PromotionHazardService
    assert not hasattr(service, "save_all")


def test_workspace_save_rejects_duplicate_band_with_422(tmp_path: Path) -> None:
    storage = WorkspaceStorage(tmp_path)
    app = FastAPI()
    app.include_router(workspaces_router.router, prefix="/api/workspaces")
    app.dependency_overrides[workspaces_router.get_storage] = lambda: storage
    app.dependency_overrides[workspaces_router.get_default_config] = lambda: {}
    hazard = _hazard()
    hazard["age_multipliers"][1]["age_band"] = "< 25"

    resp = TestClient(app).post(
        "/api/workspaces",
        json={"name": "Hazard WS", "base_config": {"promotion_hazard": hazard}},
    )

    assert resp.status_code == 422
    errors = resp.json()["detail"]["errors"]
    assert [e["field"] for e in errors] == ["age_multipliers[1].age_band"]


def test_numbers_beyond_the_float_range_are_rejected() -> None:
    config = _hazard()
    config["base_rate"] = 10**400
    config["age_multipliers"][0]["multiplier"] = -(10**400)
    assert _fields(config) == ["base_rate", "age_multipliers[0].multiplier"]
