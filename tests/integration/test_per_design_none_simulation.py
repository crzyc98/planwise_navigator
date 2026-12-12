"""Isolated multi-year simulation tests for per-design 'none' and core_status: none (#1430).

Runs six simulations against disposable DuckDB databases built from a synthetic
census, sharing runs across assertions to stay well within CI limits:

1. ``control``: two active designs (cutoff 2018-01-01), both with 3% flat core
   and tiered 5%-ceiling match, deterministic match response (100% up/down) and
   match magnet (100% snap, no AE, no spread). Proves both cohorts respond when
   match is active and serves as the unchanged-behavior reference.
2. ``lose_for_new_hires``: redesign removing benefits for newer cohorts using a
   descending 2-rule assignment (`>= 2020-01-01` -> no match / keep core;
   `>= 2018-01-01` -> no core / keep match; `< 2018-01-01` -> existing keeps both).
   Verifies $0 amounts, false eligibility flags, ``design_excluded`` reasons,
   zero upward/downward match-response events and no magnet pull for the no-match
   design, continuing deferrals and core, and exact parity for ``existing``.
3. ``gain_for_new_hires_with_cutoffs``: reverse direction where existing hires
   (`< 2018-01-01`) have neither core nor match (``none``) and newer hires
   (`>= 2018-01-01`) gain both, combined with ``hired_on_or_after: 2019-01-01``
   on core and match plus legacy ``employer_match.apply_eligibility: false``.
   Verifies ``design_excluded`` precedes ``hired_before_cutoff`` when both apply
   and ``hired_before_cutoff`` is preserved where the design offers the benefit.
4. ``core_status_none``: single-design run with ``dc_plan.core_status: none``
   over an enabled YAML core block. Verifies $0 core and ``design_excluded``
   while match is unchanged.
5. ``run_wide_off_overrides``: two active designs (same as ``control``) with
   run-wide ``dc_plan.core_status: none`` and ``dc_plan.match_enabled: false``.
   Verifies run-wide off switches override every design (amounts, flags, reasons,
   no match-response events, no magnet pull).
6. ``missing_hire_interaction`` (1-year 2025, ``enforce_contracts: false``):
   verifies ``design_excluded`` precedes ``missing_hire_date`` when a NULL hire
   date falls into a ``none`` design, and ``missing_hire_date`` is preserved when
   the default design offers the benefit.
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

EARLY_2012_IDS = tuple(f"D_EARLY_{i:02d}" for i in range(1, 7))
EXIST_LOW_IDS = tuple(f"D_EX_LOW_{i:02d}" for i in range(1, 7))
EXIST_HIGH_IDS = tuple(f"D_EX_HI_{i:02d}" for i in range(1, 7))
EXIST_UNENROLLED_IDS = tuple(f"D_EX_UN_{i:02d}" for i in range(1, 19))
MID_2018_IDS = tuple(f"D_MID18_{i:02d}" for i in range(1, 7))
NEW_LOW_IDS = tuple(f"D_NW_LOW_{i:02d}" for i in range(1, 7))
NEW_HIGH_IDS = tuple(f"D_NW_HI_{i:02d}" for i in range(1, 7))
NEW_UNENROLLED_IDS = tuple(f"D_NW_UN_{i:02d}" for i in range(1, 19))
NULL_HIRE_IDS = ("D_NULL_01", "D_NULL_02")

ACTIVE_MATCH: dict[str, Any] = {
    "family": "deferral_based",
    "match_template": "tiered",
    "cap_percent": 0.04,
    "tiers": [
        {"employee_min": 0.00, "employee_max": 0.03, "match_rate": 1.00},
        {"employee_min": 0.03, "employee_max": 0.05, "match_rate": 0.50},
    ],
}
ACTIVE_CORE: dict[str, Any] = {
    "family": "flat",
    "contribution_rate": 0.03,
    "integration_enabled": False,
}
SHARED_DESIGN_TAIL: dict[str, Any] = {
    "auto_enrollment": {
        "default_deferral_rate": 0.05,
        "window_days": 45,
        "scope": "new_hires_only",
    },
    "deferral_escalation": {"increment": 0.01, "cap": 0.08},
    "eligibility": {"waiting_period_days": 0},
}


@dataclass(frozen=True)
class RunOutcome:
    """Isolated simulation result."""

    database: Path


def _synthetic_row(
    employee_id: str,
    ssn_suffix: int,
    birth_year: int,
    hire_date: date | None,
    comp: float,
    deferral_rate: float,
) -> dict[str, Any]:
    contrib = round(comp * deferral_rate, 2)
    return {
        "employee_id": employee_id,
        "employee_ssn": f"999-88-{ssn_suffix:04d}",
        "employee_birth_date": date(birth_year, 5, 10),
        "employee_hire_date": pd.NaT if hire_date is None else hire_date,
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
        "eligibility_entry_date": (
            date(2020, 1, 1) if hire_date is None else hire_date
        ),
        "scheduled_hours_per_week": 40.0,
        "auto_escalation_opt_out": False,
        "eligibility_override": pd.NA,
    }


def _cohort_rows(
    ids: tuple[str, ...],
    ssn_start: int,
    birth_year: int,
    hire_date: date | None,
    comp: float,
    deferral_rate: float,
    stagger_birth: bool = True,
) -> list[dict[str, Any]]:
    return [
        _synthetic_row(
            emp_id,
            ssn_start + idx,
            birth_year + (idx if stagger_birth else 0),
            hire_date,
            comp,
            deferral_rate,
        )
        for idx, emp_id in enumerate(ids)
    ]


def _build_synthetic_census(root: Path, *, include_null_hire: bool = False) -> Path:
    frame = load_census()
    extras: list[dict[str, Any]] = []
    extras.extend(
        _cohort_rows(EARLY_2012_IDS, 100, 1978, date(2012, 6, 1), 90_000.0, 0.06)
    )
    extras.extend(
        _cohort_rows(EXIST_LOW_IDS, 150, 1980, date(2015, 6, 1), 85_000.0, 0.02)
    )
    extras.extend(
        _cohort_rows(EXIST_HIGH_IDS, 200, 1976, date(2015, 6, 1), 95_000.0, 0.09)
    )
    # Age 30 in 2025 (young -> 3%), 31-32 in 2026-2027 (mid_career -> 4%), low income < $50k.
    extras.extend(
        _cohort_rows(
            EXIST_UNENROLLED_IDS,
            250,
            1994,
            date(2015, 6, 1),
            40_000.0,
            0.0,
            stagger_birth=False,
        )
    )
    extras.extend(
        _cohort_rows(MID_2018_IDS, 300, 1984, date(2018, 6, 1), 90_000.0, 0.06)
    )
    extras.extend(
        _cohort_rows(NEW_LOW_IDS, 350, 1986, date(2020, 6, 1), 85_000.0, 0.02)
    )
    extras.extend(
        _cohort_rows(NEW_HIGH_IDS, 400, 1982, date(2020, 6, 1), 95_000.0, 0.09)
    )
    extras.extend(
        _cohort_rows(
            NEW_UNENROLLED_IDS,
            450,
            1994,
            date(2020, 6, 1),
            40_000.0,
            0.0,
            stagger_birth=False,
        )
    )
    if include_null_hire:
        extras.extend(_cohort_rows(NULL_HIRE_IDS, 500, 1983, None, 90_000.0, 0.06))
    combined = pd.concat([frame, pd.DataFrame(extras)], ignore_index=True)
    suffix = "null" if include_null_hire else "base"
    csv_path = root / f"per_design_none_{suffix}.csv"
    parquet_path = root / f"per_design_none_{suffix}.parquet"
    combined.to_csv(csv_path, index=False)
    with duckdb.connect() as conn:
        conn.read_csv(str(csv_path)).write_parquet(str(parquet_path))
    return parquet_path


def _design_entry(
    *, match: dict[str, Any], employer_core: dict[str, Any]
) -> dict[str, Any]:
    return {"match": match, "employer_core": employer_core, **SHARED_DESIGN_TAIL}


def _base_config_dict(census_parquet: Path, scenario_id: str) -> dict[str, Any]:
    raw = yaml.safe_load(CONFIG_YAML.read_text())
    raw["scenario_id"] = scenario_id
    raw["plan_design_id"] = "default_design"
    raw["setup"]["census_parquet_path"] = str(census_parquet)
    raw["simulation"]["start_year"] = START_YEAR
    raw["simulation"]["end_year"] = END_YEAR
    raw["dc_plan"] = {
        "match_template": "tiered",
        "match_tiers": ACTIVE_MATCH["tiers"],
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
    raw["enrollment"]["auto_enrollment"]["enabled"] = False
    raw["enrollment"]["auto_enrollment"]["deferral_spread_max_lift"] = 0
    raw["enrollment"]["match_magnet"] = {
        "enabled": True,
        "snap_probability": 1.0,
        "downward_enabled": True,
        "max_deferral_rate": 0.15,
    }
    raw["easy_enroll"] = {"enabled": False}
    raw["deferral_rate_changes"] = {"enabled": False}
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


def _two_active_design_config(census: Path, scenario_id: str) -> dict[str, Any]:
    raw = _base_config_dict(census, scenario_id)
    raw["plan_design_assignment"] = {
        "default_plan_design_id": "existing",
        "rules": [
            {
                "type": "hire_date_cutoff",
                "cutoff": "2018-01-01",
                "plan_design_id": "new_hires",
            }
        ],
    }
    raw["plan_design_parameters"] = {
        "existing": _design_entry(match=ACTIVE_MATCH, employer_core=ACTIVE_CORE),
        "new_hires": _design_entry(match=ACTIVE_MATCH, employer_core=ACTIVE_CORE),
    }
    return raw


def _lose_for_new_hires_config(census: Path) -> dict[str, Any]:
    raw = _base_config_dict(census, "per_design_none_control")
    raw["plan_design_assignment"] = {
        "default_plan_design_id": "existing",
        "rules": [
            {
                "type": "hire_date_cutoff",
                "cutoff": "2020-01-01",
                "plan_design_id": "no_match_keep_core",
            },
            {
                "type": "hire_date_cutoff",
                "cutoff": "2018-01-01",
                "plan_design_id": "no_core_keep_match",
            },
        ],
    }
    raw["plan_design_parameters"] = {
        "existing": _design_entry(match=ACTIVE_MATCH, employer_core=ACTIVE_CORE),
        "no_core_keep_match": _design_entry(
            match=ACTIVE_MATCH, employer_core={"family": "none"}
        ),
        "no_match_keep_core": _design_entry(
            match={"family": "none"}, employer_core=ACTIVE_CORE
        ),
    }
    return raw


def _gain_for_new_hires_config(census: Path) -> dict[str, Any]:
    raw = _base_config_dict(census, "per_design_none_gain")
    raw["employer_match"]["apply_eligibility"] = False
    raw["employer_match"]["eligibility"]["hired_on_or_after"] = "2019-01-01"
    raw["employer_core_contribution"]["eligibility"]["hired_on_or_after"] = "2019-01-01"
    raw["plan_design_assignment"] = {
        "default_plan_design_id": "existing_none",
        "rules": [
            {
                "type": "hire_date_cutoff",
                "cutoff": "2018-01-01",
                "plan_design_id": "new_hires_gain",
            }
        ],
    }
    raw["plan_design_parameters"] = {
        "existing_none": _design_entry(
            match={"family": "none"}, employer_core={"family": "none"}
        ),
        "new_hires_gain": _design_entry(match=ACTIVE_MATCH, employer_core=ACTIVE_CORE),
    }
    return raw


def _missing_hire_interaction_config(null_census: Path) -> dict[str, Any]:
    raw = _base_config_dict(null_census, "per_design_none_missing_hire")
    raw["simulation"]["end_year"] = START_YEAR
    raw["setup"]["enforce_contracts"] = False
    raw["employer_core_contribution"]["eligibility"]["hired_on_or_after"] = "2013-01-01"
    raw["employer_match"]["eligibility"]["hired_on_or_after"] = "2013-01-01"
    raw["plan_design_assignment"] = {
        "default_plan_design_id": "default_no_core_has_match",
        "rules": [
            {
                "type": "hire_date_cutoff",
                "cutoff": "2018-01-01",
                "plan_design_id": "new_hires_has_core_no_match",
            }
        ],
    }
    raw["plan_design_parameters"] = {
        "default_no_core_has_match": _design_entry(
            match=ACTIVE_MATCH, employer_core={"family": "none"}
        ),
        "new_hires_has_core_no_match": _design_entry(
            match={"family": "none"}, employer_core=ACTIVE_CORE
        ),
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
    return RunOutcome(database=database)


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
    """Build isolated simulations shared across all assertions."""
    root = tmp_path_factory.mktemp("per-design-none")
    census = _build_synthetic_census(root, include_null_hire=False)
    null_census = _build_synthetic_census(root, include_null_hire=True)
    runs: dict[str, RunOutcome] = {}

    runs["control"] = _run_simulation(
        _two_active_design_config(census, "per_design_none_control"),
        root / "control",
    )
    runs["lose_for_new_hires"] = _run_simulation(
        _lose_for_new_hires_config(census), root / "lose_for_new_hires"
    )
    runs["gain_for_new_hires_with_cutoffs"] = _run_simulation(
        _gain_for_new_hires_config(census), root / "gain_for_new_hires"
    )

    core_none_cfg = _base_config_dict(census, "core_status_none_single")
    core_none_cfg["dc_plan"]["core_status"] = "none"
    runs["core_status_none"] = _run_simulation(core_none_cfg, root / "core_status_none")

    override_cfg = _two_active_design_config(census, "run_wide_off_overrides")
    override_cfg["dc_plan"]["core_status"] = "none"
    override_cfg["dc_plan"]["match_enabled"] = False
    runs["run_wide_off_overrides"] = _run_simulation(
        override_cfg, root / "run_wide_off_overrides"
    )

    runs["missing_hire_interaction"] = _run_simulation(
        _missing_hire_interaction_config(null_census),
        root / "missing_hire_interaction",
        start_year=START_YEAR,
        end_year=START_YEAR,
    )

    yield runs
    assert (
        file_signature(SHARED_DEV_DB) == shared_dev_database_guard
    ), f"simulation modified the shared dev database {SHARED_DEV_DB}"


# ---------------------------------------------------------------------------
# (a) Direction 1: new hires lose core or match; existing cohort is unchanged
# ---------------------------------------------------------------------------


def test_no_core_design_is_excluded_while_keeping_match(
    sim_runs: dict[str, RunOutcome],
) -> None:
    db = sim_runs["lose_for_new_hires"].database
    rows = _rows(
        db,
        f"""
        SELECT s.plan_design_id, s.eligible_for_core, e.core_eligibility_reason,
               CAST(s.employer_core_amount AS DOUBLE),
               s.eligible_for_match, e.match_eligibility_reason,
               CAST(s.employer_match_amount AS DOUBLE)
        FROM fct_workforce_snapshot s
        JOIN int_employer_eligibility e
          ON e.employee_id = s.employee_id AND e.simulation_year = s.simulation_year
        WHERE s.employee_id IN ({_sql_in(MID_2018_IDS)})
          AND s.employment_status = 'active'
        """,
    )
    assert rows
    for row in rows:
        assert row[0] == "no_core_keep_match"
        assert row[1] is False
        assert row[2] == "design_excluded"
        assert row[3] == 0.0
        assert row[4] is True
        assert row[5] == "eligible"
        assert row[6] > 0.0


def test_no_match_design_is_excluded_while_keeping_deferrals_and_core(
    sim_runs: dict[str, RunOutcome],
) -> None:
    db = sim_runs["lose_for_new_hires"].database
    rows = _rows(
        db,
        f"""
        SELECT s.plan_design_id, s.eligible_for_match, e.match_eligibility_reason,
               CAST(s.employer_match_amount AS DOUBLE), m.match_status, m.formula_type,
               s.eligible_for_core, e.core_eligibility_reason,
               CAST(s.employer_core_amount AS DOUBLE),
               CAST(s.ytd_contributions AS DOUBLE)
        FROM fct_workforce_snapshot s
        JOIN int_employer_eligibility e
          ON e.employee_id = s.employee_id AND e.simulation_year = s.simulation_year
        JOIN int_employee_match_calculations m
          ON m.employee_id = s.employee_id AND m.simulation_year = s.simulation_year
        WHERE s.employee_id IN ({_sql_in(NEW_LOW_IDS + NEW_HIGH_IDS)})
          AND s.employment_status = 'active'
        """,
    )
    assert rows
    for row in rows:
        assert row[0] == "no_match_keep_core"
        assert row[1] is False
        assert row[2] == "design_excluded"
        assert row[3] == 0.0
        assert row[4] == "ineligible"
        assert row[5] == "none"
        assert row[6] is True
        assert row[7] == "eligible"
        assert row[8] > 0.0
        assert row[9] > 0.0


def test_simulated_new_hires_enter_no_match_design_with_design_excluded(
    sim_runs: dict[str, RunOutcome],
) -> None:
    db = sim_runs["lose_for_new_hires"].database
    sim_new_hires = _rows(
        db,
        """
        SELECT s.plan_design_id, s.eligible_for_match, e.match_eligibility_reason,
               CAST(s.employer_match_amount AS DOUBLE)
        FROM fct_workforce_snapshot s
        JOIN int_employer_eligibility e
          ON e.employee_id = s.employee_id AND e.simulation_year = s.simulation_year
        WHERE s.employee_id LIKE 'NH_%'
        """,
    )
    assert sim_new_hires
    for design_id, elig_match, reason, match_amt in sim_new_hires:
        assert design_id == "no_match_keep_core"
        assert elig_match is False
        assert reason == "design_excluded"
        assert match_amt == 0.0


def test_no_match_design_emits_zero_match_response_events(
    sim_runs: dict[str, RunOutcome],
) -> None:
    ctrl_db = sim_runs["control"].database
    lose_db = sim_runs["lose_for_new_hires"].database

    ctrl_up = _rows(
        ctrl_db,
        f"""
        SELECT COUNT(*) FROM fct_yearly_events
        WHERE event_type = 'deferral_match_response'
          AND employee_id IN ({_sql_in(NEW_LOW_IDS)})
          AND event_details LIKE '%upward%'
        """,
    )[0][0]
    ctrl_down = _rows(
        ctrl_db,
        f"""
        SELECT COUNT(*) FROM fct_yearly_events
        WHERE event_type = 'deferral_match_response'
          AND employee_id IN ({_sql_in(NEW_HIGH_IDS)})
          AND event_details LIKE '%downward%'
        """,
    )[0][0]
    assert ctrl_up == len(NEW_LOW_IDS)
    assert ctrl_down == len(NEW_HIGH_IDS)

    no_match_mr = _rows(
        lose_db,
        """
        SELECT employee_id, simulation_year, event_details
        FROM fct_yearly_events
        WHERE event_type = 'deferral_match_response'
          AND plan_design_id = 'no_match_keep_core'
        """,
    )
    assert no_match_mr == []


def test_no_match_design_has_no_voluntary_match_magnet_pull(
    sim_runs: dict[str, RunOutcome],
) -> None:
    ctrl_db = sim_runs["control"].database
    lose_db = sim_runs["lose_for_new_hires"].database
    ids_sql = _sql_in(NEW_UNENROLLED_IDS)
    vol_sql = f"""
        SELECT employee_id, simulation_year, CAST(employee_deferral_rate AS DOUBLE)
        FROM fct_yearly_events
        WHERE event_type = 'enrollment'
          AND event_category = 'voluntary_enrollment'
          AND employee_id IN ({ids_sql})
          AND compensation_amount < 50000
    """
    ctrl_snapped = _rows(ctrl_db, vol_sql)
    assert ctrl_snapped
    assert all(rate == pytest.approx(0.05) for _, _, rate in ctrl_snapped)

    lose_unsnapped = _rows(lose_db, vol_sql)
    assert len(lose_unsnapped) == len(ctrl_snapped)
    for emp_id, year, rate in lose_unsnapped:
        expected = 0.03 if year == START_YEAR else 0.04
        assert rate == pytest.approx(expected), (emp_id, year, rate, expected)

    ceilings = _rows(
        lose_db,
        """
        SELECT CAST(match_magnet_ceiling AS DOUBLE)
        FROM int_voluntary_enrollment_decision
        WHERE plan_design_id = 'no_match_keep_core'
        """,
    )
    assert ceilings
    assert all(value == 0.0 for (value,) in ceilings)


def test_control_existing_cohort_is_unchanged_when_another_design_uses_none(
    sim_runs: dict[str, RunOutcome],
) -> None:
    ctrl_db = sim_runs["control"].database
    lose_db = sim_runs["lose_for_new_hires"].database
    cols = (
        "employee_id, simulation_year, plan_design_id, employment_status, "
        "current_deferral_rate, ytd_contributions, eligible_for_core, "
        "employer_core_amount, eligible_for_match, employer_match_amount"
    )
    with duckdb.connect() as conn:
        conn.execute(f"ATTACH '{ctrl_db}' AS ctrl (READ_ONLY)")
        conn.execute(f"ATTACH '{lose_db}' AS lose (READ_ONLY)")
        diff_a = conn.execute(f"""
            SELECT {cols} FROM ctrl.fct_workforce_snapshot
            WHERE plan_design_id = 'existing'
            EXCEPT
            SELECT {cols} FROM lose.fct_workforce_snapshot
            WHERE plan_design_id = 'existing'
            """).fetchall()
        diff_b = conn.execute(f"""
            SELECT {cols} FROM lose.fct_workforce_snapshot
            WHERE plan_design_id = 'existing'
            EXCEPT
            SELECT {cols} FROM ctrl.fct_workforce_snapshot
            WHERE plan_design_id = 'existing'
            """).fetchall()
    assert diff_a == []
    assert diff_b == []


# ---------------------------------------------------------------------------
# (b) Direction 2: new hires gain core & match; hire-date cutoff precedence
# ---------------------------------------------------------------------------


def test_existing_none_design_precedes_hire_date_cutoff_and_suppresses_match_behavior(
    sim_runs: dict[str, RunOutcome],
) -> None:
    db = sim_runs["gain_for_new_hires_with_cutoffs"].database
    existing_ids = _sql_in(EARLY_2012_IDS + EXIST_LOW_IDS + EXIST_HIGH_IDS)
    rows = _rows(
        db,
        f"""
        SELECT s.plan_design_id, s.eligible_for_core, e.core_eligibility_reason,
               CAST(s.employer_core_amount AS DOUBLE),
               s.eligible_for_match, e.match_eligibility_reason,
               CAST(s.employer_match_amount AS DOUBLE),
               CAST(s.ytd_contributions AS DOUBLE)
        FROM fct_workforce_snapshot s
        JOIN int_employer_eligibility e
          ON e.employee_id = s.employee_id AND e.simulation_year = s.simulation_year
        WHERE s.employee_id IN ({existing_ids}) AND s.employment_status = 'active'
        """,
    )
    assert rows
    for row in rows:
        assert row[0] == "existing_none"
        assert (row[1], row[2], row[3]) == (False, "design_excluded", 0.0)
        assert (row[4], row[5], row[6]) == (False, "design_excluded", 0.0)
        assert row[7] > 0.0

    existing_mr = _rows(
        db,
        """
        SELECT COUNT(*) FROM fct_yearly_events
        WHERE event_type = 'deferral_match_response'
          AND plan_design_id = 'existing_none'
        """,
    )[0][0]
    assert existing_mr == 0

    existing_vol = _rows(
        db,
        f"""
        SELECT employee_id, simulation_year, CAST(employee_deferral_rate AS DOUBLE)
        FROM fct_yearly_events
        WHERE event_type = 'enrollment'
          AND event_category = 'voluntary_enrollment'
          AND employee_id IN ({_sql_in(EXIST_UNENROLLED_IDS)})
          AND compensation_amount < 50000
        """,
    )
    assert existing_vol
    for emp_id, year, rate in existing_vol:
        expected = 0.03 if year == START_YEAR else 0.04
        assert rate == pytest.approx(expected), (emp_id, year, rate, expected)


def test_hire_date_cutoff_preserved_when_new_hire_design_offers_benefits(
    sim_runs: dict[str, RunOutcome],
) -> None:
    db = sim_runs["gain_for_new_hires_with_cutoffs"].database
    mid_rows = _rows(
        db,
        f"""
        SELECT s.plan_design_id, s.eligible_for_core, e.core_eligibility_reason,
               CAST(s.employer_core_amount AS DOUBLE),
               s.eligible_for_match, e.match_eligibility_reason,
               CAST(s.employer_match_amount AS DOUBLE)
        FROM fct_workforce_snapshot s
        JOIN int_employer_eligibility e
          ON e.employee_id = s.employee_id AND e.simulation_year = s.simulation_year
        WHERE s.employee_id IN ({_sql_in(MID_2018_IDS)})
          AND s.employment_status = 'active'
        """,
    )
    assert mid_rows
    for row in mid_rows:
        assert row[0] == "new_hires_gain"
        assert (row[1], row[2], row[3]) == (False, "hired_before_cutoff", 0.0)
        assert (row[4], row[5], row[6]) == (False, "hired_before_cutoff", 0.0)


def test_new_hires_gain_core_match_and_match_behavior(
    sim_runs: dict[str, RunOutcome],
) -> None:
    db = sim_runs["gain_for_new_hires_with_cutoffs"].database
    gained_rows = _rows(
        db,
        f"""
        SELECT s.plan_design_id, s.eligible_for_core, e.core_eligibility_reason,
               CAST(s.employer_core_amount AS DOUBLE),
               s.eligible_for_match, CAST(s.employer_match_amount AS DOUBLE)
        FROM fct_workforce_snapshot s
        JOIN int_employer_eligibility e
          ON e.employee_id = s.employee_id AND e.simulation_year = s.simulation_year
        WHERE s.employee_id IN ({_sql_in(NEW_LOW_IDS + NEW_HIGH_IDS)})
          AND s.employment_status = 'active'
        """,
    )
    assert gained_rows
    for row in gained_rows:
        assert row[0] == "new_hires_gain"
        assert (row[1], row[2]) == (True, "eligible")
        assert row[3] > 0.0
        assert row[4] is True
        assert row[5] > 0.0

    gained_mr = _rows(
        db,
        f"""
        SELECT COUNT(*) FROM fct_yearly_events
        WHERE event_type = 'deferral_match_response'
          AND employee_id IN ({_sql_in(NEW_LOW_IDS + NEW_HIGH_IDS)})
        """,
    )[0][0]
    assert gained_mr == len(NEW_LOW_IDS) + len(NEW_HIGH_IDS)

    gained_vol = _rows(
        db,
        f"""
        SELECT CAST(employee_deferral_rate AS DOUBLE)
        FROM fct_yearly_events
        WHERE event_type = 'enrollment'
          AND event_category = 'voluntary_enrollment'
          AND employee_id IN ({_sql_in(NEW_UNENROLLED_IDS)})
          AND compensation_amount < 50000
        """,
    )
    assert gained_vol
    assert all(rate == pytest.approx(0.05) for (rate,) in gained_vol)


# ---------------------------------------------------------------------------
# (c) Run-wide core_status: none and run-wide off precedence over designs
# ---------------------------------------------------------------------------


def test_run_wide_core_status_none_pays_zero_core_and_keeps_match(
    sim_runs: dict[str, RunOutcome],
) -> None:
    db = sim_runs["core_status_none"].database
    summary = _rows(
        db,
        """
        SELECT COUNT(*),
               SUM(CASE WHEN s.eligible_for_core THEN 1 ELSE 0 END),
               SUM(CASE WHEN e.core_eligibility_reason != 'design_excluded' THEN 1 ELSE 0 END),
               CAST(SUM(s.employer_core_amount) AS DOUBLE),
               SUM(CASE WHEN c.contribution_method != 'disabled' THEN 1 ELSE 0 END),
               CAST(SUM(s.employer_match_amount) AS DOUBLE)
        FROM fct_workforce_snapshot s
        JOIN int_employer_eligibility e
          ON e.employee_id = s.employee_id AND e.simulation_year = s.simulation_year
        JOIN int_employer_core_contributions c
          ON c.employee_id = s.employee_id AND c.simulation_year = s.simulation_year
        """,
    )[0]
    assert summary[0] > 0
    assert summary[1] == 0
    assert summary[2] == 0
    assert summary[3] == 0.0
    assert summary[4] == 0
    assert summary[5] > 0.0


def test_run_wide_off_overrides_active_per_design_formulas(
    sim_runs: dict[str, RunOutcome],
) -> None:
    db = sim_runs["run_wide_off_overrides"].database
    designs = _rows(
        db,
        """
        SELECT s.plan_design_id,
               COUNT(*),
               SUM(CASE WHEN s.eligible_for_core OR s.eligible_for_match THEN 1 ELSE 0 END),
               SUM(CASE WHEN e.core_eligibility_reason != 'design_excluded'
                          OR e.match_eligibility_reason != 'design_excluded' THEN 1 ELSE 0 END),
               CAST(SUM(s.employer_core_amount + s.employer_match_amount) AS DOUBLE)
        FROM fct_workforce_snapshot s
        JOIN int_employer_eligibility e
          ON e.employee_id = s.employee_id AND e.simulation_year = s.simulation_year
        GROUP BY s.plan_design_id
        ORDER BY s.plan_design_id
        """,
    )
    assert [row[0] for row in designs] == ["existing", "new_hires"]
    for _, count, any_elig, wrong_reason, total_paid in designs:
        assert count > 0
        assert any_elig == 0
        assert wrong_reason == 0
        assert total_paid == 0.0

    mr_count = _rows(
        db,
        "SELECT COUNT(*) FROM fct_yearly_events WHERE event_type = 'deferral_match_response'",
    )[0][0]
    assert mr_count == 0

    ceilings = _rows(
        db,
        "SELECT CAST(match_magnet_ceiling AS DOUBLE) FROM int_voluntary_enrollment_decision",
    )
    assert ceilings
    assert all(value == 0.0 for (value,) in ceilings)


# ---------------------------------------------------------------------------
# (d) Missing hire date interaction with design_excluded
# ---------------------------------------------------------------------------


def test_design_excluded_precedes_missing_hire_date_when_both_apply(
    sim_runs: dict[str, RunOutcome],
) -> None:
    db = sim_runs["missing_hire_interaction"].database
    rows = _rows(
        db,
        f"""
        SELECT s.employee_id, s.plan_design_id,
               s.eligible_for_core, e.core_eligibility_reason,
               CAST(s.employer_core_amount AS DOUBLE),
               s.eligible_for_match, e.match_eligibility_reason,
               CAST(s.employer_match_amount AS DOUBLE)
        FROM fct_workforce_snapshot s
        JOIN int_employer_eligibility e
          ON e.employee_id = s.employee_id AND e.simulation_year = s.simulation_year
        WHERE s.employee_id IN ({_sql_in(NULL_HIRE_IDS)})
        """,
    )
    assert len(rows) == len(NULL_HIRE_IDS)
    for row in rows:
        # NULL hire date falls into default_no_core_has_match:
        # core has family=none AND missing hire date -> design_excluded wins.
        # match has active formula AND missing hire date -> missing_hire_date stays.
        assert row[1] == "default_no_core_has_match"
        assert row[2] is False
        assert row[3] == "design_excluded"
        assert row[4] == 0.0
        assert row[5] is False
        assert row[6] == "missing_hire_date"
        assert row[7] == 0.0
