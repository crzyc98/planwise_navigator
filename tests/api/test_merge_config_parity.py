"""Merging keeps main's results for every config main merged without an error (#1352).

The type guards added to ``_merge_config`` only stop crashes on null or
mistyped sections; they must not change what a working config merges to.
"""

from __future__ import annotations

import copy
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import pytest

from planalign_api.models.scenario import Scenario
from planalign_api.models.workspace import Workspace
from planalign_api.storage.workspace_storage import WorkspaceStorage

pytestmark = pytest.mark.fast

_TEMPLATE_TO_FORMULA = {
    "simple": "simple_match",
    "tiered": "tiered_match",
    "stretch": "stretch_match",
    "safe_harbor": "safe_harbor_basic",
    "qaca": "qaca_safe_harbor",
}


def _main_merge(storage: WorkspaceStorage, base: dict, overrides: dict) -> dict:
    """``_merge_config`` as on origin/main before this change, verbatim."""
    merged = storage._deep_merge(base, overrides)
    _match_template = merged.get("dc_plan", {}).get("match_template")
    if _match_template and "employer_match" in merged:
        merged["employer_match"]["active_formula"] = _TEMPLATE_TO_FORMULA.get(
            _match_template, _match_template
        )
    storage._resolve_deferral_match_response(merged)
    if "employer_match" not in merged:
        merged["employer_match"] = {
            "active_formula": "simple_match",
            "formulas": {
                "simple_match": {
                    "name": "Simple Match",
                    "type": "simple",
                    "match_rate": 0.50,
                    "max_match_percentage": 0.06,
                },
            },
        }
    if "employer_core_contribution" not in merged:
        merged["employer_core_contribution"] = {
            "enabled": True,
            "status": "flat",
            "contribution_rate": 0.03,
        }
    storage._inject_seed_config_defaults(merged)
    return merged


def _merge(storage: WorkspaceStorage, base: dict, overrides: dict) -> dict:
    now = datetime.now(timezone.utc)
    workspace = Workspace(
        id="w",
        name="w",
        created_at=now,
        updated_at=now,
        base_config=base,
        storage_path=str(storage.workspaces_root),
    )
    scenario = Scenario.model_construct(
        id="s", workspace_id="w", name="s", created_at=now, config_overrides=overrides
    )
    return storage._merge_config(workspace, scenario)


NULL_SECTIONS: dict[str, Any] = {
    "employer_match": None,
    "employer_core_contribution": None,
}
MATCH: dict[str, Any] = {"active_formula": "simple_match", "formulas": {}}
DC_PLANS: list[Optional[dict[str, Any]]] = [
    None,  # absent
    {"auto_enroll": True},
    {"core_enabled": False, "match_enabled": False},
]
CASES: list[tuple[dict[str, Any], dict[str, Any]]] = [
    *(
        (
            {**NULL_SECTIONS, **({} if dc is None else {"dc_plan": dc})},
            {},
        )
        for dc in DC_PLANS
    ),
    ({"employer_match": MATCH}, {"dc_plan": {"match_template": "tiered"}}),
    ({"employer_match": MATCH}, {"dc_plan": {"match_template": "custom_name"}}),
    ({"employer_match": MATCH}, {"dc_plan": {"match_template": 7}}),
    ({"employer_match": MATCH}, {"dc_plan": {"match_template": ""}}),
    ({}, {"dc_plan": {"match_template": "qaca"}}),
    ({"employer_match": "legacy"}, {}),
    ({"employer_core_contribution": {"enabled": False}}, {}),
]


@pytest.mark.parametrize("base, overrides", CASES)
def test_merging_matches_main(
    tmp_path: Path, base: dict[str, Any], overrides: dict[str, Any]
) -> None:
    storage = WorkspaceStorage(tmp_path)
    expected = _main_merge(storage, copy.deepcopy(base), copy.deepcopy(overrides))
    assert _merge(storage, copy.deepcopy(base), copy.deepcopy(overrides)) == expected


@pytest.mark.parametrize("dc_plan", DC_PLANS)
def test_stored_null_sections_stay_null(
    tmp_path: Path, dc_plan: Optional[dict[str, Any]]
) -> None:
    base = {**NULL_SECTIONS, **({} if dc_plan is None else {"dc_plan": dc_plan})}
    merged = _merge(WorkspaceStorage(tmp_path), base, {})
    assert merged["employer_match"] is None
    assert merged["employer_core_contribution"] is None
