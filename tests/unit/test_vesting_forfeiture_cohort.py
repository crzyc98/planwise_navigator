"""Cohort-filtered forfeitures match the gross cost they offset (issue #1462)."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock

import duckdb
import pytest

from planalign_api.models.employer_cost import ForfeiturePolicy
from planalign_api.models.vesting import (
    ScenarioForfeitureSeries,
    VestingScheduleConfig,
    VestingScheduleType,
)
from planalign_api.services.analytics_service import AnalyticsService
from planalign_api.services.cohort import Cohort
from planalign_api.services.report_snapshot_metrics import read_forfeiture_offsets
from planalign_api.services.vesting_service import VestingService

pytestmark = [pytest.mark.fast]

SCHEDULE = VestingScheduleConfig(
    schedule_type=VestingScheduleType.CLIFF_4_YEAR, name="4-Year Cliff"
)
POLICY = ForfeiturePolicy.OFFSET_EMPLOYER_CONTRIBUTIONS

DDL = """
    CREATE TABLE fct_workforce_snapshot (
        employee_id VARCHAR,
        simulation_year INTEGER,
        employment_status VARCHAR,
        employee_hire_date DATE,
        current_tenure INTEGER,
        tenure_band VARCHAR,
        annual_hours_worked INTEGER,
        is_enrolled_flag BOOLEAN,
        prorated_annual_compensation DOUBLE,
        prorated_annual_contributions DOUBLE,
        employer_match_amount DOUBLE,
        employer_core_amount DOUBLE,
        total_employer_contributions DOUBLE,
        current_deferral_rate DOUBLE
    )
