"""Fast tests for entry dates, hours-to-enter gates, and new-hire hours distributions."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import duckdb
import pytest
from jinja2 import Environment

from planalign_api.services.comparison_integrity import config_group
from planalign_orchestrator.config import load_simulation_config, to_dbt_vars
from planalign_orchestrator.config.dbt_var_validation import validate_dbt_vars
from planalign_orchestrator.config.loader import SimulationConfig

pytestmark = pytest.mark.fast


def _render_next_entry_date(qual_date_sql: str, freq_sql: str) -> str:
    macro = Path("dbt/macros/next_entry_date.sql").read_text()
    tpl = macro + "\nSELECT {{ next_entry_date(qual_date_sql, freq_sql) }}"
    return (
        Environment()
        .from_string(tpl)
        .render(qual_date_sql=qual_date_sql, freq_sql=freq_sql)
    )


@pytest.mark.parametrize(
    ("qual_date", "frequency", "expected"),
    [
        (date(2027, 9, 1), "immediate", date(2027, 9, 1)),
        (date(2027, 9, 1), "monthly", date(2027, 9, 1)),
        (date(2027, 9, 2), "monthly", date(2027, 10, 1)),
        (date(2027, 12, 15), "monthly", date(2028, 1, 1)),
        (date(2027, 9, 1), "quarterly", date(2027, 10, 1)),
        (date(2027, 10, 1), "quarterly", date(2027, 10, 1)),
        (date(2027, 10, 2), "quarterly", date(2028, 1, 1)),
        (date(2028, 1, 1), "semi_annual", date(2028, 1, 1)),
        (date(2028, 1, 2), "semi_annual", date(2028, 7, 1)),
        (date(2028, 7, 1), "semi_annual", date(2028, 7, 1)),
        (date(2028, 7, 2), "semi_annual", date(2029, 1, 1)),
        (date(2027, 9, 1), "annual", date(2028, 1, 1)),
        (date(2028, 1, 1), "annual", date(2028, 1, 1)),
        (date(2028, 1, 2), "annual", date(2029, 1, 1)),
        (date(2028, 2, 1), "annual", date(2029, 1, 1)),
    ],
)
def test_next_entry_date_macro(qual_date: date, frequency: str, expected: date) -> None:
    sql = _render_next_entry_date(f"DATE '{qual_date.isoformat()}'", f"'{frequency}'")
    with duckdb.connect(":memory:") as conn:
        actual = conn.execute(sql).fetchone()
    assert actual is not None
    assert actual[0] == expected


def test_default_config_omits_new_optional_dbt_vars() -> None:
    cfg = load_simulation_config("config/simulation_config.yaml")
    exported = to_dbt_vars(cfg)
    assert "new_hire_hours_distribution" not in exported
    assert "scale_new_hire_pay_by_hours" not in exported
    assert "plan_eligibility_entry_date_frequency" not in exported
    assert (
        "entry_date_frequency"
        not in exported["employer_core_contribution"]["eligibility"]
    )
    assert (
        "waiting_period_months"
        not in exported["employer_core_contribution"]["eligibility"]
    )
    assert (
        "entry_hours_threshold"
        not in exported["employer_core_contribution"]["eligibility"]
    )
    assert validate_dbt_vars(exported) == []


def test_hours_distribution_preserves_zero_weight_rows_and_labels() -> None:
    raw = load_simulation_config("config/simulation_config.yaml").model_dump()
    raw["workforce"]["new_hire_hours_distribution"] = [
        {"annual_hours": 300, "weight": 0.0, "pay_factor": 0.14, "label": "0-499"},
        {"annual_hours": 750, "weight": 0.20, "pay_factor": 0.36, "label": "600-999"},
        {"annual_hours": 2080, "weight": 0.80, "pay_factor": 1.00, "label": "2000+"},
    ]
    raw["workforce"]["scale_new_hire_pay_by_hours"] = True
    cfg = SimulationConfig.model_validate(raw)
    exported = to_dbt_vars(cfg)

    assert validate_dbt_vars(exported) == []
    assert exported["scale_new_hire_pay_by_hours"] is True
    assert len(exported["new_hire_hours_distribution"]) == 3
    assert exported["new_hire_hours_distribution"][0]["weight"] == 0.0
    assert exported["new_hire_hours_distribution"][0]["label"] == "0-499"


def test_studio_isolated_resets_clear_inherited_yaml_entry_gates() -> None:
    raw = load_simulation_config("config/simulation_config.yaml").model_dump()
    raw["eligibility"]["entry_date_frequency"] = "annual"
    raw["employer_core_contribution"]["eligibility"].update(
        {
            "minimum_age": 20.5,
            "waiting_period_months": 6,
            "entry_date_frequency": "annual",
        }
    )
    raw["employer_match"]["eligibility"].update(
        {
            "waiting_period_months": 6,
            "entry_date_frequency": "semi_annual",
        }
    )
    raw["dc_plan"].update(
        {
            "eligibility_entry_date_frequency": "immediate",
            "core_waiting_period_months": 0,
            "core_minimum_age": None,
            "core_entry_date_frequency": "immediate",
            "match_waiting_period_months": 0,
            "match_entry_date_frequency": "immediate",
        }
    )
    cfg = SimulationConfig.model_validate(raw)
    exported = to_dbt_vars(cfg)

    assert validate_dbt_vars(exported) == []
    assert "plan_eligibility_entry_date_frequency" not in exported
    core_elig = exported["employer_core_contribution"]["eligibility"]
    assert "waiting_period_months" not in core_elig
    assert "minimum_age" not in core_elig
    assert "entry_date_frequency" not in core_elig
    match_elig = exported["employer_match"]["eligibility"]
    assert "waiting_period_months" not in match_elig
    assert "entry_date_frequency" not in match_elig


def test_match_entry_gate_only_edit_preserves_legacy_apply_eligibility_false() -> None:
    raw = load_simulation_config("config/simulation_config.yaml").model_dump()
    raw["employer_match"]["apply_eligibility"] = False
    raw["employer_match"]["eligibility"]["minimum_hours_annual"] = 1500
    raw["dc_plan"]["match_entry_date_frequency"] = "quarterly"
    cfg = SimulationConfig.model_validate(raw)
    exported = to_dbt_vars(cfg)

    assert validate_dbt_vars(exported) == []
    assert exported["employer_match"]["apply_eligibility"] is False
    assert (
        exported["employer_match"]["eligibility"]["entry_date_frequency"] == "quarterly"
    )


def test_invalid_core_entry_gate_raises_and_bounds_are_validated() -> None:
    raw = load_simulation_config("config/simulation_config.yaml").model_dump()
    raw["employer_core_contribution"]["eligibility"]["waiting_period_months"] = "bad"
    cfg = SimulationConfig.model_validate(raw)
    with pytest.raises(ValueError, match="waiting_period_months"):
        to_dbt_vars(cfg)

    bad_vars = to_dbt_vars(load_simulation_config("config/simulation_config.yaml"))
    bad_vars["employer_core_contribution"]["eligibility"]["waiting_period_months"] = 121
    bad_vars["employer_core_contribution"]["eligibility"][
        "entry_hours_threshold"
    ] = 3121
    problems = validate_dbt_vars(bad_vars)
    fields = {p["field"] for p in problems}
    assert "employer_core_contribution.eligibility.waiting_period_months" in fields
    assert "employer_core_contribution.eligibility.entry_hours_threshold" in fields


def test_plan_entry_date_classified_as_plan_design_for_like_for_like() -> None:
    assert config_group("dc_plan.eligibility_entry_date_frequency") == "plan_design"
    assert config_group("eligibility.entry_date_frequency") == "plan_design"


def test_hours_distribution_rejects_bad_weights() -> None:
    raw = load_simulation_config("config/simulation_config.yaml").model_dump()
    raw["workforce"]["new_hire_hours_distribution"] = [
        {"annual_hours": 500, "weight": 0.4},
        {"annual_hours": 2080, "weight": 0.4},
    ]
    with pytest.raises(ValueError, match="weights must sum to 1.0"):
        SimulationConfig.model_validate(raw)
