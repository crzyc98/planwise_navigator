"""Isolated multi-year simulation of auto-enrollment at the minimum age (#1464).

One 2025-2027 run with scope New Hires Only, a 2024-07-01 cutoff, minimum age 21
and immediate entry. Voluntary enrollment is switched off, so everyone hired on or
after the cutoff and still active must be auto-enrolled in the year they reach 21.
"""

from __future__ import annotations

from collections import defaultdict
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

START_YEAR, END_YEAR = 2025, 2027
CUTOFF = date(2024, 7, 1)
BEFORE_CUTOFF = date(2024, 6, 30)
MINIMUM_AGE = 21
ACQUISITION_YEARS = (2025, 2026)
COHORT_SIZE = 20
# Census ages are measured at 2024-12-31 and used unchanged in the first year.
CENSUS_AGE_YEAR = 2024
# cohort: (age in the first simulated year, hire date, census deferral rate)
CENSUS_COHORTS: dict[str, tuple[int, date, float]] = {
    "AFTER_20": (20, CUTOFF, 0.0),
    "AFTER_19": (19, CUTOFF, 0.0),
    "BEFORE_20": (20, BEFORE_CUTOFF, 0.0),
    "ENROLLED_20": (20, CUTOFF, 0.05),
}


def _write_census(path: Path) -> None:
    """Add the under-21 cohorts, cloned from one non-participant, to the census."""
    with duckdb.connect() as conn:
        conn.read_csv(str(CENSUS_CSV)).create("census")
        for index, (cohort, (age, hired, rate)) in enumerate(CENSUS_COHORTS.items()):
            conn.execute(
                """
                INSERT INTO census
                SELECT template.* REPLACE (
                  printf('%s_%02d', $cohort, n) AS employee_id,
                  printf('999-90-%04d', $first_ssn + n) AS employee_ssn,
                  $born::DATE AS employee_birth_date,
                  $hired::DATE AS employee_hire_date,
                  $hired::DATE AS eligibility_entry_date,
                  $rate AS employee_deferral_rate)
                FROM (SELECT * FROM census WHERE employee_deferral_rate = 0
                        AND active AND employee_termination_date IS NULL
                      ORDER BY employee_id LIMIT 1) template,
                  range($size) AS clones(n)
                """,
                {
                    "cohort": cohort,
                    "first_ssn": index * COHORT_SIZE,
                    "born": date(CENSUS_AGE_YEAR - age, 6, 15),
                    "hired": hired,
                    "rate": rate,
                    "size": COHORT_SIZE,
                },
            )
        conn.table("census").write_parquet(str(path))


def _config(census: Path) -> dict[str, Any]:
    raw: dict[str, Any] = yaml.safe_load(CONFIG_YAML.read_text())
    raw["scenario_id"] = "auto_enrollment_minimum_age"
    raw["simulation"].update(start_year=START_YEAR, end_year=END_YEAR)
    raw["setup"]["census_parquet_path"] = str(census)
    raw["plan_eligibility"]["minimum_age"] = MINIMUM_AGE
    # Ordinary simulated hires are never under 21 (#1174). Acquired members copy
    # the ages of existing staff, so they are the simulated hires who can be 20.
    raw["workforce"]["acquisitions"] = [
        {"id": f"y{year}", "headcount": 100, "effective_date": f"{year}-06-01"}
        for year in ACQUISITION_YEARS
    ]
    raw["enrollment"]["auto_enrollment"].update(
        scope="new_hires_only",
        hire_date_cutoff=CUTOFF.isoformat(),
        opt_out_rates={"target": 0.4},
    )
    # Voluntary enrollment wins over auto-enrollment in the same year.
    raw["enrollment"]["voluntary_enrollment"] = {
        "base_rates_by_age": dict.fromkeys(
            ("young", "mid_career", "mature", "senior"), 0.0
        )
    }
    raw["enrollment"]["year_over_year_conversion"] = {"enabled": False}
    return raw


@pytest.fixture(scope="module")
def minimum_age_run_db(
    tmp_path_factory: pytest.TempPathFactory,
    shared_dev_database_guard: tuple[int, str] | None,
) -> Path:
    del shared_dev_database_guard  # asserts the shared dev DB is untouched
    root = tmp_path_factory.mktemp("auto-enrollment-minimum-age")
    census = root / "census.parquet"
    _write_census(census)
    config_path = root / "config.yaml"
    config_path.write_text(yaml.safe_dump(_config(census), sort_keys=False))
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


