"""Isolated multi-year simulation tests for employer match hire-date cutoff (#1425).

Runs five 2025-2027 simulations against disposable DuckDB databases built from a
synthetic census, sharing runs across assertions to stay well within CI limits:

1. ``baseline``: omitted key, match response (100% up/down) and match magnet
   (100% snap, no AE, no spread) enabled so pre-cutoff employees measurably
   respond to the match when no cutoff is set.
2. ``cleared_null``: identical to ``baseline`` except an inherited YAML cutoff
   is cleared by ``dc_plan.match_hired_on_or_after: null`` (exact parity).
3. ``cutoff_2013``: identical to ``baseline`` with ``2013-01-01`` match cutoff
   — verifies $0 match every year for pre-cutoff hires, deferrals and core
   unaffected, positive match for boundary/simulated hires, zero match-response
   events for pre-cutoff hires, and match-magnet ceiling 0 / no snap to cap.
4. ``legacy_and_both_dates``: ``apply_eligibility: false`` with match cutoff
   ``2013-01-01`` AND independent core cutoff ``2018-01-01`` (exercises legacy
   mode enforcement and three benefit cohorts across the two independent dates).
5. ``multi_design_non_deferral``: ``2013-01-01`` match cutoff with
   ``plan_design_assignment`` across ``graded_by_service``, ``points_based``,
   and ``tenure_graded`` match families.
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
CORE_CUTOFF_2018 = date(2018, 1, 1)

PRE_ENROLLED_LOW_IDS = tuple(f"M_PRE_LOW_{i:02d}" for i in range(1, 9))
PRE_ENROLLED_HIGH_IDS = tuple(f"M_PRE_HI_{i:02d}" for i in range(1, 7))
ON_ENROLLED_LOW_IDS = tuple(f"M_ON_LOW_{i:02d}" for i in range(1, 9))
ON_ENROLLED_HIGH_IDS = tuple(f"M_ON_HI_{i:02d}" for i in range(1, 7))
MID_2015_IDS = tuple(f"M_MID15_{i:02d}" for i in range(1, 7))
POST_2018_IDS = tuple(f"M_POST18_{i:02d}" for i in range(1, 7))
PRE_UNENROLLED_MAGNET_IDS = tuple(f"M_PRE_UN_{i:02d}" for i in range(1, 21))
ON_UNENROLLED_MAGNET_IDS = tuple(f"M_ON_UN_{i:02d}" for i in range(1, 21))


@dataclass(frozen=True)
class RunOutcome:
    """Isolated simulation result plus recorded observability warnings."""

    database: Path
    warnings: tuple[str, ...]


def _synthetic_row(
    employee_id: str,
    ssn_suffix: int,
    birth_year: int,
    hire_date: date,
    comp: float,
    deferral_rate: float,
) -> dict[str, Any]:
    contrib = round(comp * deferral_rate, 2)
    return {
        "employee_id": employee_id,
        "employee_ssn": f"999-77-{ssn_suffix:04d}",
        "employee_birth_date": date(birth_year, 5, 10),
        "employee_hire_date": hire_date,
        "employee_termination_date": pd.NaT,
        "employee_gross_compensation": comp,
        "employee_capped_compensation": min(comp, 345_000.0),
        "active": True,
        "employee_deferral_rate": deferral_rate,
        "employee_contribution": contrib,
        "pre_tax_contribution": contrib,
        "roth_contribution": 0.0,
        "after_tax_contribution": 0.0,
        "employer_core_contribution": round(comp * 0.03, 2),
        "employer_match_contribution": round(comp * min(deferral_rate, 0.04), 2),
        "eligibility_entry_date": hire_date,
        "scheduled_hours_per_week": 40.0,
        "auto_escalation_opt_out": False,
        "eligibility_override": pd.NA,
    }


def _build_synthetic_census(root: Path) -> Path:
    frame = load_census()
    extras: list[dict[str, Any]] = []
    # Enrolled boundary cohorts with low (2%) and high (9%) deferral rates to
    # exercise upward and downward match-response events against the 5% cap.
    for idx, emp_id in enumerate(PRE_ENROLLED_LOW_IDS):
        extras.append(
            _synthetic_row(
                emp_id, 100 + idx, 1978 + idx, date(2012, 12, 31), 85_000.0, 0.02
            )
        )
    for idx, emp_id in enumerate(PRE_ENROLLED_HIGH_IDS):
        extras.append(
            _synthetic_row(
                emp_id, 150 + idx, 1975 + idx, date(2012, 12, 31), 95_000.0, 0.09
            )
        )
    for idx, emp_id in enumerate(ON_ENROLLED_LOW_IDS):
        extras.append(
            _synthetic_row(
                emp_id, 200 + idx, 1978 + idx, date(2013, 1, 1), 85_000.0, 0.02
            )
        )
    for idx, emp_id in enumerate(ON_ENROLLED_HIGH_IDS):
        extras.append(
            _synthetic_row(
                emp_id, 250 + idx, 1975 + idx, date(2013, 1, 1), 95_000.0, 0.09
            )
        )
    # Between match cutoff (2013) and core cutoff (2018), and on/after 2018.
    for idx, emp_id in enumerate(MID_2015_IDS):
        extras.append(
            _synthetic_row(
                emp_id, 300 + idx, 1982 + idx, date(2015, 6, 1), 90_000.0, 0.06
            )
        )
    for idx, emp_id in enumerate(POST_2018_IDS):
        extras.append(
            _synthetic_row(
                emp_id, 350 + idx, 1986 + idx, date(2018, 1, 1), 90_000.0, 0.06
            )
        )
    # Unenrolled low-income employees (hired at age 18; age 30 = young/3% in 2025,
    # age 31-32 = mid_career/4% in 2026-2027 — both strictly below the 5% match
    # ceiling, comp $40k stays in the <$50k low-income band all 3 years) so
    # match_magnet_probability=1.0 pulls them to 5% when eligible.
    for idx, emp_id in enumerate(PRE_UNENROLLED_MAGNET_IDS):
        extras.append(
            _synthetic_row(emp_id, 400 + idx, 1994, date(2012, 12, 31), 40_000.0, 0.0)
        )
    for idx, emp_id in enumerate(ON_UNENROLLED_MAGNET_IDS):
        extras.append(
            _synthetic_row(emp_id, 500 + idx, 1994, date(2013, 1, 1), 40_000.0, 0.0)
        )
    combined = pd.concat([frame, pd.DataFrame(extras)], ignore_index=True)
    csv_path = root / "match_cutoff_census.csv"
    parquet_path = root / "match_cutoff_census.parquet"
    combined.to_csv(csv_path, index=False)
    with duckdb.connect() as conn:
        conn.read_csv(str(csv_path)).write_parquet(str(parquet_path))
    return parquet_path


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
        "deferral_spread_max_lift": 0,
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
    # Deterministic match-response and voluntary match-magnet settings so (e)
    # cleanly proves pre-cutoff employees would have responded without the fix.
    raw["enrollment"]["auto_enrollment"]["enabled"] = False
    raw["enrollment"]["auto_enrollment"]["deferral_spread_max_lift"] = 0
    raw["enrollment"]["match_magnet"] = {
        "enabled": True,
        "snap_probability": 1.0,
        "downward_enabled": True,
        "max_deferral_rate": 0.15,
    }
    raw["easy_enroll"] = {"enabled": False}
    raw["deferral_match_response"] = {
        "enabled": True,
        "upward_participation_rate": 1.0,
        "upward_maximize_rate": 1.0,
        "upward_partial_increase_rate": 0.0,
        "upward_partial_increase_factor": 0.50,
        "downward_enabled": True,
        "downward_participation_rate": 1.0,
        "downward_reduce_to_max_rate": 1.0,
        "downward_partial_decrease_rate": 0.0,
        "downward_partial_decrease_factor": 0.50,
    }
    return raw


def _multi_design_non_deferral_config(census_parquet: Path) -> dict[str, Any]:
    raw = _base_config_dict(census_parquet, "match_cutoff_multi_design")
    raw["employer_match"]["eligibility"]["hired_on_or_after"] = "2013-01-01"
    raw["employer_match"]["eligibility"]["minimum_hours_annual"] = 0
    raw["enrollment"]["auto_enrollment"]["enabled"] = True
    # Rules evaluate in order (first match wins): >=2026 -> tenure_graded,
    # >=2018 -> points_based, else (<2018) -> graded_by_service.
    raw["plan_design_assignment"] = {
        "default_plan_design_id": "legacy_graded",
        "rules": [
            {
                "type": "hire_date_cutoff",
                "cutoff": "2026-01-01",
                "plan_design_id": "new_tenure_graded",
            },
            {
                "type": "hire_date_cutoff",
                "cutoff": "2018-01-01",
                "plan_design_id": "mid_points",
            },
        ],
    }
    shared_core = {
        "family": "flat",
        "contribution_rate": 0.03,
        "integration_enabled": False,
    }
    shared_ae = {
        "default_deferral_rate": 0.05,
        "window_days": 45,
        "scope": "all_eligible_employees",
    }
    shared_esc = {"increment": 0.01, "cap": 0.08}
    shared_elig = {"waiting_period_days": 0}
    raw["plan_design_parameters"] = {
        "legacy_graded": {
            "match": {
                "family": "graded_by_service",
                "match_template": "tiered",
                "cap_percent": 0.06,
                "graded_schedule": [
                    {
                        "min_value": 0,
                        "max_value": 5,
                        "match_rate": 0.50,
                        "max_deferral_pct": 0.06,
                    },
                    {
                        "min_value": 5,
                        "max_value": None,
                        "match_rate": 1.00,
                        "max_deferral_pct": 0.06,
                    },
                ],
            },
            "employer_core": shared_core,
            "auto_enrollment": shared_ae,
            "deferral_escalation": shared_esc,
            "eligibility": shared_elig,
        },
        "mid_points": {
            "match": {
                "family": "points_based",
                "match_template": "tiered",
                "cap_percent": 0.06,
                "points_tiers": [
                    {
                        "min_value": 0,
                        "max_value": 50,
                        "match_rate": 0.50,
                        "max_deferral_pct": 0.05,
                    },
                    {
                        "min_value": 50,
                        "max_value": None,
                        "match_rate": 1.00,
                        "max_deferral_pct": 0.06,
                    },
                ],
            },
            "employer_core": shared_core,
            "auto_enrollment": shared_ae,
            "deferral_escalation": shared_esc,
            "eligibility": shared_elig,
        },
        "new_tenure_graded": {
            "match": {
                "family": "tenure_graded",
                "match_template": "tiered",
                "cap_percent": 0.06,
                "tenure_graded_bands": [
                    {
                        "min_years": 0,
                        "max_years": 5,
                        "tiers": [
                            {
                                "employee_min": 0.00,
                                "employee_max": 0.04,
                                "match_rate": 0.75,
                            }
                        ],
                    },
                    {
                        "min_years": 5,
                        "max_years": None,
                        "tiers": [
                            {
                                "employee_min": 0.00,
                                "employee_max": 0.06,
                                "match_rate": 1.00,
                            }
                        ],
                    },
                ],
            },
            "employer_core": shared_core,
            "auto_enrollment": shared_ae,
            "deferral_escalation": shared_esc,
            "eligibility": shared_elig,
        },
    }
    return raw


def _run_simulation(raw: dict[str, Any], run_dir: Path) -> RunOutcome:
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
            start_year=START_YEAR,
            end_year=END_YEAR,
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


def _sql_in(ids: tuple[str, ...]) -> str:
    return ", ".join(f"'{emp_id}'" for emp_id in ids)


@pytest.fixture(scope="module")
def sim_runs(
    tmp_path_factory: pytest.TempPathFactory,
    shared_dev_database_guard: tuple[int, str] | None,
) -> Iterator[dict[str, RunOutcome]]:
    """Build five isolated simulations shared across all assertions."""
    root = tmp_path_factory.mktemp("match-hire-date-cutoff")
    census = _build_synthetic_census(root)
    runs: dict[str, RunOutcome] = {}

    # 1. Baseline with hired_on_or_after omitted.
    runs["baseline"] = _run_simulation(
        _base_config_dict(census, "match_cutoff_baseline"), root / "baseline"
    )

    # 2. Same scenario with an inherited YAML cutoff cleared by Studio null.
    cleared_cfg = _base_config_dict(census, "match_cutoff_baseline")
    cleared_cfg["employer_match"]["eligibility"]["hired_on_or_after"] = "2013-01-01"
    cleared_cfg["dc_plan"]["match_hired_on_or_after"] = None
    runs["cleared_null"] = _run_simulation(cleared_cfg, root / "cleared_null")

    # 3. 2013-01-01 match cutoff (deferral-based, apply_eligibility=true).
    cutoff_cfg = _base_config_dict(census, "match_cutoff_2013")
    cutoff_cfg["employer_match"]["eligibility"]["hired_on_or_after"] = "2013-01-01"
    runs["cutoff_2013"] = _run_simulation(cutoff_cfg, root / "cutoff_2013")

    # 4. apply_eligibility=false with match cutoff 2013-01-01 + core cutoff 2018-01-01.
    legacy_both_cfg = _base_config_dict(census, "match_cutoff_legacy_and_both")
    legacy_both_cfg["employer_match"]["apply_eligibility"] = False
    legacy_both_cfg["employer_match"]["eligibility"]["hired_on_or_after"] = "2013-01-01"
    legacy_both_cfg["employer_core_contribution"]["eligibility"][
        "hired_on_or_after"
    ] = "2018-01-01"
    runs["legacy_and_both"] = _run_simulation(legacy_both_cfg, root / "legacy_and_both")

    # 5. Non-deferral match families (graded_by_service, points_based, tenure_graded)
    #    under plan_design_assignment with 2013-01-01 match cutoff.
    runs["multi_design"] = _run_simulation(
        _multi_design_non_deferral_config(census), root / "multi_design"
    )

    yield runs
    assert (
        file_signature(SHARED_DEV_DB) == shared_dev_database_guard
    ), f"simulation modified the shared dev database {SHARED_DEV_DB}"


# ---------------------------------------------------------------------------
# (a) 2013-01-01 cutoff: pre-cutoff gets $0 match, keeps deferrals & core
# ---------------------------------------------------------------------------


def test_cutoff_2013_excludes_pre_cutoff_keeps_deferrals_and_core_every_year(
    sim_runs: dict[str, RunOutcome],
) -> None:
    db = sim_runs["cutoff_2013"].database
    pre_ids = _sql_in(PRE_ENROLLED_LOW_IDS + PRE_ENROLLED_HIGH_IDS)
    rows = _rows(
        db,
        f"""
        SELECT s.employee_id, s.simulation_year, s.employment_status,
               s.eligible_for_match, e.match_eligibility_reason,
               s.employer_match_amount, s.prorated_annual_contributions,
               s.eligible_for_core, s.employer_core_amount
        FROM fct_workforce_snapshot s
        JOIN int_employer_eligibility e
          ON e.employee_id = s.employee_id AND e.simulation_year = s.simulation_year
        WHERE s.employee_id IN ({pre_ids})
        ORDER BY s.simulation_year, s.employee_id
        """,
    )
    active_years = {r[1] for r in rows if r[2] == "active"}
    assert active_years == {2025, 2026, 2027}
    for (
        emp_id,
        year,
        status,
        eligible_match,
        reason,
        match_amt,
        deferrals,
        eligible_core,
        core_amt,
    ) in rows:
        assert eligible_match is False, (emp_id, year)
        assert reason == "hired_before_cutoff", (emp_id, year, reason)
        assert float(match_amt) == 0.0, (emp_id, year)
        if status == "active":
            assert float(deferrals) > 0.0, (emp_id, year)
            assert eligible_core is True, (emp_id, year)
            assert float(core_amt) > 0.0, (emp_id, year)


def test_cutoff_2013_includes_boundary_and_simulated_hires_and_enforces_invariant(
    sim_runs: dict[str, RunOutcome],
) -> None:
    db = sim_runs["cutoff_2013"].database
    on_ids = _sql_in(ON_ENROLLED_LOW_IDS + ON_ENROLLED_HIGH_IDS)
    on_rows = _rows(
        db,
        f"""
        SELECT s.employee_id, s.simulation_year, s.eligible_for_match,
               e.match_eligibility_reason, s.employer_match_amount
        FROM fct_workforce_snapshot s
        JOIN int_employer_eligibility e
          ON e.employee_id = s.employee_id AND e.simulation_year = s.simulation_year
        WHERE s.employee_id IN ({on_ids}) AND s.employment_status = 'active'
        """,
    )
    assert {r[1] for r in on_rows} == {2025, 2026, 2027}
    for emp_id, year, eligible_match, reason, match_amt in on_rows:
        assert eligible_match is True, (emp_id, year)
        assert reason == "eligible", (emp_id, year, reason)
        assert float(match_amt) > 0.0, (emp_id, year)

    sim_hires = _rows(
        db,
        """
        SELECT s.simulation_year, COUNT(*)
        FROM fct_workforce_snapshot s
        WHERE CAST(s.employee_hire_date AS DATE) >= DATE '2025-01-01'
          AND s.eligible_for_match = TRUE
          AND s.employer_match_amount > 0
        GROUP BY s.simulation_year
        """,
    )
    assert {r[0] for r in sim_hires} == {2025, 2026, 2027}

    violations = _rows(
        db,
        """
        SELECT s.employee_id, s.simulation_year
        FROM fct_workforce_snapshot s
        WHERE (
            s.employee_hire_date IS NULL
            OR CAST(s.employee_hire_date AS DATE) < DATE '2013-01-01'
        )
          AND (s.eligible_for_match OR COALESCE(s.employer_match_amount, 0) > 0)
        """,
    )
    assert violations == []


# ---------------------------------------------------------------------------
# (b) & (d) apply_eligibility=false + independent core & match dates
# ---------------------------------------------------------------------------


def test_apply_eligibility_false_still_enforces_match_cutoff_alongside_core_date(
    sim_runs: dict[str, RunOutcome],
) -> None:
    db = sim_runs["legacy_and_both"].database
    pre_ids = _sql_in(PRE_ENROLLED_LOW_IDS + PRE_ENROLLED_HIGH_IDS)
    mid_ids = _sql_in(MID_2015_IDS)
    post_ids = _sql_in(POST_2018_IDS)

    # Cohort 1 (< 2013-01-01): excluded from BOTH match and core even with apply_eligibility=false.
    pre_rows = _rows(
        db,
        f"""
        SELECT s.employee_id, s.simulation_year, s.eligible_for_match,
               e.match_apply_eligibility, e.match_eligibility_reason,
               s.employer_match_amount, s.eligible_for_core,
               e.core_eligibility_reason, s.employer_core_amount
        FROM fct_workforce_snapshot s
        JOIN int_employer_eligibility e
          ON e.employee_id = s.employee_id AND e.simulation_year = s.simulation_year
        WHERE s.employee_id IN ({pre_ids}) AND s.employment_status = 'active'
        """,
    )
    assert {r[1] for r in pre_rows} == {2025, 2026, 2027}
    for row in pre_rows:
        assert row[2] is False  # eligible_for_match
        assert row[3] is False  # match_apply_eligibility
        assert row[4] == "hired_before_cutoff"
        assert float(row[5]) == 0.0
        assert row[6] is False  # eligible_for_core
        assert row[7] == "hired_before_cutoff"
        assert float(row[8]) == 0.0

    # Cohort 2 (2015-06-01): eligible for match (legacy simple rule), excluded from core (< 2018).
    mid_rows = _rows(
        db,
        f"""
        SELECT s.employee_id, s.simulation_year, s.eligible_for_match,
               e.match_eligibility_reason, s.employer_match_amount,
               s.eligible_for_core, e.core_eligibility_reason, s.employer_core_amount
        FROM fct_workforce_snapshot s
        JOIN int_employer_eligibility e
          ON e.employee_id = s.employee_id AND e.simulation_year = s.simulation_year
        WHERE s.employee_id IN ({mid_ids}) AND s.employment_status = 'active'
        """,
    )
    assert {r[1] for r in mid_rows} == {2025, 2026, 2027}
    for row in mid_rows:
        assert row[2] is True
        assert row[3] == "backward_compatibility_simple_rule"
        assert float(row[4]) > 0.0
        assert row[5] is False
        assert row[6] == "hired_before_cutoff"
        assert float(row[7]) == 0.0

    # Cohort 3 (>= 2018-01-01): eligible for BOTH match and core.
    post_rows = _rows(
        db,
        f"""
        SELECT s.employee_id, s.simulation_year, s.eligible_for_match,
               s.employer_match_amount, s.eligible_for_core, s.employer_core_amount
        FROM fct_workforce_snapshot s
        WHERE s.employee_id IN ({post_ids}) AND s.employment_status = 'active'
        """,
    )
    assert {r[1] for r in post_rows} == {2025, 2026, 2027}
    for row in post_rows:
        assert row[2] is True and float(row[3]) > 0.0
        assert row[4] is True and float(row[5]) > 0.0


# ---------------------------------------------------------------------------
# (c) Non-deferral match families + plan_design_assignment
# ---------------------------------------------------------------------------


def test_non_deferral_match_families_with_plan_design_assignment(
    sim_runs: dict[str, RunOutcome],
) -> None:
    db = sim_runs["multi_design"].database
    rows = _rows(
        db,
        """
        SELECT s.employee_id, s.simulation_year, CAST(s.employee_hire_date AS DATE),
               s.plan_design_id, s.eligible_for_match, e.match_eligibility_reason,
               m.formula_type, s.employer_match_amount, s.prorated_annual_contributions
        FROM fct_workforce_snapshot s
        JOIN int_employer_eligibility e
          ON e.employee_id = s.employee_id AND e.simulation_year = s.simulation_year
        JOIN int_employee_match_calculations m
          ON m.employee_id = s.employee_id AND m.simulation_year = s.simulation_year
        WHERE s.employment_status = 'active' AND s.prorated_annual_contributions > 0
        """,
    )
    pre_legacy = [r for r in rows if r[2] < CUTOFF_2013]
    elig_graded = [r for r in rows if CUTOFF_2013 <= r[2] < CORE_CUTOFF_2018]
    elig_points = [r for r in rows if CORE_CUTOFF_2018 <= r[2] < date(2026, 1, 1)]
    elig_tenure_graded = [r for r in rows if r[2] >= date(2026, 1, 1)]

    assert pre_legacy and elig_graded and elig_points and elig_tenure_graded

    for row in pre_legacy:
        assert row[3] == "legacy_graded"
        assert row[4] is False
        assert row[5] == "hired_before_cutoff"
        assert row[6] == "graded_by_service"
        assert float(row[7]) == 0.0

    assert all(
        r[3] == "legacy_graded"
        and r[4] is True
        and r[6] == "graded_by_service"
        and float(r[7]) > 0.0
        for r in elig_graded
    )
    assert all(
        r[3] == "mid_points"
        and r[4] is True
        and r[6] == "points_based"
        and float(r[7]) > 0.0
        for r in elig_points
    )
    assert all(
        r[3] == "new_tenure_graded"
        and r[4] is True
        and r[6] == "tenure_graded"
        and float(r[7]) > 0.0
        for r in elig_tenure_graded
    )


# ---------------------------------------------------------------------------
# (e) Match-responsive behaviour: no match-response events, magnet off
# ---------------------------------------------------------------------------


def test_pre_cutoff_generates_no_match_response_events_while_baseline_and_post_do(
    sim_runs: dict[str, RunOutcome],
) -> None:
    pre_low_sql = _sql_in(PRE_ENROLLED_LOW_IDS)
    pre_high_sql = _sql_in(PRE_ENROLLED_HIGH_IDS)
    on_low_sql = _sql_in(ON_ENROLLED_LOW_IDS)
    on_high_sql = _sql_in(ON_ENROLLED_HIGH_IDS)

    # First prove the test would FAIL without the fix: in baseline (no cutoff),
    # the exact same pre-cutoff cohorts generate both upward and downward events.
    base_db = sim_runs["baseline"].database
    base_pre_up = _rows(
        base_db,
        f"""
        SELECT COUNT(*) FROM fct_yearly_events
        WHERE event_type = 'deferral_match_response'
          AND employee_id IN ({pre_low_sql})
          AND event_details LIKE '%upward%'
        """,
    )[0][0]
    base_pre_down = _rows(
        base_db,
        f"""
        SELECT COUNT(*) FROM fct_yearly_events
        WHERE event_type = 'deferral_match_response'
          AND employee_id IN ({pre_high_sql})
          AND event_details LIKE '%downward%'
        """,
    )[0][0]
    assert base_pre_up == len(PRE_ENROLLED_LOW_IDS)
    assert base_pre_down == len(PRE_ENROLLED_HIGH_IDS)

    # Under the 2013-01-01 cutoff, NO pre-cutoff employee (synthetic or census)
    # generates a match-response event, while 2013-01-01 boundary hires still do.
    cutoff_db = sim_runs["cutoff_2013"].database
    pre_cutoff_events = _rows(
        cutoff_db,
        """
        SELECT e.employee_id, e.simulation_year
        FROM fct_yearly_events e
        JOIN int_baseline_workforce b
          ON b.employee_id = e.employee_id AND b.simulation_year = 2025
        WHERE e.event_type = 'deferral_match_response'
          AND (
            b.employee_hire_date IS NULL
            OR CAST(b.employee_hire_date AS DATE) < DATE '2013-01-01'
          )
        """,
    )
    assert pre_cutoff_events == []

    on_up = _rows(
        cutoff_db,
        f"""
        SELECT COUNT(*) FROM fct_yearly_events
        WHERE event_type = 'deferral_match_response'
          AND employee_id IN ({on_low_sql})
          AND event_details LIKE '%upward%'
        """,
    )[0][0]
    on_down = _rows(
        cutoff_db,
        f"""
        SELECT COUNT(*) FROM fct_yearly_events
        WHERE event_type = 'deferral_match_response'
          AND employee_id IN ({on_high_sql})
          AND event_details LIKE '%downward%'
        """,
    )[0][0]
    assert on_up == len(ON_ENROLLED_LOW_IDS)
    assert on_down == len(ON_ENROLLED_HIGH_IDS)


def test_pre_cutoff_voluntary_enrollees_are_not_pulled_to_match_cap(
    sim_runs: dict[str, RunOutcome],
) -> None:
    pre_un_sql = _sql_in(PRE_UNENROLLED_MAGNET_IDS)
    on_un_sql = _sql_in(ON_UNENROLLED_MAGNET_IDS)

    # First prove the test would FAIL without the fix: in baseline (no cutoff),
    # low-income (< $50k) unenrolled pre-cutoff employees (demographic base 3%
    # in 2025, 4% in 2026-2027) snap up to the 5% match ceiling on enrollment.
    base_db = sim_runs["baseline"].database
    base_snapped = _rows(
        base_db,
        f"""
        SELECT employee_id, simulation_year, CAST(employee_deferral_rate AS DOUBLE)
        FROM fct_yearly_events
        WHERE event_type = 'enrollment'
          AND event_category = 'voluntary_enrollment'
          AND employee_id IN ({pre_un_sql})
          AND compensation_amount < 50000
        """,
    )
    assert base_snapped, "expected voluntary enrollments in baseline pre-cutoff cohort"
    assert all(
        rate == pytest.approx(0.05) for _, _, rate in base_snapped
    ), f"expected baseline pre-cutoff enrollees to snap to 5%, got {base_snapped}"

    # Under the 2013-01-01 cutoff, those exact same voluntary enrollees are NOT
    # pulled to the 5% match cap: they stay at their demographic rate (3% in
    # 2025, 4% in 2026-2027), while 2013-01-01 voluntary enrollees still snap to 5%.
    cutoff_db = sim_runs["cutoff_2013"].database
    cutoff_pre = _rows(
        cutoff_db,
        f"""
        SELECT employee_id, simulation_year, CAST(employee_deferral_rate AS DOUBLE)
        FROM fct_yearly_events
        WHERE event_type = 'enrollment'
          AND event_category = 'voluntary_enrollment'
          AND employee_id IN ({pre_un_sql})
          AND compensation_amount < 50000
        """,
    )
    assert len(cutoff_pre) == len(base_snapped)
    for emp_id, year, rate in cutoff_pre:
        expected = 0.03 if year == START_YEAR else 0.04
        assert rate == pytest.approx(expected), (emp_id, year, rate, expected)

    cutoff_on = _rows(
        cutoff_db,
        f"""
        SELECT employee_id, simulation_year, CAST(employee_deferral_rate AS DOUBLE)
        FROM fct_yearly_events
        WHERE event_type = 'enrollment'
          AND event_category = 'voluntary_enrollment'
          AND employee_id IN ({on_un_sql})
          AND compensation_amount < 50000
        """,
    )
    assert cutoff_on, "expected voluntary enrollments in on-boundary cohort"
    assert all(
        rate == pytest.approx(0.05) for _, _, rate in cutoff_on
    ), f"on-boundary enrollees should still snap to 5%, got {cutoff_on}"

    # Also verify the last simulated year's decision table exposes ceiling = 0.
    decision_ceilings = _rows(
        cutoff_db,
        """
        SELECT CAST(employee_hire_date AS DATE), CAST(match_magnet_ceiling AS DOUBLE)
        FROM int_voluntary_enrollment_decision
        WHERE CAST(employee_hire_date AS DATE) < DATE '2013-01-01'
        """,
    )
    assert decision_ceilings
    assert all(ceiling == 0.0 for _, ceiling in decision_ceilings)


# ---------------------------------------------------------------------------
# (f) Omitted key parity (and Studio null clearing)
# ---------------------------------------------------------------------------


def test_omitted_and_cleared_null_produce_identical_snapshot_and_events(
    sim_runs: dict[str, RunOutcome],
) -> None:
    snapshot_query = """
        SELECT employee_id, simulation_year, plan_design_id, employment_status,
               eligible_for_core, eligible_for_match, employer_core_amount,
               employer_match_amount, total_employer_contributions,
               current_deferral_rate, prorated_annual_contributions
        FROM fct_workforce_snapshot
        ORDER BY employee_id, simulation_year
    """
    events_query = """
        SELECT employee_id, simulation_year, event_type, event_category,
               effective_date, employee_deferral_rate, prev_employee_deferral_rate
        FROM fct_yearly_events
        ORDER BY simulation_year, employee_id, effective_date, event_type, event_category
    """
    base_db = sim_runs["baseline"].database
    cleared_db = sim_runs["cleared_null"].database
    assert _rows(base_db, snapshot_query) == _rows(cleared_db, snapshot_query)
    assert _rows(base_db, events_query) == _rows(cleared_db, events_query)

    # Confirm pre-2013 active contributing employees ARE match-eligible when cutoff is unset.
    pre_ids = _sql_in(PRE_ENROLLED_LOW_IDS + PRE_ENROLLED_HIGH_IDS)
    pre_rows = _rows(
        base_db,
        f"""
        SELECT eligible_for_match, employer_match_amount
        FROM fct_workforce_snapshot
        WHERE employee_id IN ({pre_ids})
          AND employment_status = 'active'
          AND prorated_annual_contributions > 0
        """,
    )
    assert pre_rows and all(r[0] is True and float(r[1]) > 0.0 for r in pre_rows)
