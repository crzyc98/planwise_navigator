"""Isolated multi-year simulation of a mid-horizon auto-enrollment cutoff (#1459).

One 2025-2028 run with scope New Hires Only and a 2027-01-01 cutoff: 2025 and
2026 hires are never auto-enrolled but can enroll voluntarily, 2027 hires are
auto-enrolled, and the 2028 re-enrollment sweep still reaches earlier hires.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import duckdb
import pytest
import yaml

from planalign_orchestrator import ConstructionSpec, build_orchestrator
from planalign_orchestrator.config import load_simulation_config
from tests.fixtures.invariant_simulation import (
    CENSUS_CSV,
    CONFIG_YAML,
    _database_environment,
)

pytestmark = [pytest.mark.integration, pytest.mark.multi_year_invariants]

START_YEAR, END_YEAR = 2025, 2028
CUTOFF = date(2027, 1, 1)
# Every non-contributor is swept this year, so ordinary auto-enrollment is
# asserted on the years before it.
SWEEP_YEAR = 2028


@pytest.fixture(scope="module")
def cutoff_run_db(
    tmp_path_factory: pytest.TempPathFactory,
    shared_dev_database_guard: tuple[int, str] | None,
) -> Path:
    del shared_dev_database_guard  # asserts the shared dev DB is untouched
    root = tmp_path_factory.mktemp("auto-enrollment-cutoff")
    census = root / "census.parquet"
    with duckdb.connect() as conn:
        conn.read_csv(str(CENSUS_CSV)).write_parquet(str(census))
    raw = yaml.safe_load(CONFIG_YAML.read_text())
    raw["scenario_id"] = "auto_enrollment_cutoff"
    raw["simulation"].update(
        start_year=START_YEAR, end_year=END_YEAR, target_growth_rate=0.12
    )
    raw["setup"]["census_parquet_path"] = str(census)
    raw["enrollment"]["auto_enrollment"].update(
        scope="new_hires_only",
        hire_date_cutoff=CUTOFF.isoformat(),
        reenrollment_sweep={"enabled": True, "first_year": SWEEP_YEAR},
    )
    config_path = root / "config.yaml"
    config_path.write_text(yaml.safe_dump(raw, sort_keys=False))
    config = load_simulation_config(config_path, env_overrides=False)
    database = root / "sim.duckdb"
    with _database_environment(database):
        build_orchestrator(
            ConstructionSpec(
                config=config,
                database=database,
                dbt_artifacts_dir=root / "dbt",
                threads=1,
                entry_point="invariant_test",
                validation_mode=True,
            )
        ).orchestrator.execute_multi_year_simulation(
            start_year=START_YEAR, end_year=END_YEAR
        )
    return database


def _enrollments(database: Path, condition: str) -> list[tuple[Any, ...]]:
    """(hire date, simulation year) of each enrollment event matching a condition."""
    with duckdb.connect(str(database), read_only=True) as conn:
        return conn.execute(f"""
            WITH hires AS (
              SELECT employee_id, MIN(employee_hire_date)::DATE AS hire_date
              FROM fct_workforce_snapshot
              GROUP BY employee_id
            )
            SELECT hires.hire_date, e.simulation_year
            FROM fct_yearly_events e
            LEFT JOIN hires USING (employee_id)
            WHERE e.event_type = 'enrollment' AND {condition}
            """).fetchall()


def test_only_hires_on_or_after_the_cutoff_are_auto_enrolled(
    cutoff_run_db: Path,
) -> None:
    rows = _enrollments(
        cutoff_run_db,
        f"e.event_category = 'auto_enrollment' AND e.simulation_year < {SWEEP_YEAR}",
    )
    assert [row for row in rows if row[0] is None or row[0] < CUTOFF] == []
    assert [row for row in rows if row[1] == 2027], "2027 hires are in scope"


def test_excluded_2026_hires_can_enroll_voluntarily(cutoff_run_db: Path) -> None:
    rows = _enrollments(cutoff_run_db, "e.event_category = 'voluntary_enrollment'")
    assert [row for row in rows if row[0].year == 2026 and row[1] == 2026]


def test_sweep_still_reaches_employees_hired_before_the_cutoff(
    cutoff_run_db: Path,
) -> None:
    rows = _enrollments(cutoff_run_db, "e.event_details LIKE 'Re-enrollment sweep%'")
    assert [row for row in rows if row[0] < CUTOFF and row[1] == SWEEP_YEAR]
