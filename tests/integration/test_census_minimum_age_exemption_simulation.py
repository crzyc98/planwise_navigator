"""Census employees are exempt from the plan's minimum age (#1474).

Two-year runs with minimum age 21 and a 90-day waiting period, for both
auto-enrollment scopes with quarterly and immediate entry.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from tests.fixtures.census_cohorts import (
    START_YEAR,
    CensusCohort,
    assert_auto_enrolled_only_in,
    base_config,
    cohort_ids,
    rows,
    simulate,
    write_census,
)

pytestmark = [pytest.mark.integration, pytest.mark.multi_year_invariants]

WAITING_DAYS = 90
# Cohort: first eligible date for each entry-date frequency. Both cohorts are
# still under 21 when they become eligible.
CENSUS_COHORTS = {
    "PAST_WAIT_20": CensusCohort(20, date(2024, 7, 1)),
    "IN_WAIT_19": CensusCohort(19, date(2024, 12, 1)),
}
ELIGIBLE_ON = {
    ("PAST_WAIT_20", "immediate"): date(2024, 9, 29),
    ("PAST_WAIT_20", "quarterly"): date(2024, 10, 1),
    ("IN_WAIT_19", "immediate"): date(2025, 3, 1),
    ("IN_WAIT_19", "quarterly"): date(2025, 4, 1),
}


@pytest.mark.parametrize("scope", ["all_eligible_employees", "new_hires_only"])
@pytest.mark.parametrize("entry", ["immediate", "quarterly"])
def test_waiting_period_alone_decides_census_eligibility(
    tmp_path: Path,
    shared_dev_database_guard: tuple[int, str] | None,
    entry: str,
    scope: str,
) -> None:
    del shared_dev_database_guard  # asserts the shared dev DB is untouched
    census = tmp_path / "census.parquet"
    write_census(census, CENSUS_COHORTS)
    raw = base_config(census, f"census_exemption_{scope}_{entry}", START_YEAR + 1)
    raw["plan_eligibility"]["minimum_age"] = 21
    raw["eligibility"].update(
        waiting_period_days=WAITING_DAYS, entry_date_frequency=entry
    )
    raw["enrollment"]["auto_enrollment"].update(
        scope=scope, hire_date_cutoff="2024-01-01"
    )
    database = simulate(tmp_path, raw)

    for cohort in CENSUS_COHORTS:
        assert_auto_enrolled_only_in(database, cohort_ids(cohort), START_YEAR)
        assert (
            set(
                rows(
                    database,
                    f"""SELECT effective_date::DATE,
                           (event_details::JSON ->> 'minimum_age')::INTEGER
                    FROM fct_yearly_events
                    WHERE event_type = 'eligibility'
                      AND employee_id LIKE '{cohort}_%'""",
                )
            )
            == {(ELIGIBLE_ON[cohort, entry], 0)}
        )
