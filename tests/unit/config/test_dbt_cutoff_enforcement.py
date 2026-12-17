"""Unit tests for dbt/engine hire-date cutoff validation and enforcement."""

from __future__ import annotations

from datetime import date
from pathlib import Path
import re
from types import SimpleNamespace
from typing import Any

import duckdb
from jinja2 import Environment, StrictUndefined
import pytest

from planalign_orchestrator.config.export import _apply_hire_date_cutoff
from tests.helpers.dbt_jinja import require_number, require_optional_iso_date

pytestmark = [pytest.mark.fast, pytest.mark.config]

DBT = Path(__file__).resolve().parents[3] / "dbt"


class _CompilerError(RuntimeError):
    """Stand-in for dbt's ``exceptions.raise_compiler_error``."""


def _raise_compiler_error(message: str) -> None:
    raise _CompilerError(message)


def _dbt_env() -> Environment:
    return Environment(
        undefined=StrictUndefined,
        extensions=["jinja2.ext.do"],
    )


def _render_enrollment_eligibility(sql_body: str, **variables: Any) -> str:
    macro_src = (DBT / "macros/enrollment_eligibility.sql").read_text()
    return (
        _dbt_env()
        .from_string(macro_src + sql_body)
        .render(
            require_optional_iso_date=require_optional_iso_date,
            var=lambda name, default=None: variables.get(name, default),
            **{"return": lambda value: value},
        )
    )


def _render_plan_design_assignment(**variables: Any) -> str:
    model_src = (
        DBT / "models/intermediate/int_plan_design_assignment_accumulator.sql"
    ).read_text()
    return (
        _dbt_env()
        .from_string(model_src)
        .render(
            config=lambda **kwargs: "",
            ref=lambda name: name,
            is_incremental=lambda: False,
            this="int_plan_design_assignment_accumulator",
            require_optional_iso_date=require_optional_iso_date,
            exceptions=SimpleNamespace(raise_compiler_error=_raise_compiler_error),
            modules=SimpleNamespace(re=re),
            var=lambda name, default=None: variables.get(name, default),
        )
    )


def test_enrollment_cutoff_enforced_in_subsequent_years_and_rejects_bad_dates() -> None:
    sql = _render_enrollment_eligibility(
        """
        SELECT id, {{ is_eligible_for_auto_enrollment_scope('hire_date', 2026, "'new_hires_only'") }} AS eligible
        FROM (VALUES
          ('pre_cutoff_2026', DATE '2026-03-01'),
          ('on_cutoff_2026', DATE '2026-07-01'),
          ('post_cutoff_2026', DATE '2026-10-15'),
          ('prior_year', DATE '2025-12-01'),
          ('missing_date', NULL::DATE)
        ) t(id, hire_date)
        ORDER BY id
        """,
        start_year=2025,
        auto_enrollment_hire_date_cutoff="2026-07-01",
    )
    with duckdb.connect() as conn:
        rows = dict(conn.execute(sql).fetchall())
    assert rows == {
        "missing_date": False,
        "on_cutoff_2026": True,
        "post_cutoff_2026": True,
        "pre_cutoff_2026": False,
        "prior_year": False,
    }

    # Blank cutoff falls back to the engine default instead of rendering ''::DATE.
    blank_sql = _render_enrollment_eligibility(
        "{{ is_eligible_for_auto_enrollment_scope('hire_date', 2025, \"'all_eligible_employees'\") }}",
        start_year=2025,
        auto_enrollment_hire_date_cutoff="  ",
    )
    assert "2020-01-01" in blank_sql

    with pytest.raises(ValueError, match="auto_enrollment_hire_date_cutoff"):
        _render_enrollment_eligibility(
            "{{ is_eligible_for_auto_enrollment_scope('hire_date', 2025, \"'all_eligible_employees'\") }}",
            auto_enrollment_hire_date_cutoff="2026-02-30",
        )


