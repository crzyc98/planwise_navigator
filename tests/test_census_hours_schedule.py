"""Census hours_worked -> scheduled_hours_per_week annualization tests."""

from __future__ import annotations

import duckdb
import pytest

from planalign_orchestrator.census_hourly_rate import hourly_rate_bounds
from tests.test_census_pay_basis import staging_ctes

pytestmark = pytest.mark.fast

LOW, HIGH = hourly_rate_bounds()

# Synthetic census year 2028 (leap year: 366 days).
ROWS = """
  ('explicit',   DATE '2020-01-01', 41600., NULL, 1000., 24.),
  ('pt_full',    DATE '2020-01-01', 15000., NULL, 780.,  NULL),
  ('low_pt',     DATE '2020-01-01', 6000.,  NULL, 300.,  NULL),
  ('overtime',   DATE '2020-01-01', 65000., NULL, 2350., NULL),
  ('zero_hours', DATE '2020-01-01', 0.,     NULL, 0.,    NULL),
  ('midyear_pt', DATE '2028-07-01', 7500.,  NULL, 390.,  NULL),
  ('short_hire', DATE '2028-12-20', 1200.,  NULL, 60.,   NULL),
  ('blank',      DATE '2020-01-01', 50000., NULL, NULL,  NULL)
"""


def _staged(basis: str = "earnings") -> dict[str, tuple]:
    dbt_vars = {
        "census_pay_basis": basis,
        "census_hourly_rate_min": LOW,
        "census_hourly_rate_max": HIGH,
    }
    with duckdb.connect(":memory:") as conn:
        conn.execute(f"""CREATE TABLE raw_data AS
          SELECT employee_id, employee_hire_date, NULL::DATE AS employee_termination_date,
            employee_gross_compensation, TRUE AS active, hourly_rate, hours_worked,
            CAST(scheduled_hours_per_week AS DECIMAL(5,2)) AS scheduled_hours_per_week,
            1 AS rn
          FROM (VALUES {ROWS}) t(employee_id, employee_hire_date,
            employee_gross_compensation, hourly_rate, hours_worked,
            scheduled_hours_per_week)""")
        rows = conn.execute(
            "WITH "
            + staging_ctes(dbt_vars).rstrip().removesuffix(",")
            + " SELECT employee_id, CAST(scheduled_hours_per_week AS DOUBLE),"
            " scheduled_hours_source, census_hourly_rate, census_hourly_rate_source"
            " FROM hours_schedule"
        ).fetchall()
    return {row[0]: row[1:] for row in rows}


@pytest.mark.parametrize("basis", ["earnings", "annual_rate"])
def test_hours_worked_backfills_scheduled_weekly_hours(basis: str) -> None:
    rows = _staged(basis)

    # Explicit scheduled_hours_per_week always wins over hours_worked.
    assert rows["explicit"][:2] == (pytest.approx(24.0), "scheduled_hours_per_week")
    # Full-year part-time: 780 / 52 = 15.00 hrs/wk, 300 / 52 = 5.77 hrs/wk.
    assert rows["pt_full"][:2] == (pytest.approx(15.0), "hours_worked_full_year")
    assert rows["low_pt"][:2] == (pytest.approx(5.77), "hours_worked_full_year")
    # Overtime above 2,080 hrs/yr caps derived weekly schedule at 40.00.
    assert rows["overtime"][:2] == (pytest.approx(40.0), "hours_worked_full_year")
    # Zero hours stays 0.00 (does not become NULL -> 40 hrs/wk downstream).
    assert rows["zero_hours"][:2] == (pytest.approx(0.0), "hours_worked_full_year")
    # Mid-year census hire: 390 * (366 / 184) / 52 = 14.92 hrs/wk.
    assert rows["midyear_pt"][:2] == (pytest.approx(14.92), "hours_worked_annualized")
    # Short census-year hire (< 30 days) falls back to median qualifying hire (14.92).
    assert rows["short_hire"][:2] == (pytest.approx(14.92), "hours_worked_hire_median")
    # Neither column provided stays NULL (backward compatible 40 hrs/wk fallback).
    assert rows["blank"][:2] == (None, None)


def test_hourly_rate_derivation_is_unaffected_by_hours_backfill() -> None:
    rows = _staged("earnings")
    # explicit has both hours_worked and scheduled_hours_per_week; hours_worked still wins for rate.
    assert rows["explicit"][2:] == (pytest.approx(41.6), "hours_worked")
    assert rows["pt_full"][2:] == (pytest.approx(15000.0 / 780.0), "hours_worked")
    assert rows["blank"][2:] == (None, None)
