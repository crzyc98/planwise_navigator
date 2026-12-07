"""#1398: calibration Apply writes hire pay only where the shared pay scale is on."""

from pathlib import Path
from typing import Any, Dict, Optional

import pytest
import yaml

from planalign_api.models.scenario import ScenarioCreate
from planalign_api.models.workspace import WorkspaceCreate
from planalign_api.routers import calibration as calibration_router
from planalign_api.routers.calibration import (
    HIRE_PAY_SKIPPED,
    CalibrationApplyRequest,
    CalibrationApplyResult,
    CalibrationContext,
    apply_calibration,
)
from planalign_api.storage.workspace_storage import WorkspaceStorage
from planalign_orchestrator.calibration_runner import CalibrationParameterSet
from planalign_orchestrator.config import SimulationConfig

pytestmark = pytest.mark.fast
ROOT = Path(__file__).resolve().parents[1]
RANGES = [
    {"level": 1, "min_compensation": 40000, "max_compensation": 60000},
    {"level": 2, "min_compensation": 60000, "max_compensation": 90000},
]
ON = {"shared_pay_scale": True, "job_level_compensation": RANGES}
OFF = {"shared_pay_scale": False}


def _validate(new_hire: Dict[str, Any]) -> None:
    raw = yaml.safe_load((ROOT / "config/simulation_config.yaml").read_text())
    raw["new_hire"] = new_hire
    SimulationConfig.model_validate(raw)


def _apply(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    base_new_hire: Optional[Dict[str, Any]],
    scenarios: Dict[str, Optional[Dict[str, Any]]],
) -> tuple[WorkspaceStorage, str, Dict[str, str], CalibrationApplyResult]:
    storage = WorkspaceStorage(tmp_path)
    workspace = storage.create_workspace(WorkspaceCreate(name="ws"), {})
    storage.update_workspace(workspace.id, base_config={"new_hire": base_new_hire})
    ids = {}
    for name, new_hire in scenarios.items():
        overrides = {} if new_hire is None else {"new_hire": new_hire}
        created = storage.create_scenario(
            workspace.id, ScenarioCreate(name=name, config_overrides=overrides)
        )
        assert created is not None
        ids[name] = created.id
    monkeypatch.setattr(calibration_router, "_verify_apply_context", lambda *a: {})
    request = CalibrationApplyRequest(
        context=CalibrationContext(
            workspace_id=workspace.id,
            source_scenario_id=ids["calibrated"],
            source_run_id="run",
            config_fingerprint="config",
            census_fingerprint="census",
            random_seed=42,
            start_year=2026,
            end_year=2030,
        ),
        best_params=CalibrationParameterSet(
            new_hire_salary_growth_rate=0.04, hire_pay_ratio=0.93
        ),
        target_comp_growth_pct=4.0,
    )
    return storage, workspace.id, ids, apply_calibration(request, storage)


def _effective(storage: WorkspaceStorage, workspace_id: str, scenario_id: str) -> Any:
    merged = storage.get_merged_config(workspace_id, scenario_id)
    assert merged is not None
    return merged["new_hire"]


def _notes(result: CalibrationApplyResult, ids: Dict[str, str]) -> Dict[str, Any]:
    by_id = {outcome.scenario_id: outcome.note for outcome in result.scenarios}
    return {name: by_id[scenario_id] for name, scenario_id in ids.items()}


def test_base_off_writes_ratio_only_to_the_calibrated_scenario(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage, workspace_id, ids, result = _apply(
        tmp_path, monkeypatch, OFF, {"calibrated": ON, "sibling": None}
    )
    base = storage.get_workspace(workspace_id)
    assert base is not None
    _validate(base.base_config["new_hire"])
    for scenario_id in ids.values():
        _validate(_effective(storage, workspace_id, scenario_id))
    assert (
        _effective(storage, workspace_id, ids["calibrated"])["hire_pay_ratio"] == 0.93
    )
    sibling = _effective(storage, workspace_id, ids["sibling"])
    assert sibling.get("hire_pay_ratio") is None
    assert sibling["salary_growth_rate"] == 0.04
    assert result.workspace_note == HIRE_PAY_SKIPPED
    assert _notes(result, ids) == {"calibrated": None, "sibling": HIRE_PAY_SKIPPED}


def test_sibling_that_turns_the_scale_off_masks_the_inherited_ratio(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage, workspace_id, ids, result = _apply(
        tmp_path, monkeypatch, ON, {"calibrated": None, "sibling": OFF}
    )
    sibling = _effective(storage, workspace_id, ids["sibling"])
    _validate(sibling)
    assert sibling["hire_pay_ratio"] is None
    assert result.workspace_note is None
    assert _notes(result, ids) == {"calibrated": None, "sibling": HIRE_PAY_SKIPPED}


def test_all_on_writes_the_ratio_everywhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage, workspace_id, ids, result = _apply(
        tmp_path, monkeypatch, ON, {"calibrated": None, "sibling": {}}
    )
    base = storage.get_workspace(workspace_id)
    assert base is not None
    assert base.base_config["new_hire"]["hire_pay_ratio"] == 0.93
    for scenario_id in ids.values():
        scenario = storage.get_scenario(workspace_id, scenario_id)
        assert scenario is not None
        assert scenario.config_overrides["new_hire"]["hire_pay_ratio"] == 0.93
        _validate(_effective(storage, workspace_id, scenario_id))
    assert result.workspace_note is None
    assert _notes(result, ids) == {"calibrated": None, "sibling": None}


def test_error_says_how_to_fix_it_in_studio() -> None:
    with pytest.raises(ValueError, match="Use these ranges for existing staff too"):
        _validate({"hire_pay_ratio": 0.95})


def test_an_empty_new_hire_section_is_applied_without_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage, workspace_id, ids, result = _apply(
        tmp_path, monkeypatch, None, {"calibrated": ON}
    )

    workspace = storage.get_workspace(workspace_id)
    assert workspace is not None
    assert workspace.base_config["new_hire"] == {"salary_growth_rate": 0.04}
    assert result.workspace_note == HIRE_PAY_SKIPPED
    assert result.total_failed == 0