def _rows(database: Path, sql: str) -> list[tuple[Any, ...]]:
    with duckdb.connect(str(database), read_only=True) as conn:
        return conn.execute(sql).fetchall()


def _enrollments(database: Path) -> dict[str, list[tuple[int, str]]]:
    """(year, category) of every enrollment event, by employee."""
    enrollments: dict[str, list[tuple[int, str]]] = defaultdict(list)
    for employee, year, category in _rows(
        database,
        """SELECT employee_id, simulation_year, event_category
           FROM fct_yearly_events WHERE event_type = 'enrollment' ORDER BY ALL""",
    ):
        enrollments[employee].append((year, category))
    return enrollments


def _active(database: Path, year: int) -> set[str]:
    """Employees still active at the end of a year."""
    return {
        employee
        for (employee,) in _rows(
            database,
            f"""SELECT employee_id FROM fct_workforce_snapshot
                WHERE simulation_year = {year} AND employment_status = 'active'""",
        )
    }


def _cohort(cohort: str) -> set[str]:
    return {f"{cohort}_{n:02d}" for n in range(COHORT_SIZE)}


def _hired_at_20(database: Path, year: int) -> set[str]:
    return {
        employee
        for (employee,) in _rows(
            database,
            f"""SELECT employee_id FROM fct_yearly_events
                WHERE event_type = 'hire' AND employee_age = 20
                  AND simulation_year = {year}""",
        )
    }


def _assert_auto_enrolled_only_in(
    database: Path, employees: set[str], year: int
) -> None:
    enrollments = _enrollments(database)
    expected = [(year, "auto_enrollment")]
    active = employees & _active(database, year)
    assert active, "someone must reach the minimum age"
    assert {e: enrollments[e] for e in active if enrollments[e] != expected} == {}
    # Leavers may miss enrollment, but never get it in another year.
    assert all(enrollments[e] in ([], expected) for e in employees - active)


@pytest.mark.parametrize("cohort,year", [("AFTER_20", 2026), ("AFTER_19", 2027)])
def test_census_employees_are_auto_enrolled_the_year_they_reach_minimum_age(
    minimum_age_run_db: Path, cohort: str, year: int
) -> None:
    _assert_auto_enrolled_only_in(minimum_age_run_db, _cohort(cohort), year)


@pytest.mark.parametrize("hire_year", ACQUISITION_YEARS)
def test_simulated_hires_are_auto_enrolled_the_year_after_hire_at_20(
    minimum_age_run_db: Path, hire_year: int
) -> None:
    hires = _hired_at_20(minimum_age_run_db, hire_year)
    _assert_auto_enrolled_only_in(minimum_age_run_db, hires, hire_year + 1)


@pytest.mark.parametrize("cohort", ["BEFORE_20", "ENROLLED_20"])
def test_hired_before_cutoff_or_already_enrolled_is_never_auto_enrolled(
    minimum_age_run_db: Path, cohort: str
) -> None:
    employees = _cohort(cohort)
    assert employees & _active(minimum_age_run_db, 2026), "someone must reach 21"
    assert employees & _enrollments(minimum_age_run_db).keys() == set()


def test_opt_outs_at_minimum_age_are_not_enrolled_again(
    minimum_age_run_db: Path,
) -> None:
    opted_out = {
        employee
        for (employee,) in _rows(
            minimum_age_run_db,
            """SELECT employee_id FROM fct_yearly_events
               WHERE event_category = 'enrollment_opt_out'
                 AND employee_id LIKE 'AFTER_20_%'""",
        )
    }
    assert opted_out & _active(minimum_age_run_db, 2027)
    enrollments = _enrollments(minimum_age_run_db)
    assert {e for e in opted_out if enrollments[e] != [(2026, "auto_enrollment")]} == (
        set()
    )


def test_nobody_is_enrolled_below_minimum_age(minimum_age_run_db: Path) -> None:
    assert _hired_at_20(minimum_age_run_db, 2026), "ineligible hires must exist"
    assert (
        _rows(
            minimum_age_run_db,
            f"""SELECT employee_id, simulation_year FROM fct_yearly_events
                WHERE event_type = 'enrollment' AND employee_age < {MINIMUM_AGE}""",
        )
        == []
    )