"""

# (employee, hire date, last active year, employer dollars per active year).
# Starting-census terminations fall in 2026 and new-hire ones in 2027, so each
# cohort has a year with none. 'boundary' is hired on the cutoff itself.
EMPLOYEES = [
    ("old_leaver", "2023-05-01", 2025, 1000),
    ("old_stayer", "2015-01-01", 2028, 4000),
    ("boundary", "2025-01-01", 2026, 300),
    ("new_stayer", "2025-06-01", 2028, 2000),
]
YEARS = [2025, 2026, 2027, 2028]
UNDATED_LEAVER = ("undated", None, 2025, 500)


def _write_db(path: Path, employees: list[tuple[str, str | None, int, int]]) -> Path:
    with duckdb.connect(str(path)) as conn:
        conn.execute(DDL)
        conn.execute(
            "CREATE TABLE config_irs_limits AS "
            "SELECT y AS limit_year, 350000 AS compensation_limit "
            "FROM range(2025, 2029) t(y)"
        )
        for employee_id, hired, last_active, dollars in employees:
            for year in YEARS:
                if year > last_active + 1:
                    continue
                active = year <= last_active
                amount = dollars if active else 0
                conn.execute(
                    "INSERT INTO fct_workforce_snapshot VALUES "
                    "(?, ?, ?, ?, 1, '<2', 2080, TRUE, 50000, 1000, ?, 0, ?, 0.05)",
                    [
                        employee_id,
                        year,
                        "active" if active else "terminated",
                        hired,
                        amount,
                        amount,
                    ],
                )
    return path


@dataclass
class _Resolved:
    path: Path
    exists: bool = True


def _series(path: Path, cohort: Cohort) -> ScenarioForfeitureSeries:
    resolver = Mock()
    resolver.resolve.return_value = _Resolved(path)
    response = VestingService(Mock(), resolver).project_forfeitures(
        "ws", [("s", "S")], SCHEDULE, POLICY, cohort
    )
    return response.scenarios[0]


def _forfeited(path: Path, cohort: Cohort) -> dict[int, Decimal]:
    return {
        row.simulation_year: row.forfeited_amount for row in _series(path, cohort).years
    }


def _gross(path: Path, cohort: Cohort) -> dict[int, float | None]:
    summary = AnalyticsService(Mock(), Mock()).get_employer_cost_summary(
        path, "ws", "s", cohort
    )
    return {
        row.year: float(row.total_employer_cost) for row in summary.contribution_by_year
    }


@pytest.fixture
def dated_db(tmp_path: Path) -> Path:
    return _write_db(tmp_path / "dated.duckdb", EMPLOYEES)


@pytest.fixture
def undated_db(tmp_path: Path) -> Path:
    return _write_db(tmp_path / "undated.duckdb", [*EMPLOYEES, UNDATED_LEAVER])


@pytest.mark.parametrize("cohort", ["all", "new_hires", "baseline"])
def test_page_net_cost_equals_the_powerpoint_net_cost(
    undated_db: Path, cohort: Cohort
) -> None:
    gross = _gross(undated_db, cohort)
    report = read_forfeiture_offsets(undated_db, gross, SCHEDULE, POLICY, cohort)

    offsets = _series(undated_db, cohort).employer_cost_offsets
    assert [row.simulation_year for row in offsets] == YEARS
    measured = [row for row in offsets if row.basis_available]
    assert measured
    for row in measured:
        gross_cost = gross[row.simulation_year]
        assert gross_cost is not None and row.offset_amount is not None
        page_net = gross_cost - float(row.offset_amount)
        assert page_net == report[row.simulation_year].net_employer_cost


def test_each_cohort_forfeits_only_its_own_terminations(dated_db: Path) -> None:
    baseline = _forfeited(dated_db, "baseline")
    new_hires = _forfeited(dated_db, "new_hires")

    assert baseline == {2025: 0, 2026: 1000, 2027: 0, 2028: 0}
    # Hired on January 1 of the first simulated year is a new hire.
    assert new_hires == {2025: 0, 2026: 0, 2027: 600, 2028: 0}


def test_cohorts_sum_to_all_when_every_hire_date_is_present(dated_db: Path) -> None:
    everyone = _forfeited(dated_db, "all")
    baseline = _forfeited(dated_db, "baseline")
    new_hires = _forfeited(dated_db, "new_hires")

    assert {year: baseline[year] + new_hires[year] for year in YEARS} == everyone


def test_a_missing_hire_date_is_in_neither_cohort(
    dated_db: Path, undated_db: Path
) -> None:
    assert _forfeited(undated_db, "all")[2026] == 1500
    for cohort in ("baseline", "new_hires"):
        assert _forfeited(undated_db, cohort) == _forfeited(dated_db, cohort)


def test_offsets_apply_the_year_after_the_cohorts_own_terminations(
    dated_db: Path,
) -> None:
    offsets = {
        row.simulation_year: row
        for row in _series(dated_db, "new_hires").employer_cost_offsets
    }

    assert offsets[2025].basis_available is False
    # No new hire left in 2026: a measured zero, not a missing basis.
    assert offsets[2027].basis_available is True
    assert offsets[2027].offset_amount == 0
    assert offsets[2028].source_year == 2027
    assert offsets[2028].offset_amount == 600


def test_powerpoint_net_cost_goes_below_zero_like_the_page(dated_db: Path) -> None:
    # The 2026 forfeitures are recognized in 2027 and exceed that year's cost.
    offsets = _series(dated_db, "baseline").employer_cost_offsets
    row = next(item for item in offsets if (item.offset_amount or 0) > 0)
    year, gross = row.simulation_year, float(row.offset_amount) - 100.0
    report = read_forfeiture_offsets(
        dated_db, {year: gross}, SCHEDULE, POLICY, "baseline"
    )
    assert report[year].net_employer_cost == pytest.approx(-100.0)


def test_a_year_with_no_one_left_nets_the_leavers_from_zero(tmp_path: Path) -> None:
    employees = [row for row in EMPLOYEES if row[0] != "new_stayer"]
    path = _write_db(tmp_path / "emptied.duckdb", employees)

    # The last new hire leaves in 2027, so 2028 has an offset and no employees.
    page = _series(path, "new_hires")
    assert page.empty_cohort_years == [2028]
    assert _series(path, "all").empty_cohort_years == []

    gross = _gross(path, "new_hires")
    assert 2028 not in gross
    report = read_forfeiture_offsets(path, gross, SCHEDULE, POLICY, "new_hires")
    assert [year for year, item in report.items() if item.cohort_empty] == [2028]
    assert report[2028].net_employer_cost == pytest.approx(-600.0)


def test_a_year_without_an_irs_limit_is_not_an_empty_one(dated_db: Path) -> None:
    with duckdb.connect(str(dated_db)) as conn:
        conn.execute("DELETE FROM config_irs_limits WHERE limit_year = 2028")

    gross = _gross(dated_db, "new_hires")
    assert 2028 not in gross
    assert _series(dated_db, "new_hires").empty_cohort_years == []
    report = read_forfeiture_offsets(dated_db, gross, SCHEDULE, POLICY, "new_hires")
    assert report[2028].net_employer_cost is None
