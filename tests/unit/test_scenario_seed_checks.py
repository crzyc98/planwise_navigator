"""Scenario create, update and preview check seed sections; runs check them again."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from planalign_api.models.workspace import WorkspaceCreate
from planalign_api.routers import scenarios as scenarios_router
from planalign_api.routers.simulations import _check_run_config
from planalign_api.services.simulation.run_execution import write_seeds
from planalign_api.storage.workspace_storage import WorkspaceStorage
from planalign_orchestrator.exceptions import ConfigurationError

pytestmark = pytest.mark.fast


def _hazard() -> dict[str, Any]:
    return {
        "base_rate": 0.1,
        "level_dampener_factor": 0.15,
        "age_multipliers": [
            {"age_band": "< 25", "multiplier": 1.6},
            {"age_band": "25-34", "multiplier": 1},
        ],
        "tenure_multipliers": [{"tenure_band": "< 2", "multiplier": 0.5}],
    }


@pytest.fixture
def api(tmp_path: Path) -> tuple[TestClient, WorkspaceStorage, str, str]:
    storage = WorkspaceStorage(tmp_path)
    workspace = storage.create_workspace(WorkspaceCreate(name="Seeds"), {})
    app = FastAPI()
    app.include_router(scenarios_router.router, prefix="/api/workspaces")
    app.dependency_overrides[scenarios_router.get_storage] = lambda: storage
    client = TestClient(app)
    base = f"/api/workspaces/{workspace.id}"
    created = client.post(f"{base}/scenarios", json={"name": "Existing"})
    assert created.status_code == 201
    return client, storage, base, created.json()["id"]


def _create(client: TestClient, base: str, hazard: Any) -> Any:
    return client.post(
        f"{base}/scenarios",
        json={"name": "New", "config_overrides": {"promotion_hazard": hazard}},
    )


def _update(client: TestClient, base: str, scenario_id: str, hazard: Any) -> Any:
    return client.put(
        f"{base}/scenarios/{scenario_id}",
        json={"config_overrides": {"promotion_hazard": hazard}},
    )


def _bad_hazards() -> list[dict[str, Any]]:
    duplicate = _hazard()
    duplicate["age_multipliers"][1]["age_band"] = "< 25"
    quoted = _hazard()
    quoted["age_multipliers"][0]["age_band"] = "a'b"
    many = _hazard()
    many["tenure_multipliers"] = [
        {"tenure_band": f"b{i}", "multiplier": 1.0} for i in range(55)
    ]
    huge = _hazard()
    huge["age_multipliers"][0]["multiplier"] = 10**400
    return [duplicate, quoted, many, huge]


@pytest.mark.parametrize("hazard", _bad_hazards())
def test_create_and_update_refuse_invalid_rows(api: Any, hazard: Any) -> None:
    client, storage, base, scenario_id = api
    before = len(storage.list_scenarios(base.rsplit("/", 1)[-1]))
    for response in (
        _create(client, base, hazard),
        _update(client, base, scenario_id, hazard),
    ):
        assert response.status_code == 422, response.text
    assert len(storage.list_scenarios(base.rsplit("/", 1)[-1])) == before


@pytest.mark.parametrize(
    ("field", "value"),
    [("base_rate", True), ("base_rate", "0.15"), ("level_dampener_factor", False)],
)
def test_create_and_update_refuse_converted_rates(
    api: Any, field: str, value: Any
) -> None:
    client, _, base, scenario_id = api
    hazard = {**_hazard(), field: value}
    assert _create(client, base, hazard).status_code == 422
    assert _update(client, base, scenario_id, hazard).status_code == 422


@pytest.mark.parametrize("value", [True, "1.5"])
def test_create_and_update_refuse_converted_multipliers(api: Any, value: Any) -> None:
    client, _, base, scenario_id = api
    hazard = _hazard()
    hazard["age_multipliers"][0]["multiplier"] = value
    assert _create(client, base, hazard).status_code == 422
    assert _update(client, base, scenario_id, hazard).status_code == 422


def test_create_and_update_store_normal_values(api: Any) -> None:
    client, storage, base, scenario_id = api
    workspace_id = base.rsplit("/", 1)[-1]
    expected = copy.deepcopy(_hazard())
    expected["age_multipliers"][1]["multiplier"] = 1.0
    created = _create(client, base, _hazard())
    assert created.status_code == 201
    assert _update(client, base, scenario_id, _hazard()).status_code == 200
    for sid in (created.json()["id"], scenario_id):
        stored = storage.get_scenario(workspace_id, sid)
        assert stored is not None
        assert stored.config_overrides["promotion_hazard"] == expected


def test_preview_answers_422_with_named_fields(api: Any) -> None:
    client, _, base, _ = api
    hazard = _bad_hazards()[0]
    response = client.post(
        f"{base}/config-preview",
        json={"config": {"promotion_hazard": hazard}, "target": "scenario"},
    )
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["message"] == "Validation failed"
    assert [e["field"] for e in detail["errors"]] == ["age_multipliers[1].age_band"]


def test_run_seeds_refuse_stored_invalid_rows(tmp_path: Path) -> None:
    """A config saved before the current checks fails the run with the field named."""
    config = {"promotion_hazard": _bad_hazards()[0]}
    with pytest.raises(ConfigurationError, match=r"age_multipliers\[1\]\.age_band"):
        write_seeds(config, tmp_path)
    assert not (tmp_path / "seeds").exists()


def test_run_seeds_write_valid_rows(tmp_path: Path) -> None:
    write_seeds({"promotion_hazard": _hazard()}, tmp_path)
    written = tmp_path / "seeds" / "config_promotion_hazard_age_multipliers.csv"
    assert written.read_text().splitlines() == [
        "age_band,multiplier",
        "< 25,1.6",
        "25-34,1",
    ]


def test_run_start_answers_422_naming_the_band_field(tmp_path: Path) -> None:
    band = {"band_id": 1, "band_label": "18+", "min_value": 18, "max_value": 999}
    config = {"age_bands": [{**band, "display_order": 1}]}
    with pytest.raises(HTTPException) as raised:
        _check_run_config(config, tmp_path)
    assert raised.value.status_code == 422
    assert "age_bands.band[0].min_value" in str(raised.value.detail)
