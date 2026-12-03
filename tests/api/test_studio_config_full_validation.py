"""Configs read from disk pass the full ``StudioConfig`` model (#1352).

Covers what Studio writes itself (new-workspace defaults, templates, merged
run configs) and every config fixture in the repo, so the stricter check
refuses nothing legitimate, plus the typed failures it now catches.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from planalign_api.models.scenario import ScenarioCreate
from planalign_api.models.studio_config import validate_studio_config
from planalign_api.models.workspace import WorkspaceCreate, WorkspaceUpdate
from planalign_api.routers.workspaces import new_workspace_defaults
from planalign_api.services.imported_workspace import prepare_imported_workspace
from planalign_api.services.simulation.run_execution import validate_run_config
from planalign_api.services.template_service import TemplateService
from planalign_api.services.workspace_service import _BUILTIN_DEFAULT_CONFIG
from planalign_api.storage.workspace_storage import WorkspaceStorage
from planalign_orchestrator.exceptions import ConfigurationError

pytestmark = pytest.mark.fast

ROOT = Path(__file__).resolve().parents[2]
CONFIG_FILES = sorted(
    str(path.relative_to(ROOT))
    for pattern in ("config/*.yaml", "scenarios/*.yaml", "tests/fixtures/**/*.yaml")
    for path in ROOT.glob(pattern)
)


def _studio_default() -> dict[str, Any]:
    shipped = yaml.safe_load((ROOT / "config/simulation_config.yaml").read_text())
    return new_workspace_defaults(shipped)


@pytest.mark.parametrize("relative", CONFIG_FILES)
def test_repo_config_files_pass(relative: str) -> None:
    config = yaml.safe_load((ROOT / relative).read_text(encoding="utf-8"))
    if isinstance(config, dict):
        validate_studio_config(config)


def test_new_workspace_defaults_pass() -> None:
    validate_studio_config(new_workspace_defaults(dict(_BUILTIN_DEFAULT_CONFIG)))
    validate_studio_config(_studio_default())


def test_templates_and_merged_run_configs_pass(tmp_path: Path) -> None:
    storage = WorkspaceStorage(tmp_path)
    workspace = storage.create_workspace(WorkspaceCreate(name="w"), _studio_default())
    for template in TemplateService().list_templates():
        validate_studio_config(template.config)
        scenario = storage.create_scenario(
            workspace.id,
            ScenarioCreate(name=template.id, config_overrides=template.config),
        )
        assert scenario is not None
        merged = storage.get_merged_config(workspace.id, scenario.id)
        assert merged is not None
        validate_run_config(merged, scenario.id, workspace.id)


def test_unknown_and_legacy_keys_are_kept() -> None:
    validate_studio_config(
        {
            "legacy_section": {"anything": [1, "two"]},
            "simulation": {"start_year": 2025, "not_a_studio_field": "x"},
            "dc_plan": {"auto_enroll_scope": "all_eligible", "custom": True},
        }
    )


@pytest.mark.parametrize(
    "config, field",
    [
        ({"simulation": {"start_year": "soon"}}, "simulation.start_year"),
        ({"workforce": {"total_termination_rate": "high"}}, "workforce"),
        (
            {"dc_plan": {"reenrollment_sweep_decline_probability": 5}},
            "dc_plan.reenrollment_sweep_decline_probability",
        ),
        ({"age_bands": "none"}, "age_bands"),
        ({"dc_plan": {"match_template": "unknown"}}, "dc_plan.match_template"),
    ],
)
def test_wrong_types_are_refused_without_echoing_values(
    config: dict[str, Any], field: str
) -> None:
    with pytest.raises(ValueError, match="Invalid configuration") as caught:
        validate_studio_config(config)
    message = str(caught.value)
    assert field in message
    assert "soon" not in message and "high" not in message


def test_a_base_config_written_by_sync_is_checked_at_run_time(tmp_path: Path) -> None:
    storage = WorkspaceStorage(tmp_path)
    workspace = storage.create_workspace(WorkspaceCreate(name="w"), _studio_default())
    scenario = storage.create_scenario(workspace.id, ScenarioCreate(name="s"))
    assert scenario is not None
    base = yaml.safe_load(storage._base_config_path(workspace.id).read_text())
    base["simulation"]["start_year"] = "soon"
    storage._base_config_path(workspace.id).write_text(yaml.safe_dump(base))

    merged = storage.get_merged_config(workspace.id, scenario.id)
    assert merged is not None
    with pytest.raises(ConfigurationError) as caught:
        validate_run_config(merged, scenario.id, workspace.id)
    assert "simulation.start_year" in caught.value.message
    assert str(tmp_path) not in caught.value.message


def _archive(root: Path, base_config: dict[str, Any]) -> Path:
    extracted = root / "extracted"
    (extracted / "scenarios").mkdir(parents=True)
    (extracted / "base_config.yaml").write_text(yaml.safe_dump(base_config))
    return extracted


def test_import_accepts_a_studio_base_config(tmp_path: Path) -> None:
    extracted = _archive(tmp_path, _studio_default())
    warnings: list[str] = []
    prepare_imported_workspace(extracted, tmp_path / "dest", "ws-new", "W", warnings)


def test_import_refuses_a_mistyped_base_config(tmp_path: Path) -> None:
    config = _studio_default()
    config["simulation"]["end_year"] = "later"
    extracted = _archive(tmp_path, config)

    with pytest.raises(ValueError, match="invalid base_config.yaml") as caught:
        prepare_imported_workspace(extracted, tmp_path / "dest", "ws-new", "W", [])
    assert "simulation.end_year" in str(caught.value)
    assert str(tmp_path) not in str(caught.value)


# -- round 2: saves, launch paths, merge guards, identifier messages ---------


def test_workspace_saves_use_the_full_model() -> None:
    from pydantic import ValidationError

    WorkspaceCreate(name="w", base_config=_studio_default())
    with pytest.raises(ValidationError, match="simulation.start_year"):
        WorkspaceCreate(name="w", base_config={"simulation": {"start_year": "soon"}})
    with pytest.raises(ValidationError, match="dc_plan"):
        WorkspaceUpdate(base_config={"dc_plan": {"auto_escalation": "maybe"}})


def test_coercible_values_are_still_accepted() -> None:
    validate_studio_config(
        {
            "simulation": {"start_year": "2025"},
            "workforce": {"total_termination_rate": "0.12"},
        }
    )


def _bad_storage(tmp_path: Path) -> tuple[WorkspaceStorage, str, str]:
    storage = WorkspaceStorage(tmp_path / "workspaces")
    config = _studio_default()
    workspace = storage.create_workspace(WorkspaceCreate(name="w"), config)
    scenario = storage.create_scenario(workspace.id, ScenarioCreate(name="s"))
    assert scenario is not None
    config["simulation"]["start_year"] = "soon"
    storage._base_config_path(workspace.id).write_text(yaml.safe_dump(config))
    return storage, workspace.id, scenario.id


def test_calibration_refuses_a_mistyped_config(tmp_path: Path) -> None:
    from fastapi import HTTPException

    from planalign_api.routers.calibration import _effective_workspace_config

    storage, ws, sc = _bad_storage(tmp_path)
    for scenario_id in (sc, None):
        with pytest.raises(HTTPException) as caught:
            _effective_workspace_config(ws, scenario_id, storage)
        assert caught.value.status_code == 422
        assert "simulation.start_year" in str(caught.value.detail)


def test_optimizer_refuses_a_mistyped_baseline(tmp_path: Path) -> None:
    from fastapi import HTTPException

    from planalign_api.routers.optimizer import _workspace_baseline_path

    storage, ws, _ = _bad_storage(tmp_path)
    with pytest.raises(HTTPException) as caught:
        _workspace_baseline_path(ws, storage)
    assert caught.value.status_code == 422


def test_fit_inputs_refuse_a_mistyped_config(tmp_path: Path) -> None:
    from datetime import datetime, timezone

    from planalign_api.models.param_fit import JobInputs, ParamFitJob, ParamFitRequest
    from planalign_api.services.param_fit.service import ParamFitError, ParamFitService

    storage, ws, sc = _bad_storage(tmp_path)
    scenario = storage.get_scenario(ws, sc)
    assert scenario is not None
    job = ParamFitJob(
        job_id="fit_bad",
        workspace_id=ws,
        mode="fit",
        status="queued",
        created_at=datetime.now(timezone.utc),
        request=ParamFitRequest(history_id="h", base_scenario_id=sc),
        inputs=JobInputs(
            history_id="h",
            source_digest="d",
            snapshots=[],
            base_scenario_id=sc,
            base_scenario_name="s",
            base_scenario_fingerprint="f",
        ),
    )
    merged = storage.get_merged_config(ws, sc) or {}
    with pytest.raises(ParamFitError) as caught:
        ParamFitService(storage)._prepare_inputs(job, merged, scenario)
    assert caught.value.status == 422


@pytest.mark.parametrize(
    "overrides, valid",
    [
        ({"dc_plan": None}, True),
        ({"dc_plan": {"match_template": "tiered"}, "employer_match": None}, True),
        ({"dc_plan": "tiered"}, False),
        ({"dc_plan": {"match_template": ["tiered"]}}, False),
    ],
    ids=["null-dc-plan", "null-employer-match", "string-dc-plan", "list-template"],
)
def test_null_or_mistyped_sections_merge_and_reach_the_validator(
    tmp_path: Path, overrides: dict[str, Any], valid: bool
) -> None:
    storage = WorkspaceStorage(tmp_path)
    base = {
        **_studio_default(),
        **{k: v for k, v in overrides.items() if k != "dc_plan"},
    }
    workspace = storage.create_workspace(WorkspaceCreate(name="w"), base)
    raw = {
        "id": "x",
        "workspace_id": workspace.id,
        "name": "s",
        "created_at": "2026-01-01T00:00:00+00:00",
    }
    from planalign_api.models.workspace import Workspace
    from planalign_api.models.scenario import Scenario

    scenario = Scenario.model_construct(
        **raw, config_overrides={"dc_plan": overrides["dc_plan"]}
    )
    loaded = storage.get_workspace(workspace.id)
    assert isinstance(loaded, Workspace)

    merged = storage._merge_config(loaded, scenario)

    if valid:
        validate_studio_config(merged)
    else:
        with pytest.raises(ValueError, match="dc_plan"):
            validate_studio_config(merged)


def test_identifier_errors_name_the_field_without_the_value() -> None:
    with pytest.raises(ValueError) as caught:
        validate_studio_config({"scenario_id": "bad;value"})
    message = str(caught.value)
    assert "scenario_id: invalid identifier" in message
    assert "bad;value" not in message
