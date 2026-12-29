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
from tests.helpers.dbt_jinja import require_optional_iso_date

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


@pytest.mark.parametrize(
    (
        "hire_date",
        "annual_hours",
        "threshold",
        "freq",
        "expected_qual",
        "expected_entry",
    ),
    [
        # H11: Jan 1, 2024 (leap year) hire @ 300 hrs/yr, 600 cumulative -> finishes Dec 31, 2025 -> Jan 1, 2026.
        (date(2024, 1, 1), 300.0, 600, "annual", date(2025, 12, 31), date(2026, 1, 1)),
        # 3 full years: 2024 + 2025 + 2026 -> finishes Dec 31, 2026 -> Jan 1, 2027.
        (date(2024, 1, 1), 200.0, 600, "annual", date(2026, 12, 31), date(2027, 1, 1)),
        # Exact 1 full leap year -> finishes Dec 31, 2024 -> Jan 1, 2025.
        (date(2024, 1, 1), 600.0, 600, "annual", date(2024, 12, 31), date(2025, 1, 1)),
        # Mid-year hire spilling into next year.
        (
            date(2024, 10, 1),
            1200.0,
            600,
            "quarterly",
            date(2025, 4, 1),
            date(2025, 4, 1),
        ),
    ],
)
def test_hours_qualification_date_cumulative_leap_year_boundary(
    hire_date: date,
    annual_hours: float,
    threshold: int,
    freq: str,
    expected_qual: date,
    expected_entry: date,
) -> None:
    macro = Path("dbt/macros/next_entry_date.sql").read_text()
    tpl = (
        macro
        + "\nWITH q AS (SELECT {{ hours_qualification_date(hire_sql, hrs_sql, threshold) }} AS qd)"
        + "\nSELECT qd, {{ next_entry_date('qd', freq_sql) }} FROM q"
    )
    sql = (
        Environment()
        .from_string(tpl)
        .render(
            hire_sql=f"DATE '{hire_date.isoformat()}'",
            hrs_sql=f"{annual_hours}::DOUBLE",
            threshold=threshold,
            freq_sql=f"'{freq}'",
        )
    )
    with duckdb.connect(":memory:") as conn:
        row = conn.execute(sql).fetchone()
    assert row is not None
    assert row[0] == expected_qual
    assert row[1] == expected_entry


def test_plan_level_age_snapping_independent_of_integer_age() -> None:
    # H4: Born Jan 6, 2005, hired Feb 1, 2025, min age 21, annual entry -> Jan 1, 2027 (not Jan 1, 2026).
    model_sql = Path(
        "dbt/models/intermediate/int_plan_eligibility_determination.sql"
    ).read_text()
    raw_age_date = model_sql.split("AS raw_service_date")[1].split("AS raw_age_date")[0]
    assert "employee_birth_date" in raw_age_date
    assert "current_age" not in raw_age_date

    macro = Path("dbt/macros/next_entry_date.sql").read_text()
    tpl = macro + """
        WITH inp AS (
          SELECT
            DATE '2005-01-06' AS birth_date,
            DATE '2025-02-01' AS hire_date,
            21 AS min_age,
            'annual' AS freq
        ),
        dates AS (
          SELECT
            hire_date AS raw_service_date,
            CAST(birth_date + INTERVAL (min_age * 12) MONTH AS DATE) AS raw_age_date,
            freq
          FROM inp
        )
        SELECT {{ next_entry_date('GREATEST(raw_service_date, raw_age_date)', 'freq') }} AS entry_date
        FROM dates
        """
    sql = Environment().from_string(tpl).render()
    with duckdb.connect(":memory:") as conn:
        row = conn.execute(sql).fetchone()
    assert row is not None
    assert row[0] == date(2027, 1, 1)


