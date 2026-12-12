"""Unit tests for per-design 'none', run-wide core_status: none, and rule order (#1430)."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from planalign_api.models.studio_config import StudioConfig
from planalign_orchestrator.config import (
    EmployerMatchSettings,
    PlanDesignAssignmentSettings,
    PlanDesignParametersMap,
    SimulationConfig,
    load_simulation_config,
    to_dbt_vars,
)
from planalign_orchestrator.config.dbt_var_validation import validate_dbt_vars
from planalign_orchestrator.config.plan_design import (
    CoreParameterSet,
    MatchParameterSet,
)
from planalign_orchestrator.run_metadata import (
    canonical_design_formula_families,
    compute_config_fingerprint,
)

pytestmark = [pytest.mark.fast, pytest.mark.config]

ROOT = Path(__file__).resolve().parents[3]
CONFIG_YAML = ROOT / "config/simulation_config.yaml"


def _base_design_payload(
    *,
    match: dict[str, Any] | None = None,
    employer_core: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "match": (
            match
            if match is not None
            else {
                "family": "deferral_based",
                "match_template": "tiered",
                "cap_percent": 0.04,
                "tiers": [
                    {"employee_min": 0.0, "employee_max": 0.03, "match_rate": 1.0},
                    {"employee_min": 0.03, "employee_max": 0.05, "match_rate": 0.5},
                ],
            }
        ),
        "employer_core": (
            employer_core
            if employer_core is not None
            else {"family": "flat", "contribution_rate": 0.03}
        ),
        "auto_enrollment": {
            "default_deferral_rate": 0.04,
            "window_days": 30,
            "scope": "new_hires_only",
        },
        "deferral_escalation": {"increment": 0.01, "cap": 0.08},
        "eligibility": {"waiting_period_days": 0},
    }


def _load_base_raw() -> dict[str, Any]:
    raw = yaml.safe_load(CONFIG_YAML.read_text())
    raw["scenario_id"] = "unit_per_design_none"
    return raw


# ---------------------------------------------------------------------------
# Per-design "none" config models
# ---------------------------------------------------------------------------


def test_match_parameter_set_accepts_none_with_or_without_cap_percent() -> None:
    omitted = MatchParameterSet.model_validate({"family": "none"})
    assert omitted.family == "none"
    assert omitted.cap_percent == 0.0
    assert omitted.match_template is None

    explicit = MatchParameterSet.model_validate({"family": "none", "cap_percent": 0.0})
    assert explicit.family == "none"
    assert explicit.cap_percent == 0.0


def test_match_parameter_set_still_requires_cap_percent_for_active_family() -> None:
    with pytest.raises(ValidationError, match="cap_percent"):
        MatchParameterSet.model_validate(
            {
                "family": "deferral_based",
                "tiers": [
                    {"employee_min": 0.0, "employee_max": 0.06, "match_rate": 0.5}
                ],
            }
        )


def test_core_parameter_set_accepts_none_with_or_without_rate() -> None:
    omitted = CoreParameterSet.model_validate({"family": "none"})
    assert omitted.family == "none"
    assert omitted.contribution_rate == 0.0

    explicit = CoreParameterSet.model_validate(
        {"family": "none", "contribution_rate": 0.0}
    )
    assert explicit.family == "none"
    assert explicit.contribution_rate == 0.0


def test_core_parameter_set_rejects_points_min_service_when_none() -> None:
    with pytest.raises(ValidationError, match="only allowed with the points_based"):
        CoreParameterSet.model_validate(
            {
                "family": "none",
                "points_min_service_years": 3,
                "points_pre_service_rate": 1.0,
            }
        )


def test_core_parameter_set_still_requires_rate_for_active_family() -> None:
    with pytest.raises(ValidationError, match="contribution_rate"):
        CoreParameterSet.model_validate({"family": "flat"})


def test_employer_match_settings_accepts_none_status() -> None:
    settings = EmployerMatchSettings(employer_match_status="none")
    assert settings.employer_match_status == "none"


# ---------------------------------------------------------------------------
# Resolution, dbt var export, and fingerprint stability
# ---------------------------------------------------------------------------


def test_per_design_none_exports_to_dbt_vars_without_requiring_schedules() -> None:
    raw = _load_base_raw()
    raw["employer_core_contribution"] = {
        "enabled": True,
        "status": "flat",
        "contribution_rate": 0.03,
        "integration": {
            "enabled": True,
            "level_mode": "fixed_dollar",
            "level_value": 100000,
            "disparity_rate": 0.02,
        },
    }
    raw["plan_design_assignment"] = {
        "default_plan_design_id": "existing",
        "rules": [
            {
                "type": "hire_date_cutoff",
                "cutoff": "2026-01-01",
                "plan_design_id": "new_hires",
            }
        ],
    }
    raw["plan_design_parameters"] = {
        "existing": _base_design_payload(),
        "new_hires": _base_design_payload(
            match={"family": "none"},
            employer_core={"family": "none"},
        ),
    }

    cfg = SimulationConfig.model_validate(raw)
    dbt_vars = to_dbt_vars(cfg)

    assert validate_dbt_vars(dbt_vars) == []
    exported = dbt_vars["plan_design_parameters"]
    assert exported["new_hires"]["match"]["family"] == "none"
    assert exported["new_hires"]["match"]["cap_percent"] == 0.0
    assert exported["new_hires"]["match"]["tiers"] == []
    assert exported["new_hires"]["employer_core"]["family"] == "none"
    assert exported["new_hires"]["employer_core"]["contribution_rate"] == 0.0
    assert exported["new_hires"]["employer_core"]["integration_enabled"] is False
    assert exported["new_hires"]["employer_core"]["integration_disparity_rate"] == 0.0
    # Active design keeps its formula and inherited global integration.
    assert exported["existing"]["employer_core"]["family"] == "flat"
    assert exported["existing"]["employer_core"]["integration_enabled"] is True
    assert exported["existing"]["employer_core"]["integration_disparity_rate"] == 0.02

    assert canonical_design_formula_families(cfg) == (
        '{"existing":{"core_family":"flat","match_family":"deferral_based"},'
        '"new_hires":{"core_family":"none","match_family":"none"}}'
    )


@pytest.mark.parametrize(
    ("overrides", "expected_status"),
    [
        ({"dc_plan": {"core_status": "none"}}, "none"),
        (
            {
                "employer_core_contribution": {
                    "enabled": True,
                    "status": "none",
                    "contribution_rate": 0.03,
                }
            },
            "none",
        ),
    ],
)
def test_run_wide_core_status_none_exports_and_validates(
    overrides: dict[str, Any], expected_status: str
) -> None:
    raw = _load_base_raw()
    for key, val in overrides.items():
        if isinstance(val, dict) and isinstance(raw.get(key), dict):
            raw[key] = {**raw[key], **val}
        else:
            raw[key] = val

    cfg = SimulationConfig.model_validate(raw)
    dbt_vars = to_dbt_vars(cfg)
    assert dbt_vars["employer_core_status"] == expected_status
    assert validate_dbt_vars(dbt_vars) == []


def test_run_wide_core_status_none_is_exported_for_the_engine() -> None:
    raw = _load_base_raw()
    raw["dc_plan"]["core_status"] = "none"

    dbt_vars = to_dbt_vars(SimulationConfig.model_validate(raw))

    assert dbt_vars["employer_core_status"] == "none"
    assert validate_dbt_vars(dbt_vars) == []


def test_omitted_design_family_does_not_follow_dc_plan_status() -> None:
    """A design that omits its family resolves as it did before #1430.

    `dc_plan.match_status` / `core_status` name the page-level formula; a design
    with its own tiers or rate and no family stays deferral-based / flat.
    """
    raw = _load_base_raw()
    raw["dc_plan"]["match_status"] = "points_based"
    raw["dc_plan"]["core_status"] = "graded_by_service"
    raw["plan_design_id"] = "single"
    match = _base_design_payload()["match"]
    del match["family"]
    raw["plan_design_parameters"] = {
        "single": _base_design_payload(
            match=match, employer_core={"contribution_rate": 0.03}
        )
    }

    resolved = SimulationConfig.model_validate(raw).validated_plan_design_parameters()

    assert resolved.root["single"].match.family == "deferral_based"
    assert resolved.root["single"].employer_core.family == "flat"


def test_design_never_inherits_none_from_the_engine_section() -> None:
    """`dc_plan.match_status` drives the run, so an engine-section `none` must
    not silently switch a design's match off."""
    raw = _load_base_raw()
    raw["employer_match"] = {
        **(raw.get("employer_match") or {}),
        "employer_match_status": "none",
    }
    raw["dc_plan"]["match_status"] = "deferral_based"
    raw["plan_design_id"] = "single"
    match = _base_design_payload()["match"]
    del match["family"]
    raw["plan_design_parameters"] = {"single": _base_design_payload(match=match)}

    resolved = SimulationConfig.model_validate(raw).validated_plan_design_parameters()

    assert resolved.root["single"].match.family == "deferral_based"


