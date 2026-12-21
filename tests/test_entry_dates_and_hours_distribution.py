"""Fast tests for entry dates, hours-to-enter gates, and new-hire hours distributions."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import duckdb
import pytest
from jinja2 import Environment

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


def test_hours_distribution_and_entry_gate_config_export_and_validate() -> None:
    raw = load_simulation_config("config/simulation_config.yaml").model_dump()
    raw["workforce"]["new_hire_hours_distribution"] = [
        {"annual_hours": 300, "weight": 0.10, "pay_factor": 0.14, "label": "0-499"},
        {"annual_hours": 750, "weight": 0.20, "pay_factor": 0.36, "label": "600-999"},
        {"annual_hours": 2080, "weight": 0.70, "pay_factor": 1.00, "label": "2000+"},
    ]
    raw["workforce"]["scale_new_hire_pay_by_hours"] = True
    raw["eligibility"]["entry_date_frequency"] = "semi_annual"
    raw["employer_core_contribution"]["eligibility"].update(
        {
            "minimum_age": 20.5,
            "waiting_period_months": 6,
            "entry_hours_threshold": 0,
            "entry_date_frequency": "annual",
            "minimum_hours_annual": 1000,
            "hired_on_or_after": "2012-01-01",
        }
    )
    cfg = SimulationConfig.model_validate(raw)
    exported = to_dbt_vars(cfg)

    assert validate_dbt_vars(exported) == []
    assert exported["scale_new_hire_pay_by_hours"] is True
    assert len(exported["new_hire_hours_distribution"]) == 3
    assert exported["plan_eligibility_entry_date_frequency"] == "semi_annual"
    core_elig = exported["employer_core_contribution"]["eligibility"]
    assert core_elig["minimum_age"] == 20.5
    assert core_elig["waiting_period_months"] == 6
    assert core_elig["entry_date_frequency"] == "annual"
    assert "entry_hours_threshold" not in core_elig


def test_dc_plan_ui_entry_gate_overrides_export_cleanly() -> None:
    raw = load_simulation_config("config/simulation_config.yaml").model_dump()
    raw["dc_plan"].update(
        {
            "eligibility_entry_date_frequency": "quarterly",
            "core_waiting_period_months": 0,
            "core_entry_hours_threshold": 600,
            "core_entry_hours_period": "annual",
            "core_entry_date_frequency": "annual",
            "core_minimum_age": 20.5,
            "core_min_hours_annual": 600,
            "match_entry_date_frequency": "semi_annual",
            "match_prorate_comp_from_entry_date": False,
        }
    )
    cfg = SimulationConfig.model_validate(raw)
    exported = to_dbt_vars(cfg)

    assert validate_dbt_vars(exported) == []
    assert exported["plan_eligibility_entry_date_frequency"] == "quarterly"
    core_elig = exported["employer_core_contribution"]["eligibility"]
    assert core_elig["entry_hours_threshold"] == 600
    assert core_elig["entry_date_frequency"] == "annual"
    assert core_elig["minimum_age"] == 20.5
    assert core_elig["minimum_hours_annual"] == 600
    match_elig = exported["employer_match"]["eligibility"]
    assert match_elig["entry_date_frequency"] == "semi_annual"
    assert match_elig["prorate_comp_from_entry_date"] is False


def test_hours_distribution_rejects_bad_weights() -> None:
    raw = load_simulation_config("config/simulation_config.yaml").model_dump()
    raw["workforce"]["new_hire_hours_distribution"] = [
        {"annual_hours": 500, "weight": 0.4},
        {"annual_hours": 2080, "weight": 0.4},
    ]
    with pytest.raises(ValueError, match="weights must sum to 1.0"):
        SimulationConfig.model_validate(raw)
