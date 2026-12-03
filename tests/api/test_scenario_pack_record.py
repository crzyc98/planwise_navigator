"""Pack seeds reach a run only for a recorded, unmodified pack apply (#1352)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from planalign_api.services.simulation.run_execution import (
    applied_pack,
    scenario_pack_seeds,
    stamp_pack_provenance,
    write_seeds,
)
from tests.fixtures.scenario_pack import record_applied_pack, write_scenario_pack

pytestmark = pytest.mark.fast

SEED = "config_termination_hazard_base.csv"
PACK_TEXT = (
    "base_rate_for_new_hire,level_discount_factor,min_level_discount_multiplier\n"
    "0.31,0.1,0.4\n"
)


def _run_seed(scenario: Path, run: Path) -> str:
    write_seeds({}, run, scenario_pack_seeds(scenario))
    return (run / "seeds" / SEED).read_text(encoding="utf-8")


def test_a_recorded_pack_is_used_and_stamped(tmp_path: Path) -> None:
    scenario = tmp_path / "scenario"
    seeds = write_scenario_pack(scenario, {SEED: PACK_TEXT})
    config: dict[str, Any] = {}

    stamp_pack_provenance(config, scenario)

    assert scenario_pack_seeds(scenario) == seeds
    assert _run_seed(scenario, tmp_path / "run") == PACK_TEXT
    assert config["param_pack"]["pack_id"] == "test-pack"


def test_a_pack_folder_without_a_record_is_ignored(tmp_path: Path) -> None:
    scenario = tmp_path / "scenario"
    write_scenario_pack(scenario, {SEED: PACK_TEXT}, recorded=False)
    config: dict[str, Any] = {}

    stamp_pack_provenance(config, scenario)

    assert applied_pack(scenario) is None
    assert _run_seed(scenario, tmp_path / "run") != PACK_TEXT
    assert "param_pack" not in config


def test_a_record_for_another_pack_is_ignored(tmp_path: Path) -> None:
    scenario = tmp_path / "scenario"
    write_scenario_pack(scenario, {SEED: PACK_TEXT})
    record_applied_pack(scenario, "another-fingerprint")

    assert applied_pack(scenario) is None
    assert scenario_pack_seeds(scenario) is None


def test_seeds_changed_after_the_apply_are_ignored(tmp_path: Path) -> None:
    scenario = tmp_path / "scenario"
    seeds = write_scenario_pack(scenario, {SEED: PACK_TEXT})
    (seeds / SEED).write_text(PACK_TEXT.replace("0.31", "0.99"), encoding="utf-8")

    assert applied_pack(scenario) is None
    assert "0.99" not in _run_seed(scenario, tmp_path / "run")


def test_seeds_added_after_the_apply_are_ignored(tmp_path: Path) -> None:
    scenario = tmp_path / "scenario"
    seeds = write_scenario_pack(scenario, {SEED: PACK_TEXT})
    (seeds / "config_age_bands.csv").write_text("band_id\n1\n", encoding="utf-8")

    assert scenario_pack_seeds(scenario) is None


def test_a_scenario_without_a_pack_has_no_seeds(tmp_path: Path) -> None:
    scenario = tmp_path / "scenario"
    scenario.mkdir()
    record_applied_pack(scenario, "fingerprint")

    assert applied_pack(scenario) is None
    assert scenario_pack_seeds(scenario) is None
