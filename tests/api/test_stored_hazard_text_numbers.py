"""Promotion hazard numbers that a workspace or scenario stored as text."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml

from planalign_api.models.scenario import ScenarioCreate
from planalign_api.models.workspace import WorkspaceCreate
from planalign_api.routers import promotion_hazard as hazard_router
from planalign_api.services.imported_workspace import prepare_imported_workspace
from planalign_api.services.seed_config_validator import (
    read_stored_hazard_numbers,
    validate_seed_configs,
)
from planalign_api.storage.workspace_storage import WorkspaceStorage

pytestmark = [pytest.mark.fast]


def _hazard(base_rate: object, multiplier: object) -> dict[str, Any]:
    return {
        "base_rate": base_rate,
        "level_dampener_factor": "0.9",
        "age_multipliers": [{"age_band": "25-34", "multiplier": multiplier}],
        "tenure_multipliers": [{"tenure_band": "0-1", "multiplier": 1}],
    }


def _workspace_with_text_hazards(tmp_path: Path) -> tuple[WorkspaceStorage, str]:
    storage = WorkspaceStorage(tmp_path)
    workspace = storage.create_workspace(WorkspaceCreate(name="W"), {})
    path = tmp_path / workspace.id / "base_config.yaml"
    config = yaml.safe_load(path.read_text()) or {}
    config["promotion_hazard"] = _hazard("0.02", "1.4")
    path.write_text(yaml.safe_dump(config))
    return storage, workspace.id


def test_a_workspace_reads_text_numbers_as_numbers(tmp_path: Path) -> None:
    storage, workspace_id = _workspace_with_text_hazards(tmp_path)

    hazard = storage.get_workspace(workspace_id).base_config["promotion_hazard"]

    assert hazard["base_rate"] == 0.02
    assert hazard["level_dampener_factor"] == 0.9
    assert hazard["age_multipliers"][0]["multiplier"] == 1.4
    assert not isinstance(hazard["base_rate"], str)


def test_the_settings_page_shows_the_workspace_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage, workspace_id = _workspace_with_text_hazards(tmp_path)

    def no_defaults() -> None:
        raise AssertionError("the built-in defaults must not be shown")

    monkeypatch.setattr(hazard_router, "get_promotion_hazard_service", no_defaults)
    shown = hazard_router.get_promotion_hazard_config(workspace_id, storage=storage)

    assert shown.base.base_rate == 0.02
    assert shown.age_multipliers[0].multiplier == 1.4


def test_saving_what_was_loaded_passes_the_checks_and_stores_numbers(
    tmp_path: Path,
) -> None:
    storage, workspace_id = _workspace_with_text_hazards(tmp_path)
    loaded = storage.get_workspace(workspace_id).base_config

    # What Studio sends back when the user changes some other setting.
    edited = {**loaded, "simulation": {**loaded.get("simulation", {}), "seed": 7}}
    assert validate_seed_configs(edited) == []
    storage.update_workspace(workspace_id, base_config=edited)

    on_disk = yaml.safe_load((tmp_path / workspace_id / "base_config.yaml").read_text())
    assert on_disk["promotion_hazard"]["base_rate"] == 0.02
    assert on_disk["promotion_hazard"]["age_multipliers"][0]["multiplier"] == 1.4


def test_a_scenario_reads_text_numbers_as_numbers(tmp_path: Path) -> None:
    storage = WorkspaceStorage(tmp_path)
    workspace = storage.create_workspace(WorkspaceCreate(name="W"), {})
    scenario = storage.create_scenario(workspace.id, ScenarioCreate(name="S"))
    record = tmp_path / workspace.id / "scenarios" / scenario.id / "scenario.json"
    data = json.loads(record.read_text())
    data["config_overrides"] = {"promotion_hazard": _hazard("0.03", "2")}
    record.write_text(json.dumps(data))

    hazard = storage.get_scenario(workspace.id, scenario.id).config_overrides[
        "promotion_hazard"
    ]

    assert hazard["base_rate"] == 0.03
    assert hazard["age_multipliers"][0]["multiplier"] == 2.0


@pytest.mark.parametrize(
    "bad", ["lots", "", "nan", "inf", "1e999", "1_5", "\uff11\uff15", True, None]
)
def test_values_that_are_not_finite_numbers_are_left_for_the_checks(
    bad: object,
) -> None:
    config = {"promotion_hazard": _hazard(bad, bad)}

    read = read_stored_hazard_numbers(config)["promotion_hazard"]

    assert read["base_rate"] is bad or read["base_rate"] == bad
    assert type(read["base_rate"]) is type(bad)
    assert validate_seed_configs({"promotion_hazard": read}) != []


def test_reading_does_not_change_the_stored_object() -> None:
    config = {"promotion_hazard": _hazard("0.02", "1.4"), "other": {"a": "1"}}

    read = read_stored_hazard_numbers(config)

    assert config["promotion_hazard"]["base_rate"] == "0.02"
    assert read["other"] == {"a": "1"}
    assert read_stored_hazard_numbers({"other": 1}) == {"other": 1}


def test_an_exported_workspace_with_text_numbers_can_be_imported(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    storage, workspace_id = _workspace_with_text_hazards(source)
    scenario = storage.create_scenario(workspace_id, ScenarioCreate(name="S"))
    record = source / workspace_id / "scenarios" / scenario.id / "scenario.json"
    data = json.loads(record.read_text())
    data["config_overrides"] = {"promotion_hazard": _hazard("0.03", "2")}
    record.write_text(json.dumps(data))
    extracted = tmp_path / "dest" / "ws-new"
    shutil.copytree(source / workspace_id, extracted)
    warnings: list[str] = []

    prepare_imported_workspace(extracted, tmp_path / "dest", "ws-new", "W", warnings)

    assert not [warning for warning in warnings if "Reset" in warning]
    imported = WorkspaceStorage(tmp_path / "dest")
    base = imported.get_workspace("ws-new").base_config["promotion_hazard"]
    overrides = imported.get_scenario("ws-new", scenario.id).config_overrides
    assert base["base_rate"] == 0.02
    assert overrides["promotion_hazard"]["base_rate"] == 0.03
