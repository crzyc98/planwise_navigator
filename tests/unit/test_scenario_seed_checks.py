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
from planalign_api.services.simulation.run_execution import (
    hazard_label_warnings,
    write_seeds,
)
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
    overrides = _overrides(("< 25", "25-34"))
    created = client.post(
        f"{base}/scenarios", json={"name": "New", "config_overrides": overrides}
    )
    assert created.status_code == 201, created.text
    updated = client.put(
        f"{base}/scenarios/{scenario_id}", json={"config_overrides": overrides}
    )
    assert updated.status_code == 200, updated.text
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


def _bands(*labels: str) -> list[dict[str, Any]]:
    """Consecutive ten-wide bands from 0, the last one open-ended."""
    return [
        {
            "band_id": i + 1,
            "band_label": label,
            "min_value": i * 10,
            "max_value": 999 if i == len(labels) - 1 else (i + 1) * 10,
            "display_order": i + 1,
        }
        for i, label in enumerate(labels)
    ]


def _overrides(age_labels: tuple[str, ...]) -> dict[str, Any]:
    return {
        "promotion_hazard": _hazard(),
        "age_bands": _bands(*age_labels),
        "tenure_bands": _bands("< 2"),
    }


def test_save_refuses_hazard_rows_left_on_old_band_labels(api: Any) -> None:
    """#1397: a renamed band has no multiplier row, so nobody in it is promoted."""
    client, _, base, scenario_id = api
    overrides = _overrides(("< 25", "Early career"))
    created = client.post(
        f"{base}/scenarios", json={"name": "New", "config_overrides": overrides}
    )
    updated = client.put(
        f"{base}/scenarios/{scenario_id}", json={"config_overrides": overrides}
    )
    for response in (created, updated):
        assert response.status_code == 422, response.text
        assert [e["message"] for e in response.json()["detail"]["errors"]] == [
            "age band 'Early career' has no promotion multiplier, "
            "so nobody in it is promoted",
            "promotion multiplier '25-34' matches no age band",
        ]


def test_save_accepts_hazard_rows_that_match_the_bands(api: Any) -> None:
    client, _, base, scenario_id = api
    response = client.put(
        f"{base}/scenarios/{scenario_id}",
        json={"config_overrides": _overrides(("< 25", "25-34"))},
    )
    assert response.status_code == 200, response.text


def test_save_compares_overridden_bands_with_inherited_hazard_rows(api: Any) -> None:
    """Bands saved alone are checked against the rows the scenario inherits."""
    client, _, base, scenario_id = api
    ok = client.put(
        f"{base}/scenarios/{scenario_id}",
        json={"config_overrides": _overrides(("< 25", "25-34"))},
    )
    assert ok.status_code == 200, ok.text
    renamed = {"age_bands": _bands("< 25", "Early career")}
    response = client.put(
        f"{base}/scenarios/{scenario_id}", json={"config_overrides": renamed}
    )
    assert response.status_code == 422, response.text


def test_a_scenario_stored_with_mismatched_labels_can_be_saved_again(api: Any) -> None:
    """Calibration and similar flows re-save a whole config; they must not be blocked."""
    client, storage, base, scenario_id = api
    workspace_id = base.rsplit("/", 1)[-1]
    stale = _overrides(("< 25", "Early career"))
    storage.update_scenario(workspace_id, scenario_id, config_overrides=stale)
    again = {**stale, "simulation": {"random_seed": 7}}
    response = client.put(
        f"{base}/scenarios/{scenario_id}", json={"config_overrides": again}
    )
    assert response.status_code == 200, response.text
    worse = {**again, "tenure_bands": _bands("New label")}
    response = client.put(
        f"{base}/scenarios/{scenario_id}", json={"config_overrides": worse}
    )
    assert response.status_code == 422, response.text
    assert [e["field"] for e in response.json()["detail"]["errors"]] == [
        "tenure_multipliers",
        "tenure_multipliers",
    ]


def test_mismatched_labels_do_not_block_a_run(tmp_path: Path) -> None:
    """A workspace saved before the check still runs; the run warns instead."""
    _check_run_config(_overrides(("< 25", "Early career")), tmp_path)


def test_run_seeds_warn_about_labels_that_do_not_pair_up(tmp_path: Path) -> None:
    warnings: list[str] = []
    write_seeds(_overrides(("< 25", "Early career")), tmp_path, warn=warnings.append)
    assert warnings == [
        "Age band 'Early career' has no promotion multiplier, "
        "so nobody in it is promoted.",
        "Promotion multiplier '25-34' matches no age band.",
    ]


def test_run_seeds_do_not_warn_when_labels_pair_up(tmp_path: Path) -> None:
    warnings: list[str] = []
    write_seeds(_overrides(("< 25", "25-34")), tmp_path, warn=warnings.append)
    assert warnings == []


def test_label_warnings_skip_a_seed_file_they_cannot_read(tmp_path: Path) -> None:
    (tmp_path / "config_age_bands.csv").write_text("band_label\nA\n")
    (tmp_path / "config_promotion_hazard_age_multipliers.csv").write_text(
        "Age_Band,multiplier\nB,1\n"
    )
    assert hazard_label_warnings(tmp_path) == []


def test_workspace_save_compares_bands_with_the_rows_it_falls_back_to(
    tmp_path: Path,
) -> None:
    """Bands saved without hazard rows are checked against the default rows."""
    from planalign_api.routers import workspaces as workspaces_router

    storage = WorkspaceStorage(tmp_path)
    workspace = storage.create_workspace(WorkspaceCreate(name="Base"), {})
    app = FastAPI()
    app.include_router(workspaces_router.router, prefix="/api/workspaces")
    app.dependency_overrides[workspaces_router.get_storage] = lambda: storage
    client = TestClient(app)
    renamed = {"age_bands": _bands("< 25", "Early career")}
    response = client.put(
        f"/api/workspaces/{workspace.id}", json={"base_config": renamed}
    )
    assert response.status_code == 422, response.text
    matched = {**_overrides(("< 25", "25-34")), "tenure_bands": _bands("< 2")}
    response = client.put(
        f"/api/workspaces/{workspace.id}", json={"base_config": matched}
    )
    assert response.status_code == 200, response.text