def test_plan_design_assignment_dbt_enforces_iso_cutoffs_and_descending_order() -> None:
    with pytest.raises(_CompilerError, match="descending cutoff order"):
        _render_plan_design_assignment(
            simulation_year=2025,
            start_year=2025,
            plan_design_assignment={
                "default_plan_design_id": "legacy",
                "rules": [
                    {"cutoff": "2024-01-01", "plan_design_id": "mid"},
                    {"cutoff": "2026-01-01", "plan_design_id": "new"},
                ],
            },
        )

    with pytest.raises(_CompilerError, match="distinct cutoff dates"):
        _render_plan_design_assignment(
            simulation_year=2025,
            start_year=2025,
            plan_design_assignment={
                "default_plan_design_id": "legacy",
                "rules": [
                    {"cutoff": "2025-01-01", "plan_design_id": "a"},
                    {"cutoff": "2025-01-01", "plan_design_id": "b"},
                ],
            },
        )

    with pytest.raises(_CompilerError, match="must be an ISO date"):
        _render_plan_design_assignment(
            simulation_year=2025,
            start_year=2025,
            plan_design_assignment={
                "default_plan_design_id": "legacy",
                "rules": [{"cutoff": "", "plan_design_id": "new"}],
            },
        )

    with pytest.raises(ValueError, match="must be an ISO date"):
        _render_plan_design_assignment(
            simulation_year=2025,
            start_year=2025,
            plan_design_assignment={
                "default_plan_design_id": "legacy",
                "rules": [{"cutoff": "2025-02-29", "plan_design_id": "new"}],
            },
        )

    sql = _render_plan_design_assignment(
        simulation_year=2025,
        start_year=2025,
        plan_design_assignment={
            "default_plan_design_id": "legacy",
            "rules": [
                {"cutoff": "2026-01-01", "plan_design_id": "newest"},
                {"cutoff": "2024-01-01", "plan_design_id": "mid"},
            ],
        },
    )
    with duckdb.connect() as conn:
        conn.execute("""
            CREATE TABLE int_baseline_workforce (
              employee_id VARCHAR, employee_hire_date DATE, simulation_year INTEGER
            );
            CREATE TABLE int_hiring_events (
              employee_id VARCHAR, effective_date DATE, simulation_year INTEGER
            );
            INSERT INTO int_baseline_workforce VALUES
              ('e_old', DATE '2020-01-01', 2025),
              ('e_mid', DATE '2024-06-01', 2025),
              ('e_null', NULL, 2025);
            INSERT INTO int_hiring_events VALUES
              ('e_new', DATE '2026-02-01', 2025);
            """)
        assigned = {row[1]: row[2] for row in conn.execute(sql).fetchall()}
    assert assigned == {
        "e_old": "legacy",
        "e_mid": "mid",
        "e_null": "legacy",
        "e_new": "newest",
    }


def test_escalation_and_change_models_validate_cutoff_and_handle_blank() -> None:
    escalation_src = (
        DBT / "models/intermediate/events/int_deferral_rate_escalation_events.sql"
    ).read_text()
    change_src = (
        DBT / "models/intermediate/events/int_deferral_change_events.sql"
    ).read_text()
    macro_src = "\n".join(
        (DBT / "macros" / name).read_text()
        for name in (
            "reenrollment_sweep.sql",
            "utils/subsystem_seed.sql",
            "utils/stable_decimal.sql",
            "constants.sql",
            "self_directed_enrollment_rate.sql",
            "aip_initial_membership.sql",
            "easy_enroll.sql",
            "get_plan_design_parameters.sql",
            "irs_402g_limit_for_age.sql",
            "deferral_rate_macros.sql",
            "deferral_change.sql",
        )
    )

    def render_model(source: str, **variables: Any) -> str:
        return (
            _dbt_env()
            .from_string(macro_src + source)
            .render(
                config=lambda **kwargs: "",
                ref=lambda name: name,
                is_incremental=lambda: False,
                target={"schema": "main"},
                require_number=require_number,
                require_optional_iso_date=require_optional_iso_date,
                assign_age_band=lambda col: "'35-44'",
                assign_tenure_band=lambda col: "'0-4'",
                acquisitions_with_starting_participation=lambda: [],
                acquisition_cohort=lambda eid: "",
                var=lambda name, default=None: variables.get(name, default),
            )
        )

    for source in (escalation_src, change_src):
        # Blank string becomes unset (no ''::DATE SQL syntax failure).
        blank_sql = render_model(
            source,
            simulation_year=2025,
            deferral_escalation_hire_date_cutoff="   ",
        )
        assert "CAST('' AS DATE)" not in blank_sql
        assert "''::DATE" not in blank_sql

        with pytest.raises(ValueError, match="deferral_escalation_hire_date_cutoff"):
            render_model(
                source,
                simulation_year=2025,
                deferral_escalation_hire_date_cutoff="not-a-date",
            )


def test_apply_hire_date_cutoff_trims_whitespace() -> None:
    dbt_vars: dict[str, Any] = {}
    _apply_hire_date_cutoff(
        {"auto_enroll_hire_date_cutoff": f"  {date(2025, 1, 1).isoformat()}  "},
        dbt_vars,
        "auto_enroll_hire_date_cutoff",
        "auto_enrollment_hire_date_cutoff",
    )
    assert dbt_vars["auto_enrollment_hire_date_cutoff"] == "2025-01-01"