def test_deferred_hire_auto_enrollment_scope_both_filters_match() -> None:
    # H3: int_enrollment_events must pass aw.eligibility_effective_date to is_auto_enrollment_row too.
    enroll_sql = Path("dbt/models/intermediate/int_enrollment_events.sql").read_text()
    assert (
        "is_eligible_for_auto_enrollment_scope('aw.employee_hire_date', 'aw.simulation_year', 'aw.auto_enrollment_scope', 'aw.eligibility_effective_date')"
        in enroll_sql
    )
    assert (
        "is_eligible_for_auto_enrollment_scope('aw.employee_hire_date', 'aw.simulation_year', 'aw.auto_enrollment_scope')"
        not in enroll_sql
    )

    macro = Path("dbt/macros/enrollment_eligibility.sql").read_text()
    tpl = macro + """
        SELECT {{ is_eligible_for_auto_enrollment_scope(
          "DATE '2025-08-01'", '2026', "'new_hires_only'", "DATE '2026-01-01'"
        ) }} AS in_scope
        """
    sql = (
        Environment()
        .from_string(tpl)
        .render(
            var=lambda _k, d=None: d,
            require_optional_iso_date=require_optional_iso_date,
            **{"return": lambda x: x},
        )
    )
    with duckdb.connect(":memory:") as conn:
        row = conn.execute(sql).fetchone()
    assert row is not None and row[0] is True