def test_none_family_accepts_explicit_null_rate() -> None:
    assert (
        MatchParameterSet.model_validate(
            {"family": "none", "cap_percent": None}
        ).cap_percent
        == 0.0
    )
    assert (
        CoreParameterSet.model_validate(
            {"family": "none", "contribution_rate": None}
        ).contribution_rate
        == 0.0
    )


def test_existing_two_design_config_payload_and_fingerprint_stable() -> None:
    raw = _load_base_raw()
    raw["plan_design_assignment"] = {
        "default_plan_design_id": "existing",
        "rules": [
            {
                "type": "hire_date_cutoff",
                "cutoff": "2026-01-01",
                "plan_design_id": "new_hires",
            }
        ],
    }
    raw["plan_design_parameters"] = {
        "existing": _base_design_payload(),
        "new_hires": _base_design_payload(
            employer_core={"family": "flat", "contribution_rate": 0.05}
        ),
    }

    cfg_a = SimulationConfig.model_validate(deepcopy(raw))
    cfg_b = SimulationConfig.model_validate(deepcopy(raw))
    assert compute_config_fingerprint(cfg_a) == compute_config_fingerprint(cfg_b)
    dbt_vars = to_dbt_vars(cfg_a)
    assert validate_dbt_vars(dbt_vars) == []
    assert set(dbt_vars["plan_design_parameters"]["existing"]["match"].keys()) == {
        "family",
        "match_template",
        "cap_percent",
        "tiers",
        "graded_schedule",
        "tenure_graded_bands",
        "points_tiers",
    }


