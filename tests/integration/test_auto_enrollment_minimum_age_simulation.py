"""Isolated multi-year simulation of the plan's minimum age (#1464, #1474).

One 2025-2027 run with scope New Hires Only, a 2024-07-01 cutoff, minimum age 21
and immediate entry. The minimum age applies to employees the simulation adds:
they are auto-enrolled in the year they reach 21. Census employees are exempt.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from tests.fixtures.census_cohorts import (
    CensusCohort,
    active_at_year_end,
    assert_auto_enrolled_only_in,
    base_config,
    cohort_ids,
    enrollments,
    rows,
    simulate,
    write_census,
)

pytestmark = [pytest.mark.integration, pytest.mark.multi_year_invariants]

START_YEAR, END_YEAR = 2025, 2027
CUTOFF = date(2024, 7, 1)
BEFORE_CUTOFF = date(2024, 6, 30)
MINIMUM_AGE = 21
ACQUISITION_YEARS = (2025, 2026)
CENSUS_COHORTS = {
    "AFTER_20": CensusCohort(20, CUTOFF),
    "AFTER_19": CensusCohort(19, CUTOFF),
    "AFTER_18": CensusCohort(18, CUTOFF),
    "BEFORE_20": CensusCohort(20, BEFORE_CUTOFF),
    "ENROLLED_20": CensusCohort(20, CUTOFF, deferral_rate=0.05),
    "OVERRIDE_20": CensusCohort(20, CUTOFF, eligibility_override=False),
}


@pytest.fixture(scope="module")
def minimum_age_run_db(
    tmp_path_factory: pytest.TempPathFactory,
    shared_dev_database_guard: tuple[int, str] | None,
) -> Path:
    del shared_dev_database_guard  # asserts the shared dev DB is untouched
    root = tmp_path_factory.mktemp("auto-enrollment-minimum-age")
    census = root / "census.parquet"
    write_census(census, CENSUS_COHORTS)
    raw = base_config(census, "auto_enrollment_minimum_age", END_YEAR)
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
    return simulate(root, raw)


def _hired_at_20(database: Path, year: int) -> set[str]:
    return {
        employee
        for (employee,) in rows(
            database,
            f"""SELECT employee_id FROM fct_yearly_events
                WHERE event_type = 'hire' AND employee_age = 20
                  AND simulation_year = {year}""",
        )
    }


@pytest.mark.parametrize("cohort", ["AFTER_20", "AFTER_19", "AFTER_18"])
def test_census_employees_are_auto_enrolled_in_the_first_year_whatever_their_age(
    minimum_age_run_db: Path, cohort: str
) -> None:
    assert_auto_enrolled_only_in(minimum_age_run_db, cohort_ids(cohort), START_YEAR)


def test_census_employees_stay_exempt_in_later_years(minimum_age_run_db: Path) -> None:
    last_year = rows(
        minimum_age_run_db,
        f"""SELECT DISTINCT current_age, is_plan_eligible
            FROM int_plan_eligibility_determination
            WHERE employee_id LIKE 'AFTER_18_%' AND simulation_year = {END_YEAR}""",
    )
    assert last_year == [(20, True)]


@pytest.mark.parametrize("hire_year", ACQUISITION_YEARS)
def test_simulated_hires_are_auto_enrolled_the_year_after_hire_at_20(
    minimum_age_run_db: Path, hire_year: int
) -> None:
    hires = _hired_at_20(minimum_age_run_db, hire_year)
    assert_auto_enrolled_only_in(minimum_age_run_db, hires, hire_year + 1)


@pytest.mark.parametrize("cohort", ["BEFORE_20", "ENROLLED_20", "OVERRIDE_20"])
def test_out_of_scope_already_enrolled_or_ineligible_is_never_auto_enrolled(
    minimum_age_run_db: Path, cohort: str
) -> None:
    employees = cohort_ids(cohort)
    assert employees & active_at_year_end(minimum_age_run_db, 2026)
    assert employees & enrollments(minimum_age_run_db).keys() == set()


def test_eligibility_override_still_makes_a_census_employee_ineligible(
    minimum_age_run_db: Path,
) -> None:
    assert (
        rows(
            minimum_age_run_db,
            """SELECT employee_id FROM fct_yearly_events
               WHERE event_type = 'eligibility'
                 AND employee_id LIKE 'OVERRIDE_20_%'""",
        )
        == []
    )


def test_opt_outs_are_not_enrolled_again(minimum_age_run_db: Path) -> None:
    opted_out = {
        employee
        for (employee,) in rows(
            minimum_age_run_db,
            """SELECT employee_id FROM fct_yearly_events
               WHERE event_category = 'enrollment_opt_out'
                 AND employee_id LIKE 'AFTER_20_%'""",
        )
    }
    assert opted_out & active_at_year_end(minimum_age_run_db, 2027)
    events = enrollments(minimum_age_run_db)
    expected = [(START_YEAR, "auto_enrollment")]
    assert {e for e in opted_out if events[e] != expected} == set()


def test_no_simulated_hire_is_enrolled_below_minimum_age(
    minimum_age_run_db: Path,
) -> None:
    assert _hired_at_20(minimum_age_run_db, 2026), "ineligible hires must exist"
    assert (
        rows(
            minimum_age_run_db,
            f"""SELECT employee_id, simulation_year FROM fct_yearly_events
                WHERE event_type = 'enrollment' AND employee_age < {MINIMUM_AGE}
                  AND employee_id NOT IN (SELECT employee_id FROM stg_census_data)""",
        )
        == []
    )