def test_midyear_match_proration_excludes_pre_entry_optout_and_avoids_double_discount() -> (
    None
):
    # H1 + M11: Verify post-match-entry eligible_compensation, deferral_rate, and match dollars.
    with duckdb.connect(":memory:") as conn:
        rows = conn.execute("""
            WITH cases AS (
              SELECT
                'jan_optout' AS emp,
                TRUE AS is_same_year_enroll_optout,
                DATE '2025-01-01' AS employment_start_date,
                DATE '2025-12-31' AS employment_end_date,
                DATE '2025-01-01' AS enroll_date,
                DATE '2025-01-31' AS opt_out_date,
                DATE '2025-07-01' AS match_entry_date,
                0.5041::DOUBLE AS match_entry_proration_factor,
                3100.0::DOUBLE AS total_contribution_base_compensation,
                0.06::DOUBLE AS effective_annual_deferral_rate,
                NULL::STRUCT(s DATE, e DATE, rate DOUBLE)[] AS rate_periods
              UNION ALL
              SELECT
                'jul_enroll_and_match' AS emp,
                FALSE AS is_same_year_enroll_optout,
                DATE '2025-01-01' AS employment_start_date,
                DATE '2025-12-31' AS employment_end_date,
                DATE '2025-07-01' AS enroll_date,
                NULL::DATE AS opt_out_date,
                DATE '2025-07-01' AS match_entry_date,
                0.5041::DOUBLE AS match_entry_proration_factor,
                36500.0::DOUBLE AS total_contribution_base_compensation,
                (0.06 * 184 / 365)::DOUBLE AS effective_annual_deferral_rate,
                [
                  {'s': DATE '2025-01-01', 'e': DATE '2025-06-30', 'rate': 0.0},
                  {'s': DATE '2025-07-01', 'e': DATE '2025-12-31', 'rate': 0.06}
                ] AS rate_periods
              UNION ALL
              SELECT
                'jul_enroll_with_10pct_raise' AS emp,
                FALSE AS is_same_year_enroll_optout,
                DATE '2025-01-01' AS employment_start_date,
                DATE '2025-12-31' AS employment_end_date,
                DATE '2025-07-01' AS enroll_date,
                NULL::DATE AS opt_out_date,
                DATE '2025-07-01' AS match_entry_date,
                0.5041::DOUBLE AS match_entry_proration_factor,
                -- $38,341.20 earned comp (exact penny rounding edge: no 1-cent overmatch!)
                38341.20::DOUBLE AS total_contribution_base_compensation,
                (0.03 * 184 / 365)::DOUBLE AS effective_annual_deferral_rate,
                [
                  {'s': DATE '2025-01-01', 'e': DATE '2025-06-30', 'rate': 0.0},
                  {'s': DATE '2025-07-01', 'e': DATE '2025-12-31', 'rate': 0.03}
                ] AS rate_periods
            ),
            evaled AS (
              SELECT
                emp,
                ROUND(total_contribution_base_compensation * effective_annual_deferral_rate, 2) AS annual_deferrals,
                CASE
                  WHEN match_entry_proration_factor < 1.0 AND is_same_year_enroll_optout THEN
                    CASE WHEN LEAST(opt_out_date, employment_end_date) < match_entry_date THEN 0.0
                    ELSE total_contribution_base_compensation END
                  WHEN match_entry_proration_factor < 1.0 AND match_entry_date > employment_start_date THEN
                    total_contribution_base_compensation * GREATEST(0.0, LEAST(1.0,
                      (DATEDIFF('day', match_entry_date, employment_end_date) + 1)::DOUBLE
                      / NULLIF((DATEDIFF('day', employment_start_date, employment_end_date) + 1)::DOUBLE, 0.0)
                    ))
                  ELSE total_contribution_base_compensation
                END AS eligible_comp,
                CASE
                  WHEN match_entry_proration_factor < 1.0 AND is_same_year_enroll_optout THEN
                    CASE WHEN LEAST(opt_out_date, employment_end_date) < match_entry_date THEN 0.0
                    ELSE effective_annual_deferral_rate END
                  WHEN match_entry_proration_factor < 1.0 AND match_entry_date > employment_start_date THEN
                    LIST_SUM(LIST_TRANSFORM(rate_periods, lambda rp: CASE
                      WHEN rp.e >= match_entry_date AND rp.s <= employment_end_date
                      THEN rp.rate * (DATEDIFF('day', GREATEST(rp.s, match_entry_date), LEAST(rp.e, employment_end_date)) + 1)
                      ELSE 0.0 END)) / (DATEDIFF('day', match_entry_date, employment_end_date) + 1)::DOUBLE
                  ELSE effective_annual_deferral_rate
                END AS eff_rate
              FROM cases
            )
            SELECT
              emp,
              annual_deferrals,
              eligible_comp,
              eff_rate,
              ROUND(eligible_comp * LEAST(eff_rate, 0.06), 2) AS match_at_6pct_cap,
              ROUND(eligible_comp * LEAST(eff_rate, 0.04), 2) AS match_at_4pct_cap
            FROM evaled
            ORDER BY emp
        """).fetchall()
    by_emp = {r[0]: r[1:] for r in rows}
    # Jan enroll/opt-out before Jul match entry: $0 comp, 0% rate, $0 match.
    assert by_emp["jan_optout"][1:] == (0.0, 0.0, 0.0, 0.0)
    # Jul enroll at 6% + Jul match entry on $36,500/yr: $18,400 post-entry comp, 6% rate -> $1,104 match (NOT $556.54!).
    assert by_emp["jul_enroll_and_match"][0] == pytest.approx(1104.0)
    assert by_emp["jul_enroll_and_match"][1] == pytest.approx(18400.0)
    assert by_emp["jul_enroll_and_match"][2] == pytest.approx(0.06)
    assert by_emp["jul_enroll_and_match"][3] == pytest.approx(1104.0)
    assert by_emp["jul_enroll_and_match"][4] == pytest.approx(736.0)
    # Jul enroll at 3% + simultaneous 10% raise ($38,341.20 earned): exact $579.84 match == $579.84 deferrals (no 1-cent overmatch!).
    deferrals_raise, comp_raise, rate_raise, match_raise, _ = by_emp[
        "jul_enroll_with_10pct_raise"
    ]
    assert deferrals_raise == pytest.approx(579.84)
    assert rate_raise == pytest.approx(0.03)
    assert match_raise == pytest.approx(579.84)
    assert match_raise <= deferrals_raise
    assert comp_raise == pytest.approx(38341.20 * 184 / 365)


@pytest.mark.parametrize("bad_age", [[], {}, float("nan"), float("inf")])
def test_malformed_minimum_age_types_raise_value_error(bad_age: object) -> None:
    # H7: Malformed minimum_age values must raise ValueError instead of being swallowed as TypeError.
    for section in ("employer_core_contribution", "employer_match"):
        raw = load_simulation_config("config/simulation_config.yaml").model_dump()
        raw[section]["eligibility"]["minimum_age"] = bad_age
        with pytest.raises(ValueError, match="minimum_age"):
            cfg = SimulationConfig.model_validate(raw)
            to_dbt_vars(cfg)