def test_validate_dbt_vars_rejects_bad_types_in_none_design() -> None:
    payload = {"only": _base_design_payload(match={"family": "none"})}
    payload["only"]["match"]["cap_percent"] = "0.0"
    problems = validate_dbt_vars({"plan_design_parameters": payload})
    assert [p["field"] for p in problems] == ["plan_design_parameters"]


# ---------------------------------------------------------------------------
# Rule-order validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "cutoffs",
    [
        [],
        ["2026-01-01"],
        ["2026-01-01", "2020-01-01"],
        ["2026-01-01", "2020-01-01", "2015-01-01"],
    ],
)
def test_descending_cutoff_rules_pass_all_validators(
    cutoffs: list[str], tmp_path: Path
) -> None:
    assignment = {
        "default_plan_design_id": "legacy",
        "rules": [
            {
                "type": "hire_date_cutoff",
                "cutoff": cutoff,
                "plan_design_id": f"tier_{idx}",
            }
            for idx, cutoff in enumerate(cutoffs)
        ],
    }
    parsed = PlanDesignAssignmentSettings.model_validate(assignment)
    assert len(parsed.rules) == len(cutoffs)
    assert validate_dbt_vars({"plan_design_assignment": assignment}) == []
    StudioConfig.model_validate({"plan_design_assignment": assignment})

    raw = _load_base_raw()
    raw["plan_design_assignment"] = assignment
    cfg_path = tmp_path / "valid_rules.yaml"
    cfg_path.write_text(yaml.safe_dump(raw, sort_keys=False))
    loaded = load_simulation_config(cfg_path, env_overrides=False)
    assert loaded.plan_design_assignment is not None
    assert [
        r.cutoff.isoformat() for r in loaded.plan_design_assignment.rules
    ] == cutoffs


