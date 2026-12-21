"""Isolated multi-year simulation tests for partial-hour workforces and entry dates.

Models the ARC plan design comparison over 2025-2027 using a synthetic census
that supplies annual ``hours_worked`` (no ``scheduled_hours_per_week``):

- **Baseline ARC:** hired >= 2012-01-01, age 20.5 + 6 months service prior to
  Jan 1 entry (``entry_date_frequency: annual``), 1,000 annual hours + active EOY.
- **Proposed ARC:** hired >= 2012-01-01, 600 entry hours prior to Jan 1 entry
  (``entry_date_frequency: annual``), 600 annual hours + active EOY.

Both runs configure an empirical ``new_hire_hours_distribution`` with
``scale_new_hire_pay_by_hours: true`` and verify census hours persistence,
simulated partial-hour hires with scaled pay, and exact entry-date + hours
eligibility deltas across all 3 years.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Iterator

import duckdb
import pytest
import yaml

from planalign_orchestrator.config import SimulationConfig, load_simulation_config
from tests.fixtures.invariant_simulation import (
    CONFIG_YAML,
    SimulationRun,
    _execute,
    require_successful_run,
)

pytest_plugins = ("tests.fixtures.invariant_simulation",)
pytestmark = [pytest.mark.integration, pytest.mark.edge_config_matrix]


def _write_hours_census(path: Path) -> Path:
    """Create a synthetic census parquet with hours_worked (no scheduled_hours_per_week)."""
    rows: list[tuple[Any, ...]] = []
    # 60 Full-time employees (2,080 hrs/yr, hired 2018-03-01)
    for i in range(60):
        rows.append(
            (
                f"EMP_FT_{i:03d}",
                f"SSN-10000{i:04d}",
                "1985-04-15",
                "2018-03-01",
                None,
                65000.0,
                True,
                0.05,
                2080.0,
            )
        )
    # 20 Part-time employees in 600-999 hr band (750 hrs/yr, hired 2020-02-01)
    for i in range(20):
        rows.append(
            (
                f"EMP_PT750_{i:03d}",
                f"SSN-10010{i:04d}",
                "1990-06-10",
                "2020-02-01",
                None,
                22000.0,
                True,
                0.03,
                750.0,
            )
        )
    # 15 Low-hour part-time employees (<500 hrs/yr, 300 hrs/yr, hired 2021-01-15)
    for i in range(15):
        rows.append(
            (
                f"EMP_PT300_{i:03d}",
                f"SSN-10020{i:04d}",
                "1992-08-20",
                "2021-01-15",
                None,
                9000.0,
                True,
                0.0,
                300.0,
            )
        )
    # 5 Census-year mid-year hires (hired 2024-08-01, worked 860 hrs in ~5 mo -> FT)
    for i in range(5):
        rows.append(
            (
                f"EMP_AUG24_{i:03d}",
                f"SSN-10030{i:04d}",
                "1991-03-10",
                "2024-08-01",
                None,
                27000.0,
                True,
                0.04,
                860.0,
            )
        )
    # 5 Young employees born 2005-08-01 (age 19.4 on 2025-01-01, 20.4 on 2026-01-01, 21.4 on 2027-01-01)
    for i in range(5):
        rows.append(
            (
                f"EMP_YOUNG_{i:03d}",
                f"SSN-10040{i:04d}",
                "2005-08-01",
                "2024-02-01",
                None,
                50000.0,
                True,
                0.03,
                2080.0,
            )
        )
    # 5 Pre-2012 grandfathered hires (excluded by hired_on_or_after: 2012-01-01)
    for i in range(5):
        rows.append(
            (
                f"EMP_PRE12_{i:03d}",
                f"SSN-10050{i:04d}",
                "1975-01-10",
                "2010-05-01",
                None,
                80000.0,
                True,
                0.06,
                2080.0,
            )
        )
    # B2 boundary cohort: exact 1,000 hours (must PASS Baseline 1,000-hr test)
    for i in range(4):
        rows.append(
            (
                f"EMP_EXACT1000_{i:03d}",
                f"SSN-10060{i:04d}",
                "1988-05-10",
                "2020-01-15",
                None,
                30000.0,
                True,
                0.04,
                1000.0,
            )
        )
    # B2 boundary cohort: 599.9 hours (must FAIL Proposed 600-hr test)
    for i in range(4):
        rows.append(
            (
                f"EMP_5999_{i:03d}",
                f"SSN-10070{i:04d}",
                "1989-07-12",
                "2020-01-15",
                None,
                18000.0,
                True,
                0.03,
                599.9,
            )
        )
    # B3 cohort: Sep 18, 2024 hire who actually worked 600 hrs in 2024
    # (must enter Proposed ARC on Jan 1, 2025, not delayed to Jan 1, 2026)
    for i in range(4):
        rows.append(
            (
                f"EMP_SEP24_600_{i:03d}",
                f"SSN-10080{i:04d}",
                "1990-02-20",
                "2024-09-18",
                None,
                20000.0,
                True,
                0.04,
                600.0,
            )
        )

    with duckdb.connect(":memory:") as conn:
        conn.execute("""
            CREATE TABLE census (
              employee_id VARCHAR,
              employee_ssn VARCHAR,
              employee_birth_date DATE,
              employee_hire_date DATE,
              employee_termination_date DATE,
              employee_gross_compensation DOUBLE,
              active BOOLEAN,
              employee_deferral_rate DOUBLE,
              hours_worked DOUBLE
            )
        """)
        conn.executemany("INSERT INTO census VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
        conn.execute(f"COPY census TO '{path}' (FORMAT PARQUET)")
    return path


def _build_config(
    census_parquet: Path,
    yaml_path: Path,
    *,
    scenario_id: str,
    core_eligibility: dict[str, Any],
) -> SimulationConfig:
    raw = yaml.safe_load(CONFIG_YAML.read_text())
    raw["scenario_id"] = scenario_id
    raw["simulation"]["start_year"] = 2025
    raw["simulation"]["end_year"] = 2027
    raw["simulation"]["target_growth_rate"] = 0.08
    raw["setup"]["census_parquet_path"] = str(census_parquet)
    raw["workforce"]["total_termination_rate"] = 0.06
    raw["workforce"]["new_hire_termination_rate"] = 0.10
    raw["workforce"]["new_hire_hours_distribution"] = [
        {"annual_hours": 300.0, "weight": 0.15, "pay_factor": 0.15, "label": "0-499"},
        {"annual_hours": 750.0, "weight": 0.25, "pay_factor": 0.35, "label": "600-999"},
        {"annual_hours": 2080.0, "weight": 0.60, "pay_factor": 1.00, "label": "2000+"},
    ]
    raw["workforce"]["scale_new_hire_pay_by_hours"] = True
    raw["employer_core_contribution"] = {
        "enabled": True,
        "status": "flat",
        "contribution_rate": 0.03,
        "eligibility": core_eligibility,
    }
    yaml_path.write_text(yaml.safe_dump(raw, sort_keys=False))
    return load_simulation_config(yaml_path, env_overrides=False)


@pytest.fixture(scope="module")
def arc_runs(
    tmp_path_factory: pytest.TempPathFactory,
    shared_dev_db_signature: tuple[int, str] | None,
) -> Iterator[tuple[SimulationRun, SimulationRun]]:
    del shared_dev_db_signature
    root = tmp_path_factory.mktemp("arc-partial-hours-entry-dates")
    census = _write_hours_census(root / "census.parquet")

    baseline_cfg = _build_config(
        census,
        root / "baseline.yaml",
        scenario_id="arc_baseline",
        core_eligibility={
            "minimum_tenure_years": 0,
            "minimum_age": 20.5,
            "waiting_period_months": 6,
            "entry_date_frequency": "annual",
            "minimum_hours_annual": 1000,
            "require_active_at_year_end": True,
            "allow_new_hires": True,
            "hired_on_or_after": "2012-01-01",
        },
    )
    proposed_cfg = _build_config(
        census,
        root / "proposed.yaml",
        scenario_id="arc_proposed",
        core_eligibility={
            "minimum_tenure_years": 0,
            "entry_hours_threshold": 600,
            "entry_hours_period": "annual",
            "entry_date_frequency": "annual",
            "minimum_hours_annual": 600,
            "require_active_at_year_end": True,
            "allow_new_hires": True,
            "hired_on_or_after": "2012-01-01",
        },
    )

    baseline = _execute(root / "baseline.duckdb", census, baseline_cfg)
    proposed = _execute(root / "proposed.duckdb", census, proposed_cfg)
    yield baseline, proposed


def test_both_runs_succeed(arc_runs: tuple[SimulationRun, SimulationRun]) -> None:
    baseline, proposed = arc_runs
    require_successful_run(baseline)
    require_successful_run(proposed)


def test_census_hours_worked_and_new_hire_bands_persist(
    arc_runs: tuple[SimulationRun, SimulationRun],
) -> None:
    baseline, _ = arc_runs
    require_successful_run(baseline)
    with duckdb.connect(str(baseline.database), read_only=True) as conn:
        # Existing 750-hr and 300-hr census employees keep their hours across all years.
        pt750_hours = conn.execute("""
            SELECT DISTINCT annual_hours_worked
            FROM fct_workforce_snapshot
            WHERE employee_id LIKE 'EMP_PT750_%'
              AND employment_status = 'active'
        """).fetchall()
        assert pt750_hours
        assert all(740 <= row[0] <= 760 for row in pt750_hours)

        pt300_hours = conn.execute("""
            SELECT DISTINCT annual_hours_worked
            FROM fct_workforce_snapshot
            WHERE employee_id LIKE 'EMP_PT300_%'
              AND employment_status = 'active'
        """).fetchall()
        assert pt300_hours
        assert all(295 <= row[0] <= 305 for row in pt300_hours)

        # Simulated new hires span all 3 bands AND part-time hires have lower avg pay than FT.
        nh_bands = conn.execute("""
            SELECT
              CASE
                WHEN scheduled_hours_per_week < 10 THEN 'low'
                WHEN scheduled_hours_per_week < 25 THEN 'mid'
                ELSE 'ft'
              END AS band,
              COUNT(*) AS n,
              AVG(full_year_equivalent_compensation) AS avg_pay
            FROM int_workforce_state_accumulator
            WHERE employee_id LIKE 'NH_%'
              AND simulation_year = 2027
            GROUP BY 1
        """).fetchall()
        by_band = {row[0]: (row[1], row[2]) for row in nh_bands}
        assert set(by_band) == {"low", "mid", "ft"}
        assert by_band["low"][1] < by_band["mid"][1] < by_band["ft"][1]


def test_baseline_vs_proposed_arc_eligibility_rules(
    arc_runs: tuple[SimulationRun, SimulationRun],
) -> None:
    baseline, proposed = arc_runs
    require_successful_run(baseline)
    require_successful_run(proposed)

    with (
        duckdb.connect(str(baseline.database), read_only=True) as bconn,
        duckdb.connect(str(proposed.database), read_only=True) as pconn,
    ):
        # 1. Existing 750-hr staff: $0 core in Baseline (1,000 hrs), positive core in Proposed (600 hrs).
        b_pt750 = bconn.execute("""
            SELECT COUNT(*) FILTER (WHERE eligible_for_core), SUM(employer_core_amount)
            FROM fct_workforce_snapshot
            WHERE employee_id LIKE 'EMP_PT750_%' AND employment_status = 'active'
        """).fetchone()
        p_pt750 = pconn.execute("""
            SELECT COUNT(*) FILTER (WHERE eligible_for_core), SUM(employer_core_amount)
            FROM fct_workforce_snapshot
            WHERE employee_id LIKE 'EMP_PT750_%' AND employment_status = 'active'
        """).fetchone()
        assert b_pt750 is not None and p_pt750 is not None
        assert b_pt750[0] == 0 and float(b_pt750[1] or 0) == 0.0
        assert p_pt750[0] > 0 and float(p_pt750[1] or 0) > 0.0

        # 2. Existing 300-hr staff: $0 core in BOTH Baseline and Proposed.
        for conn in (bconn, pconn):
            pt300 = conn.execute("""
                SELECT COUNT(*) FILTER (WHERE eligible_for_core), SUM(employer_core_amount)
                FROM fct_workforce_snapshot
                WHERE employee_id LIKE 'EMP_PT300_%' AND employment_status = 'active'
            """).fetchone()
            assert pt300 is not None
            assert pt300[0] == 0 and float(pt300[1] or 0) == 0.0

        # 3. Aug 2024 FT hires:
        #    - Baseline (6 mo -> Feb 1, 2025 -> Jan 1, 2026 entry): ineligible in 2025, eligible in 2026.
        #    - Proposed (600 hrs -> ~Nov 15, 2024 -> Jan 1, 2025 entry): eligible in BOTH 2025 and 2026!
        b_aug24_2025 = bconn.execute("""
            SELECT COUNT(*) FILTER (WHERE eligible_for_core),
                   COUNT(*) FILTER (WHERE core_eligibility_reason = 'before_entry_date')
            FROM int_employer_eligibility
            WHERE employee_id LIKE 'EMP_AUG24_%'
              AND simulation_year = 2025
              AND employment_status = 'active'
        """).fetchone()
        p_aug24_2025 = pconn.execute("""
            SELECT COUNT(*) FILTER (WHERE eligible_for_core)
            FROM int_employer_eligibility
            WHERE employee_id LIKE 'EMP_AUG24_%'
              AND simulation_year = 2025
              AND employment_status = 'active'
        """).fetchone()
        assert b_aug24_2025 is not None and p_aug24_2025 is not None
        assert b_aug24_2025[0] == 0 and b_aug24_2025[1] > 0
        assert p_aug24_2025[0] > 0

        # 4. Young census employees (born 2005-08-01, age 20.5 on 2026-02-01 -> Jan 1, 2027 entry):
        #    ineligible in 2025 & 2026 under Baseline (minimum_age: 20.5), eligible in 2027.
        b_young = bconn.execute("""
            SELECT simulation_year,
                   COUNT(*) FILTER (WHERE eligible_for_core) AS elig,
                   COUNT(*) FILTER (WHERE core_eligibility_reason = 'insufficient_age') AS age_blocked
            FROM int_employer_eligibility
            WHERE employee_id LIKE 'EMP_YOUNG_%'
              AND employment_status = 'active'
            GROUP BY simulation_year
            ORDER BY simulation_year
        """).fetchall()
        young_by_yr = {row[0]: (row[1], row[2]) for row in b_young}
        if 2025 in young_by_yr:
            assert young_by_yr[2025][0] == 0 and young_by_yr[2025][1] > 0
        if 2026 in young_by_yr:
            assert young_by_yr[2026][0] == 0 and young_by_yr[2026][1] > 0
        if 2027 in young_by_yr:
            assert young_by_yr[2027][0] > 0

        # 5. Pre-2012 hires remain excluded in both runs.
        for conn in (bconn, pconn):
            pre12 = conn.execute("""
                SELECT COUNT(*) FILTER (WHERE eligible_for_core)
                FROM fct_workforce_snapshot
                WHERE employee_id LIKE 'EMP_PRE12_%'
            """).fetchone()
            assert pre12 is not None and pre12[0] == 0

        # 6. B2 exact boundary checks: 1,000 hrs passes Baseline; 599.9 hrs fails Proposed.
        b_exact1000 = bconn.execute("""
            SELECT COUNT(*) FILTER (WHERE eligible_for_core),
                   COUNT(*) FILTER (WHERE NOT eligible_for_core)
            FROM int_employer_eligibility
            WHERE employee_id LIKE 'EMP_EXACT1000_%'
              AND employment_status = 'active'
        """).fetchone()
        assert b_exact1000 is not None
        assert b_exact1000[0] > 0 and b_exact1000[1] == 0

        p_5999 = pconn.execute("""
            SELECT COUNT(*) FILTER (WHERE eligible_for_core)
            FROM int_employer_eligibility
            WHERE employee_id LIKE 'EMP_5999_%'
              AND employment_status = 'active'
        """).fetchone()
        assert p_5999 is not None and p_5999[0] == 0

        # 7. B3 actual census-year service: Sep 18, 2024 hire with 600 actual hrs enters Proposed in 2025.
        p_sep24 = pconn.execute("""
            SELECT COUNT(*) FILTER (WHERE eligible_for_core)
            FROM int_employer_eligibility
            WHERE employee_id LIKE 'EMP_SEP24_600_%'
              AND simulation_year = 2025
              AND employment_status = 'active'
        """).fetchone()
        assert p_sep24 is not None and p_sep24[0] > 0

        # 8. M1: Proposed has no minimum_age, so insufficient_age must NEVER be emitted.
        p_age_reasons = pconn.execute("""
            SELECT COUNT(*)
            FROM int_employer_eligibility
            WHERE core_eligibility_reason = 'insufficient_age'
        """).fetchone()
        assert p_age_reasons is not None and p_age_reasons[0] == 0

        # 9. Proposed total core cost is strictly higher than Baseline.
        b_cost = bconn.execute(
            "SELECT SUM(employer_core_amount) FROM fct_workforce_snapshot"
        ).fetchone()[0]
        p_cost = pconn.execute(
            "SELECT SUM(employer_core_amount) FROM fct_workforce_snapshot"
        ).fetchone()[0]
        assert float(p_cost) > float(b_cost)


def test_deferred_plan_entry_emits_auto_enrollment_and_midyear_match_prorates(
    tmp_path: Path,
    shared_dev_db_signature: tuple[int, str] | None,
) -> None:
    """End-to-end regression for H3 (deferred AE event emitted) and H1 (match dollars)."""
    del shared_dev_db_signature
    census = _write_hours_census(tmp_path / "census.parquet")
    raw = yaml.safe_load(CONFIG_YAML.read_text())
    raw["scenario_id"] = "deferred_ae_and_match_proration"
    raw["simulation"]["start_year"] = 2025
    raw["simulation"]["end_year"] = 2026
    raw["simulation"]["target_growth_rate"] = 0.12
    raw["setup"]["census_parquet_path"] = str(census)
    raw.setdefault("eligibility", {})["entry_date_frequency"] = "annual"
    raw["eligibility"]["waiting_period_days"] = 0
    ae = raw.setdefault("enrollment", {}).setdefault("auto_enrollment", {})
    ae["enabled"] = True
    ae["scope"] = "new_hires_only"
    ae["default_deferral_rate"] = 0.06
    ae.setdefault("opt_out_rates", {})["target"] = 0.0
    raw["employer_match"] = {
        "enabled": True,
        "apply_eligibility": True,
        "status": "tiered",
        "eligibility": {
            "minimum_tenure_years": 0,
            "minimum_hours_annual": 0,
            "require_active_at_year_end": False,
            "allow_new_hires": True,
            "waiting_period_months": 6,
            "entry_date_frequency": "semi_annual",
            "prorate_comp_from_entry_date": True,
        },
    }
    yaml_path = tmp_path / "deferred_ae.yaml"
    yaml_path.write_text(yaml.safe_dump(raw, sort_keys=False))
    cfg = load_simulation_config(yaml_path, env_overrides=False)

    run = _execute(tmp_path / "deferred_ae.duckdb", census, cfg)
    require_successful_run(run)

    with duckdb.connect(str(run.database), read_only=True) as conn:
        # H3: 2025 hires are deferred to Jan 1, 2026 under annual entry; they must get
        # 0 auto-enrollment events in 2025 and > 0 auto-enrollment events in 2026!
        ae_2025 = conn.execute("""
            SELECT COUNT(*)
            FROM fct_yearly_events
            WHERE employee_id LIKE 'NH_2025_%'
              AND simulation_year = 2025
              AND event_type = 'enrollment'
              AND event_category = 'auto_enrollment'
        """).fetchone()[0]
        ae_2026 = conn.execute("""
            SELECT COUNT(*)
            FROM fct_yearly_events
            WHERE employee_id LIKE 'NH_2025_%'
              AND simulation_year = 2026
              AND event_type = 'enrollment'
              AND event_category = 'auto_enrollment'
        """).fetchone()[0]
        assert ae_2025 == 0
        assert ae_2026 > 0

        # H1: H2-2025 hires enter the plan on 2026-01-01 (auto-enrolled Jan 15) and
        # enter match on 2026-07-01 (6 mo + semi-annual -> match_entry_proration_factor < 1).
        # Verify:
        #   1) We actually have mid-year prorated match recipients in 2026.
        #   2) Their match-window deferral_rate is NOT double-discounted by the H1/H2 split
        #      (it equals or exceeds the full-year effective rate from int_employee_contributions).
        #   3) Their eligible_compensation is strictly below full-year earned pay (prorated to H2).
        #   4) Their employer_match_amount matches tiered formula (100% up to 3% + 50% on next 2%)
        #      applied to post-entry eligible_compensation and post-entry deferral_rate.
        prorated_rows = conn.execute("""
            SELECT
              m.employee_id,
              m.eligible_compensation,
              ec.total_contribution_base_compensation,
              m.deferral_rate,
              ec.effective_annual_deferral_rate,
              m.employer_match_amount,
              m.irs_401a17_limit
            FROM int_employee_match_calculations m
            JOIN int_employer_eligibility e
              ON m.employee_id = e.employee_id
             AND m.simulation_year = e.simulation_year
            JOIN int_employee_contributions ec
              ON m.employee_id = ec.employee_id
             AND m.simulation_year = ec.simulation_year
            WHERE m.simulation_year = 2026
              AND e.eligible_for_match = TRUE
              AND e.match_entry_proration_factor < 1.0
              AND m.annual_deferrals > 0
              AND m.eligible_compensation > 0
              AND m.deferral_rate > 0
        """).fetchall()
        assert len(prorated_rows) > 0
        for (
            _emp_id,
            elig_comp,
            full_comp,
            match_rate,
            full_yr_rate,
            match_amt,
            irs_cap,
        ) in prorated_rows:
            assert float(elig_comp) < float(full_comp)
            assert float(match_rate) >= float(full_yr_rate) - 1e-4
            capped_comp = min(float(elig_comp), float(irs_cap))
            r = float(match_rate)
            expected_match = round(
                capped_comp * (min(r, 0.03) + 0.5 * max(0.0, min(r, 0.05) - 0.03)),
                2,
            )
            assert float(match_amt) == pytest.approx(expected_match, abs=0.50)
