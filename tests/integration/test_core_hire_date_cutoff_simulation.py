"""Isolated multi-year simulation tests for employer core hire-date cutoff (#1424).

Runs full 2025-2027 simulations against disposable DuckDB databases built from a
synthetic census, sharing runs across assertions to keep total wall time compact:

- ``baseline`` & ``cleared_null``: omitted key vs Studio null clearing an
  inherited cutoff (exact parity).
- ``cutoff_2013``: inclusive 2013-01-01 cutoff with flat + integrated core and
  an acquired group carrying prior-service credit.
- ``mid_year_cutoff``: 2026-07-01 cutoff inside the horizon with graded-by-service
  core, all new-hire/termination exceptions enabled, and acquisitions straddling
  the cutoff.
- ``after_horizon``: 2028-01-01 cutoff after 2027 with age-banded core (everyone
  receives $0 core, no crash, and a run warning is recorded).
- ``three_cohorts``: 2013-01-01 core cutoff combined with two-design
  ``plan_design_assignment`` (points-based legacy design + age-banded integrated
  new-hire design) yielding three cohorts.
- ``missing_hire_date``: active census rows with NULL hire date fail closed
  (reason ``missing_hire_date``, $0 core) and emit a run warning.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Iterator

import duckdb
import pandas as pd
import pytest
import yaml

from planalign_orchestrator import ConstructionSpec, build_orchestrator
from planalign_orchestrator.config import SimulationConfig, load_simulation_config
from tests.fixtures.invariant_simulation import (
    CONFIG_YAML,
    SHARED_DEV_DB,
    _database_environment,
    file_signature,
    load_census,
)

pytestmark = [pytest.mark.integration, pytest.mark.multi_year_invariants]

START_YEAR = 2025
END_YEAR = 2027
CUTOFF_2013 = date(2013, 1, 1)
MID_YEAR_CUTOFF = date(2026, 7, 1)
AFTER_HORIZON_CUTOFF = date(2028, 1, 1)

PRE_BOUNDARY_IDS = tuple(f"CORE_PRE_{i:02d}" for i in range(1, 7))
ON_BOUNDARY_IDS = tuple(f"CORE_ON_{i:02d}" for i in range(1, 7))
MISSING_HIRE_IDS = ("CORE_NULL_01", "CORE_NULL_02")


@dataclass(frozen=True)
class RunOutcome:
    """Isolated simulation result plus recorded observability warnings."""

    database: Path
    warnings: tuple[str, ...]


def _boundary_row(
    employee_id: str,
    ssn_suffix: int,
    birth_year: int,
    hire_date: date | None,
    comp: float,
) -> dict[str, Any]:
    return {
        "employee_id": employee_id,
        "employee_ssn": f"999-88-{ssn_suffix:04d}",
        "employee_birth_date": date(birth_year, 4, 15),
        "employee_hire_date": hire_date,
        "employee_termination_date": pd.NaT,
        "employee_gross_compensation": comp,
        "employee_capped_compensation": min(comp, 345_000.0),
        "active": True,
        "employee_deferral_rate": 0.06,
        "employee_contribution": round(comp * 0.06, 2),
        "pre_tax_contribution": round(comp * 0.06, 2),
        "roth_contribution": 0.0,
        "after_tax_contribution": 0.0,
        "employer_core_contribution": round(comp * 0.03, 2),
        "employer_match_contribution": round(comp * 0.04, 2),
        "eligibility_entry_date": hire_date if hire_date is not None else pd.NaT,
        "scheduled_hours_per_week": 40.0,
        "auto_escalation_opt_out": False,
        "eligibility_override": pd.NA,
    }


def _write_census_parquet(
    frame: pd.DataFrame, csv_path: Path, parquet_path: Path
) -> Path:
    frame.to_csv(csv_path, index=False)
    with duckdb.connect() as conn:
        conn.read_csv(str(csv_path)).write_parquet(str(parquet_path))
    return parquet_path


def _build_synthetic_census(root: Path, *, include_null_hire: bool = False) -> Path:
    frame = load_census()
    extras: list[dict[str, Any]] = []
    # Two high earners ($260k > SS wage base) per boundary cohort exercise SS integration.
    for idx, emp_id in enumerate(PRE_BOUNDARY_IDS):
        comp = 260_000.0 if idx < 2 else 95_000.0 + idx * 5_000.0
        extras.append(
            _boundary_row(emp_id, 100 + idx, 1972 + idx * 3, date(2012, 12, 31), comp)
        )
    for idx, emp_id in enumerate(ON_BOUNDARY_IDS):
        comp = 260_000.0 if idx < 2 else 95_000.0 + idx * 5_000.0
        extras.append(
            _boundary_row(emp_id, 200 + idx, 1972 + idx * 3, date(2013, 1, 1), comp)
        )
    if include_null_hire:
        for idx, emp_id in enumerate(MISSING_HIRE_IDS):
            extras.append(
                _boundary_row(emp_id, 300 + idx, 1980 + idx * 4, None, 110_000.0)
            )
    combined = pd.concat([frame, pd.DataFrame(extras)], ignore_index=True)
    stem = "missing_hire_census" if include_null_hire else "cutoff_census"
    return _write_census_parquet(
        combined, root / f"{stem}.csv", root / f"{stem}.parquet"
    )


def _base_config_dict(census_parquet: Path, scenario_id: str) -> dict[str, Any]:
    raw = yaml.safe_load(CONFIG_YAML.read_text())
    raw["scenario_id"] = scenario_id
    raw["plan_design_id"] = "default_design"
    raw["setup"]["census_parquet_path"] = str(census_parquet)
    raw["simulation"]["start_year"] = START_YEAR
    raw["simulation"]["end_year"] = END_YEAR
    raw["dc_plan"] = {
        "match_template": "tiered",
        "match_tiers": [
            {"employee_min": 0.00, "employee_max": 0.03, "match_rate": 1.00},
            {"employee_min": 0.03, "employee_max": 0.05, "match_rate": 0.50},
        ],
        "match_cap_percent": 0.04,
    }
    raw["employer_match"] = {
        "apply_eligibility": True,
        "eligibility": {
            "minimum_tenure_years": 0,
            "require_active_at_year_end": True,
            "minimum_hours_annual": 1000,
            "allow_new_hires": True,
            "allow_terminated_new_hires": False,
            "allow_experienced_terminations": False,
        },
    }
    raw["employer_core_contribution"] = {
        "enabled": True,
        "status": "flat",
        "contribution_rate": 0.03,
        "eligibility": {
            "minimum_tenure_years": 0,
            "require_active_at_year_end": True,
            "minimum_hours_annual": 1000,
            "allow_new_hires": True,
            "allow_terminated_new_hires": False,
            "allow_experienced_terminations": False,
        },
    }
    return raw


def _run_simulation(
    raw: dict[str, Any],
    run_dir: Path,
    *,
    start_year: int = START_YEAR,
    end_year: int = END_YEAR,
) -> RunOutcome:
    run_dir.mkdir(parents=True, exist_ok=True)
    config_path = run_dir / "config.yaml"
    config_path.write_text(yaml.safe_dump(raw, sort_keys=False))
    config: SimulationConfig = load_simulation_config(config_path, env_overrides=False)
    database = run_dir / "sim.duckdb"
    with _database_environment(database):
        orchestrator = build_orchestrator(
            ConstructionSpec(
                config=config,
                database=database,
                dbt_artifacts_dir=run_dir / "dbt",
                threads=1,
                entry_point="invariant_test",
                validation_mode=True,
            )
        ).orchestrator
        orchestrator.execute_multi_year_simulation(
            start_year=start_year,
            end_year=end_year,
        )
        warnings = (
            tuple(
                issue.message
                for issue in orchestrator.observability.run_summary.warnings
            )
            if orchestrator.observability is not None
            else ()
        )
    return RunOutcome(database=database, warnings=warnings)


def _rows(database: Path, sql: str) -> list[tuple[Any, ...]]:
    with duckdb.connect(str(database), read_only=True) as conn:
        return conn.execute(sql).fetchall()


def _three_cohorts_config(census_parquet: Path) -> dict[str, Any]:
    raw = _base_config_dict(census_parquet, "core_cutoff_three_cohorts")
    raw["employer_core_contribution"]["eligibility"]["hired_on_or_after"] = "2013-01-01"
    raw["employer_core_contribution"]["eligibility"]["minimum_hours_annual"] = 0
    raw["plan_design_assignment"] = {
        "default_plan_design_id": "legacy_design",
        "rules": [
            {
                "type": "hire_date_cutoff",
                "cutoff": "2026-01-01",
                "plan_design_id": "new_hire_design",
            }
        ],
    }
    raw["plan_design_parameters"] = {
        "legacy_design": {
            "match": {
                "family": "deferral_based",
                "match_template": "tiered",
                "cap_percent": 0.04,
                "tiers": [
                    {"employee_min": 0.00, "employee_max": 0.03, "match_rate": 1.00},
                    {"employee_min": 0.03, "employee_max": 0.05, "match_rate": 0.50},
                ],
            },
            "employer_core": {
                "family": "points_based",
                "contribution_rate": 0.02,
                "points_schedule": [
                    {"min_points": 0, "max_points": 45, "rate": 2.0},
                    {"min_points": 45, "max_points": None, "rate": 4.0},
                ],
                "integration_enabled": False,
            },
            "auto_enrollment": {
                "default_deferral_rate": 0.04,
                "window_days": 45,
                "scope": "all_eligible_employees",
            },
            "deferral_escalation": {"increment": 0.01, "cap": 0.06},
            "eligibility": {"waiting_period_days": 0},
        },
        "new_hire_design": {
            "match": {
                "family": "deferral_based",
                "match_template": "simple",
                "cap_percent": 0.03,
                "tiers": [
                    {"employee_min": 0.00, "employee_max": 0.06, "match_rate": 0.50},
                ],
            },
            "employer_core": {
                "family": "age_banded",
                "contribution_rate": 0.03,
                "age_schedule": [
                    {"min_age": 0, "max_age": 40, "rate": 3.0},
                    {"min_age": 40, "max_age": None, "rate": 5.0},
                ],
                "integration_enabled": True,
                "integration_level_mode": "ss_wage_base",
                "integration_disparity_rate": 0.02,
            },
            "auto_enrollment": {
                "default_deferral_rate": 0.04,
                "window_days": 45,
                "scope": "all_eligible_employees",
            },
            "deferral_escalation": {"increment": 0.01, "cap": 0.06},
            "eligibility": {"waiting_period_days": 0},
        },
    }
    return raw


@pytest.fixture(scope="module")
def sim_runs(
    tmp_path_factory: pytest.TempPathFactory,
    shared_dev_database_guard: tuple[int, str] | None,
) -> Iterator[dict[str, RunOutcome]]:
    """Build each scenario once in its own isolated database."""
    root = tmp_path_factory.mktemp("core-hire-date-cutoff")
    census = _build_synthetic_census(root, include_null_hire=False)
    null_hire_census = _build_synthetic_census(root, include_null_hire=True)

    runs: dict[str, RunOutcome] = {}

    # 1. Baseline with hired_on_or_after omitted.
    baseline_cfg = _base_config_dict(census, "core_cutoff_baseline")
    runs["baseline"] = _run_simulation(baseline_cfg, root / "baseline")

    # 2. Same scenario where Studio null clears an inherited YAML cutoff.
    cleared_cfg = _base_config_dict(census, "core_cutoff_baseline")
    cleared_cfg["employer_core_contribution"]["eligibility"][
        "hired_on_or_after"
    ] = "2013-01-01"
    cleared_cfg["dc_plan"]["core_hired_on_or_after"] = None
    runs["cleared_null"] = _run_simulation(cleared_cfg, root / "cleared_null")

    # 3. 2013-01-01 cutoff with flat + SS integrated core and prior-service acquisition.
    cutoff_2013_cfg = _base_config_dict(census, "core_cutoff_2013")
    cutoff_2013_cfg["employer_core_contribution"]["eligibility"][
        "hired_on_or_after"
    ] = "2013-01-01"
    cutoff_2013_cfg["employer_core_contribution"]["integration"] = {
        "enabled": True,
        "level_mode": "ss_wage_base",
        "disparity_rate": 0.02,
    }
    cutoff_2013_cfg["workforce"]["acquisitions"] = [
        {
            "id": "acq-prior",
            "headcount": 15,
            "effective_date": date(2026, 7, 1),
            "service_credit": "prior_service",
            "average_service": 15,
            "join_year_hours_credit": "full_year",
        }
    ]
    runs["cutoff_2013"] = _run_simulation(cutoff_2013_cfg, root / "cutoff_2013")

    # 4. Mid-year 2026-07-01 cutoff with graded-by-service core & all exceptions enabled.
    mid_year_cfg = _base_config_dict(census, "core_cutoff_mid_year")
    mid_year_cfg["employer_core_contribution"] = {
        "enabled": True,
        "status": "graded_by_service",
        "contribution_rate": 0.01,
        "graded_schedule": [
            {"service_years_min": 0, "service_years_max": 3, "contribution_rate": 0.02},
            {
                "service_years_min": 3,
                "service_years_max": None,
                "contribution_rate": 0.04,
            },
        ],
        "eligibility": {
            "minimum_tenure_years": 0,
            "require_active_at_year_end": False,
            "minimum_hours_annual": 0,
            "allow_new_hires": True,
            "allow_terminated_new_hires": True,
            "allow_experienced_terminations": True,
            "hired_on_or_after": "2026-07-01",
        },
    }
    mid_year_cfg["workforce"]["acquisitions"] = [
        {
            "id": "acq-before",
            "headcount": 10,
            "effective_date": date(2026, 6, 1),
            "service_credit": "prior_service",
            "join_year_hours_credit": "full_year",
        },
        {
            "id": "acq-on",
            "headcount": 10,
            "effective_date": date(2026, 7, 1),
            "service_credit": "prior_service",
            "join_year_hours_credit": "full_year",
        },
    ]
    runs["mid_year"] = _run_simulation(mid_year_cfg, root / "mid_year")

    # 5. Cutoff after the simulated horizon with age-banded core.
    after_cfg = _base_config_dict(census, "core_cutoff_after_horizon")
    after_cfg["employer_core_contribution"] = {
        "enabled": True,
        "status": "age_banded",
        "contribution_rate": 0.03,
        "age_schedule": [
            {"min_age": 0, "max_age": 40, "contribution_rate": 0.03},
            {"min_age": 40, "max_age": None, "contribution_rate": 0.05},
        ],
        "eligibility": {
            "minimum_tenure_years": 0,
            "require_active_at_year_end": True,
            "minimum_hours_annual": 1000,
            "allow_new_hires": True,
            "hired_on_or_after": "2028-01-01",
        },
    }
    runs["after_horizon"] = _run_simulation(after_cfg, root / "after_horizon")

    # 6. Three cohorts: 2013-01-01 core cutoff + 2026-01-01 plan_design_assignment.
    runs["three_cohorts"] = _run_simulation(
        _three_cohorts_config(census), root / "three_cohorts"
    )

    # 7. Missing hire date in census (enforce_contracts=false) fails closed and warns.
    null_cfg = _base_config_dict(null_hire_census, "core_cutoff_missing_hire")
    null_cfg["setup"]["enforce_contracts"] = False
    null_cfg["employer_core_contribution"]["eligibility"][
        "hired_on_or_after"
    ] = "2013-01-01"
    runs["missing_hire"] = _run_simulation(
        null_cfg, root / "missing_hire", start_year=2025, end_year=2025
    )

    yield runs
    assert (
        file_signature(SHARED_DEV_DB) == shared_dev_database_guard
    ), f"simulation modified the shared dev database {SHARED_DEV_DB}"


# ---------------------------------------------------------------------------
# (a) 2013-01-01 cutoff, integration, boundary hires, simulated hires, acquired
# ---------------------------------------------------------------------------


def test_cutoff_2013_excludes_2012_12_31_and_keeps_match_every_year(
    sim_runs: dict[str, RunOutcome],
) -> None:
    db = sim_runs["cutoff_2013"].database
    ids_sql = ", ".join(f"'{emp_id}'" for emp_id in PRE_BOUNDARY_IDS)
    rows = _rows(
        db,
        f"""
        SELECT s.employee_id, s.simulation_year, s.employment_status,
               s.eligible_for_core, e.core_eligibility_reason,
               s.employer_core_amount, c.base_core_amount, c.disparity_core_amount,
               s.employer_match_amount
        FROM fct_workforce_snapshot s
        JOIN int_employer_eligibility e
          ON e.employee_id = s.employee_id AND e.simulation_year = s.simulation_year
        JOIN int_employer_core_contributions c
          ON c.employee_id = s.employee_id AND c.simulation_year = s.simulation_year
        WHERE s.employee_id IN ({ids_sql})
        ORDER BY s.simulation_year, s.employee_id
        """,
    )
    active_years = {row[1] for row in rows if row[2] == "active"}
    assert active_years == {2025, 2026, 2027}
    for (
        emp_id,
        year,
        status,
        eligible_core,
        reason,
        core_amt,
        base_amt,
        disp_amt,
        match_amt,
    ) in rows:
        assert eligible_core is False, (emp_id, year)
        assert reason == "hired_before_cutoff", (emp_id, year, reason)
        assert float(core_amt) == 0.0, (emp_id, year)
        assert float(base_amt) == 0.0, (emp_id, year)
        assert float(disp_amt) == 0.0, (emp_id, year)
        if status == "active":
            assert float(match_amt) > 0.0, (emp_id, year)


def test_cutoff_2013_includes_2013_01_01_simulated_hires_and_integrated_disparity(
    sim_runs: dict[str, RunOutcome],
) -> None:
    db = sim_runs["cutoff_2013"].database
    ids_sql = ", ".join(f"'{emp_id}'" for emp_id in ON_BOUNDARY_IDS)
    on_rows = _rows(
        db,
        f"""
        SELECT s.employee_id, s.simulation_year, s.employment_status,
               s.eligible_for_core, e.core_eligibility_reason,
               s.employer_core_amount, c.disparity_core_amount
        FROM fct_workforce_snapshot s
        JOIN int_employer_eligibility e
          ON e.employee_id = s.employee_id AND e.simulation_year = s.simulation_year
        JOIN int_employer_core_contributions c
          ON c.employee_id = s.employee_id AND c.simulation_year = s.simulation_year
        WHERE s.employee_id IN ({ids_sql}) AND s.employment_status = 'active'
        """,
    )
    assert {row[1] for row in on_rows} == {2025, 2026, 2027}
    for emp_id, year, _, eligible_core, reason, core_amt, _ in on_rows:
        assert eligible_core is True, (emp_id, year)
        assert reason == "eligible", (emp_id, year)
        assert float(core_amt) > 0.0, (emp_id, year)
    # High earners on 2013-01-01 still get Social Security integration disparity.
    assert any(float(row[6]) > 0.0 for row in on_rows)

    # Simulated hires in 2025-2027 meeting hours/EOY rules receive core.
    sim_hires = _rows(
        db,
        """
        SELECT s.simulation_year, COUNT(*)
        FROM fct_workforce_snapshot s
        WHERE CAST(s.employee_hire_date AS DATE) >= DATE '2025-01-01'
          AND s.acquisition_id IS NULL
          AND s.eligible_for_core = TRUE
          AND s.employer_core_amount > 0
        GROUP BY s.simulation_year
        """,
    )
    assert {row[0] for row in sim_hires} == {2025, 2026, 2027}


def test_cutoff_2013_acquired_group_uses_acquisition_date_not_credited_service(
    sim_runs: dict[str, RunOutcome],
) -> None:
    db = sim_runs["cutoff_2013"].database
    rows = _rows(
        db,
        """
        SELECT s.simulation_year, CAST(s.employee_hire_date AS DATE),
               s.current_tenure, s.eligible_for_core,
               e.core_eligibility_reason, s.employer_core_amount
        FROM fct_workforce_snapshot s
        JOIN int_employer_eligibility e
          ON e.employee_id = s.employee_id AND e.simulation_year = s.simulation_year
        WHERE s.acquisition_id = 'acq-prior' AND s.employment_status = 'active'
        """,
    )
    assert rows
    assert {row[0] for row in rows} == {2026, 2027}
    assert any(row[2] >= 14 for row in rows), "prior-service credit not exercised"
    for year, hire_date, _, eligible_core, reason, core_amt in rows:
        assert hire_date == date(2026, 7, 1)
        assert eligible_core is True, year
        assert reason == "eligible", year
        assert float(core_amt) > 0.0, year


def test_cutoff_2013_snapshot_and_cutoff_invariant_hold_for_all_rows(
    sim_runs: dict[str, RunOutcome],
) -> None:
    db = sim_runs["cutoff_2013"].database
    violations = _rows(
        db,
        """
        SELECT s.employee_id, s.simulation_year
        FROM fct_workforce_snapshot s
        WHERE (
            s.employee_hire_date IS NULL
            OR CAST(s.employee_hire_date AS DATE) < DATE '2013-01-01'
        )
          AND (s.eligible_for_core OR COALESCE(s.employer_core_amount, 0) > 0)
        """,
    )
    assert violations == []

    mismatches = _rows(
        db,
        """
        SELECT s.employee_id, s.simulation_year
        FROM fct_workforce_snapshot s
        JOIN int_employer_eligibility e
          ON e.employee_id = s.employee_id AND e.simulation_year = s.simulation_year
        WHERE s.eligible_for_core != e.eligible_for_core
           OR (e.eligible_for_core AND e.core_eligibility_reason != 'eligible')
           OR (NOT e.eligible_for_core AND e.core_eligibility_reason = 'eligible')
        """,
    )
    assert mismatches == []


# ---------------------------------------------------------------------------
# (b) Mid-year cutoff inside horizon + exceptions cannot bypass cutoff
# ---------------------------------------------------------------------------


def test_mid_year_cutoff_blocks_exceptions_and_splits_2026_hires(
    sim_runs: dict[str, RunOutcome],
) -> None:
    db = sim_runs["mid_year"].database
    rows = _rows(
        db,
        """
        SELECT s.employee_id, s.simulation_year, CAST(s.employee_hire_date AS DATE),
               s.employment_status, s.acquisition_id,
               s.eligible_for_core, e.core_eligibility_reason, s.employer_core_amount
        FROM fct_workforce_snapshot s
        JOIN int_employer_eligibility e
          ON e.employee_id = s.employee_id AND e.simulation_year = s.simulation_year
        """,
    )
    assert rows
    before_rows = [r for r in rows if r[2] < MID_YEAR_CUTOFF]
    on_or_after_rows = [r for r in rows if r[2] >= MID_YEAR_CUTOFF]
    assert before_rows and on_or_after_rows

    # Every pre-cutoff row (including 2025/H1-2026 hires & terminated exceptions) gets $0.
    for (
        emp_id,
        year,
        hire_date,
        status,
        _,
        eligible_core,
        reason,
        core_amt,
    ) in before_rows:
        assert eligible_core is False, (emp_id, year, hire_date, status)
        assert reason == "hired_before_cutoff", (emp_id, year, reason)
        assert float(core_amt) == 0.0, (emp_id, year)

    # Confirm 2025 and H1-2026 simulated hires and terminated exceptions were exercised.
    assert any(
        r[2].year == 2026 and r[2] < MID_YEAR_CUTOFF and r[4] is None
        for r in before_rows
    )
    assert any(r[3] == "terminated" for r in before_rows)

    # Every row hired on/after 2026-07-01 (active or terminated, since all exceptions
    # are on and min hours = 0) is eligible for graded core.
    assert any(r[1] == 2026 and r[4] is None for r in on_or_after_rows)
    assert any(r[1] == 2027 and r[4] is None for r in on_or_after_rows)
    for (
        emp_id,
        year,
        hire_date,
        _,
        _,
        eligible_core,
        reason,
        core_amt,
    ) in on_or_after_rows:
        assert eligible_core is True, (emp_id, year, hire_date)
        assert reason == "eligible", (emp_id, year)
        assert float(core_amt) > 0.0, (emp_id, year)

    # Acquisitions straddling 2026-07-01 follow acquisition date despite prior_service.
    acq_before = [r for r in rows if r[4] == "acq-before"]
    acq_on = [r for r in rows if r[4] == "acq-on"]
    assert acq_before and all(r[5] is False and float(r[7]) == 0.0 for r in acq_before)
    assert acq_on and all(r[5] is True and float(r[7]) > 0.0 for r in acq_on)


# ---------------------------------------------------------------------------
# (c) Cutoff after horizon: $0 core, no crash, warning surfaced
# ---------------------------------------------------------------------------


def test_cutoff_after_horizon_gives_zero_core_without_crash_and_warns(
    sim_runs: dict[str, RunOutcome],
) -> None:
    outcome = sim_runs["after_horizon"]
    summary = _rows(
        outcome.database,
        """
        SELECT COUNT(*),
               SUM(CASE WHEN s.eligible_for_core THEN 1 ELSE 0 END),
               SUM(CASE WHEN e.core_eligibility_reason != 'hired_before_cutoff' THEN 1 ELSE 0 END),
               COALESCE(SUM(s.employer_core_amount), 0),
               COALESCE(SUM(s.employer_match_amount), 0)
        FROM fct_workforce_snapshot s
        JOIN int_employer_eligibility e
          ON e.employee_id = s.employee_id AND e.simulation_year = s.simulation_year
        """,
    )[0]
    total_rows, eligible_count, non_cutoff_reasons, total_core, total_match = summary
    assert total_rows > 0
    assert eligible_count == 0
    assert non_cutoff_reasons == 0
    assert float(total_core) == 0.0
    assert float(total_match) > 0.0
    assert any(
        "2028-01-01" in msg and "2027" in msg for msg in outcome.warnings
    ), outcome.warnings


# ---------------------------------------------------------------------------
# (d) Combined with plan_design_assignment (three cohorts)
# ---------------------------------------------------------------------------


def test_three_cohorts_with_plan_design_assignment(
    sim_runs: dict[str, RunOutcome],
) -> None:
    db = sim_runs["three_cohorts"].database
    rows = _rows(
        db,
        """
        SELECT s.employee_id, s.simulation_year, CAST(s.employee_hire_date AS DATE),
               s.plan_design_id, s.eligible_for_core, e.core_eligibility_reason,
               s.employer_core_amount, s.employer_match_amount,
               CAST(c.core_contribution_rate AS DOUBLE)
        FROM fct_workforce_snapshot s
        JOIN int_employer_eligibility e
          ON e.employee_id = s.employee_id AND e.simulation_year = s.simulation_year
        JOIN int_employer_core_contributions c
          ON c.employee_id = s.employee_id AND c.simulation_year = s.simulation_year
        WHERE s.employment_status = 'active'
        """,
    )
    cohort_1 = [r for r in rows if r[2] < date(2013, 1, 1)]
    cohort_2 = [r for r in rows if date(2013, 1, 1) <= r[2] < date(2026, 1, 1)]
    cohort_3 = [r for r in rows if r[2] >= date(2026, 1, 1)]

    assert cohort_1 and cohort_2 and cohort_3

    # Cohort 1: legacy design, excluded from core, keeps match.
    for row in cohort_1:
        assert row[3] == "legacy_design"
        assert row[4] is False
        assert row[5] == "hired_before_cutoff"
        assert float(row[6]) == 0.0
    assert any(float(row[7]) > 0.0 for row in cohort_1)

    # Cohort 2: legacy design, eligible for points-based core (2% or 4%).
    for row in cohort_2:
        assert row[3] == "legacy_design"
        assert row[4] is True
        assert row[5] == "eligible"
        assert float(row[6]) > 0.0
        assert row[8] in (pytest.approx(0.02), pytest.approx(0.04))

    # Cohort 3: new-hire design, eligible for age-banded core (3% or 5%).
    for row in cohort_3:
        assert row[3] == "new_hire_design"
        assert row[4] is True
        assert row[5] == "eligible"
        assert float(row[6]) > 0.0
        assert row[8] in (pytest.approx(0.03), pytest.approx(0.05))


# ---------------------------------------------------------------------------
# (e) Omitted key parity & missing hire date fails closed with warning
# ---------------------------------------------------------------------------


def test_omitted_and_cleared_null_produce_identical_snapshot_results(
    sim_runs: dict[str, RunOutcome],
) -> None:
    query = """
        SELECT employee_id, simulation_year, plan_design_id, employment_status,
               eligible_for_core, employer_core_amount, employer_match_amount,
               total_employer_contributions, current_deferral_rate,
               prorated_annual_contributions
        FROM fct_workforce_snapshot
        ORDER BY employee_id, simulation_year
    """
    baseline = _rows(sim_runs["baseline"].database, query)
    cleared = _rows(sim_runs["cleared_null"].database, query)
    assert len(baseline) == len(cleared) > 0
    assert baseline == cleared
    # Verify pre-2013 active employees ARE core-eligible when cutoff is unset.
    ids_sql = ", ".join(f"'{emp_id}'" for emp_id in PRE_BOUNDARY_IDS)
    pre_rows = _rows(
        sim_runs["baseline"].database,
        f"""
        SELECT eligible_for_core, employer_core_amount
        FROM fct_workforce_snapshot
        WHERE employee_id IN ({ids_sql}) AND employment_status = 'active'
        """,
    )
    assert pre_rows and all(r[0] is True and float(r[1]) > 0.0 for r in pre_rows)


def test_missing_hire_date_fails_closed_and_warns(
    sim_runs: dict[str, RunOutcome],
) -> None:
    outcome = sim_runs["missing_hire"]
    ids_sql = ", ".join(f"'{emp_id}'" for emp_id in MISSING_HIRE_IDS)
    rows = _rows(
        outcome.database,
        f"""
        SELECT s.employee_id, s.employee_hire_date, s.eligible_for_core,
               e.core_eligibility_reason, s.employer_core_amount
        FROM fct_workforce_snapshot s
        JOIN int_employer_eligibility e
          ON e.employee_id = s.employee_id AND e.simulation_year = s.simulation_year
        WHERE s.employee_id IN ({ids_sql})
        ORDER BY s.employee_id
        """,
    )
    assert len(rows) == len(MISSING_HIRE_IDS)
    for emp_id, hire_date, eligible_core, reason, core_amt in rows:
        assert hire_date is None, emp_id
        assert eligible_core is False, emp_id
        assert reason == "missing_hire_date", (emp_id, reason)
        assert float(core_amt) == 0.0, emp_id

    assert any(
        "2 active employee(s)" in msg and "missing_hire_date" in msg
        for msg in outcome.warnings
    ), outcome.warnings