@pytest.mark.parametrize(
    ("cutoffs", "earlier", "later"),
    [
        (["2015-01-01", "2026-01-01"], "2015-01-01", "2026-01-01"),
        (["2026-01-01", "2015-01-01", "2020-01-01"], "2015-01-01", "2020-01-01"),
    ],
)
def test_out_of_order_cutoff_rules_fail_with_clear_message(
    cutoffs: list[str], earlier: str, later: str, tmp_path: Path
) -> None:
    assignment = {
        "default_plan_design_id": "legacy",
        "rules": [
            {
                "type": "hire_date_cutoff",
                "cutoff": cutoff,
                "plan_design_id": f"tier_{idx}",
            }
            for idx, cutoff in enumerate(cutoffs)
        ],
    }

    with pytest.raises(ValidationError) as exc_info:
        PlanDesignAssignmentSettings.model_validate(assignment)
    message = str(exc_info.value)
    assert "descending" in message
    assert earlier in message
    assert later in message
    assert "accepted before" in message

    raw = _load_base_raw()
    raw["plan_design_assignment"] = assignment
    cfg_path = tmp_path / "out_of_order_rules.yaml"
    cfg_path.write_text(yaml.safe_dump(raw, sort_keys=False))
    with pytest.raises(ValueError, match="descending.*accepted before"):
        load_simulation_config(cfg_path, env_overrides=False)

    problems = validate_dbt_vars({"plan_design_assignment": assignment})
    assert [p["field"] for p in problems] == ["plan_design_assignment"]
    assert "descending" in problems[0]["message"]
    assert "accepted before" in problems[0]["message"]

    # Studio must still load a scenario saved with such rules so it can be fixed.
    StudioConfig.model_validate({"plan_design_assignment": assignment})


@pytest.mark.parametrize(
    "cutoffs",
    [
        ["2020-01-01", "2020-01-01"],
        ["2026-01-01", "2020-01-01", "2020-01-01"],
    ],
)
def test_equal_cutoff_dates_keep_existing_distinct_error(cutoffs: list[str]) -> None:
    assignment = {
        "default_plan_design_id": "legacy",
        "rules": [
            {
                "type": "hire_date_cutoff",
                "cutoff": cutoff,
                "plan_design_id": f"tier_{idx}",
            }
            for idx, cutoff in enumerate(cutoffs)
        ],
    }

    with pytest.raises(
        ValidationError, match="hire-date cutoff rules must use distinct cutoff dates"
    ):
        PlanDesignAssignmentSettings.model_validate(assignment)

    problems = validate_dbt_vars({"plan_design_assignment": assignment})
    assert [p["field"] for p in problems] == ["plan_design_assignment"]
    assert (
        problems[0]["message"]
        == "hire-date cutoff rules must use distinct cutoff dates"
    )

    # Studio still loads the saved scenario; the run is what rejects it.
    StudioConfig.model_validate({"plan_design_assignment": assignment})


def test_plan_design_parameters_map_round_trips_none_through_to_dbt_payload() -> None:
    params = PlanDesignParametersMap.model_validate(
        {
            "only": _base_design_payload(
                match={"family": "none"},
                employer_core={"family": "none"},
            )
        }
    )
    payload = params.to_dbt_payload()
    assert validate_dbt_vars({"plan_design_parameters": payload}) == []
