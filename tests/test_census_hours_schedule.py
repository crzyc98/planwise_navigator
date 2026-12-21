"""Census hours_worked -> scheduled_annual_hours & scheduled_hours_per_week tests."""

from __future__ import annotations

import duckdb
import pytest

from planalign_orchestrator.census_hourly_rate import hourly_rate_bounds
from tests.test_census_pay_basis import staging_ctes

pytestmark = pytest.mark.fast

LOW, HIGH = hourly_rate_bounds()

# Synthetic census year 2028 (leap year: 366 days).
ROWS = """
  ('explicit',    DATE '2020-01-01', 41600., NULL, 1000.,  24.),
  ('exact_1000',  DATE '2020-01-01', 20000., NULL, 1000.,  NULL),
  ('below_600',   DATE '2020-01-01', 12000., NULL, 599.9,  NULL),
  ('pt_full',     DATE '2020-01-01', 15000., NULL, 780.,   NULL),
  ('low_pt',      DATE '2020-01-01', 6000.,  NULL, 300.,   NULL),
  ('overtime',    DATE '2020-01-01', 65000., NULL, 2350.,  NULL),
  ('salaried_0',  DATE '2020-01-01', 80000., NULL, 0.,     NULL),
  ('midyear_pt',  DATE '2028-07-01', 7500.,  NULL, 390.,   NULL),
  ('short_hire',  DATE '2028-12-20', 1200.,  NULL, 60.,    NULL),
  ('dec28_zero',  DATE '2028-12-28', 0.,     NULL, 0.,     NULL),
  ('blank',       DATE '2020-01-01', 50000., NULL, NULL,   NULL)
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
            " scheduled_annual_hours, scheduled_hours_source,"
            " census_hourly_rate, census_hourly_rate_source, census_year"
            " FROM hours_schedule"
        ).fetchall()
    return {row[0]: row[1:] for row in rows}


@pytest.mark.parametrize("basis", ["earnings", "annual_rate"])
def test_hours_worked_backfills_full_precision_annual_hours(basis: str) -> None:
    rows = _staged(basis)

    # Explicit scheduled_hours_per_week wins and computes exact annual hours.
    assert rows["explicit"][:3] == (
        pytest.approx(24.0),
        pytest.approx(1248.0),
        "scheduled_hours_per_week",
    )
    # Exact 1,000 and 599.9 preserve full precision without 2-decimal weekly drift (B2).
    assert rows["exact_1000"][1] == pytest.approx(1000.0)
    assert rows["below_600"][1] == pytest.approx(599.9)
    assert rows["pt_full"][:3] == (
        pytest.approx(15.0),
        pytest.approx(780.0),
        "hours_worked_full_year",
    )
    assert rows["low_pt"][1] == pytest.approx(300.0)
    # Overtime caps derived annual hours at 2,080 (40.00 hrs/wk).
    assert rows["overtime"][:3] == (
        pytest.approx(40.0),
        pytest.approx(2080.0),
        "hours_worked_full_year",
    )
    # Salaried/exempt full-year 0-hour row is treated as missing (NULL -> default FT).
    assert rows["salaried_0"][:3] == (None, None, None)
    # Mid-year census hire: 390 * (366 / 184) = 775.76 hrs -> 14.92 hrs/wk.
    assert rows["midyear_pt"][0] == pytest.approx(14.92)
    assert rows["midyear_pt"][1] == pytest.approx(390.0 * 366.0 / 184.0)
    assert rows["midyear_pt"][2] == "hours_worked_annualized"
    # Short hire (<30 days) and Dec 28 0-hour hire fall back to median qualifying hire.
    assert rows["short_hire"][2] == "hours_worked_hire_median"
    assert rows["dec28_zero"][2] == "hours_worked_hire_median"
    assert rows["dec28_zero"][1] == pytest.approx(390.0 * 366.0 / 184.0)
    # Blank row stays NULL.
    assert rows["blank"][:3] == (None, None, None)
    assert rows["exact_1000"][5] == 2028


def test_hourly_rate_derivation_is_unaffected_by_hours_backfill() -> None:
    rows = _staged("earnings")
    assert rows["explicit"][3:5] == (pytest.approx(41.6), "hours_worked")
    assert rows["pt_full"][3:5] == (pytest.approx(15000.0 / 780.0), "hours_worked")
    assert rows["blank"][3:5] == (None, None)
