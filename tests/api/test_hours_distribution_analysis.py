"""Tests for census annual-hours distribution analysis service."""

from __future__ import annotations

import duckdb
import pytest

from planalign_api.services.census_hours_analysis import compute_hours_distribution

pytestmark = pytest.mark.fast


def test_hours_distribution_from_hours_worked_annualizes_midyear_hires() -> None:
    with duckdb.connect(":memory:") as conn:
        conn.execute("""
            CREATE TABLE census AS
            SELECT * FROM (VALUES
              ('E1', DATE '2020-01-01', NULL::DATE, TRUE, 60000.0, 2080.0),
              ('E2', DATE '2020-01-01', NULL::DATE, TRUE, 60000.0, 2080.0),
              ('E3', DATE '2020-01-01', NULL::DATE, TRUE, 18000.0, 700.0),
              ('E4', DATE '2020-01-01', NULL::DATE, TRUE, 6000.0,  260.0),
              ('E5', DATE '2024-07-01', NULL::DATE, TRUE, 9000.0,  350.0),
              ('E6', DATE '2020-01-01', NULL::DATE, TRUE, 85000.0, 0.0),
              ('E_TERM', DATE '2020-01-01', DATE '2024-06-01', TRUE, 50000.0, 500.0),
              ('E1', DATE '2019-01-01', NULL::DATE, TRUE, 40000.0, 400.0)
            ) t(employee_id, employee_hire_date, employee_termination_date, active,
                employee_gross_compensation, hours_worked)
        """)
        cols = [r[0] for r in conn.execute("DESCRIBE census").fetchall()]
        result = compute_hours_distribution(conn, cols)

    assert result["column_present"] is True
    assert result["hours_source"] == "hours_worked"
    # E_TERM excluded (termination_date), duplicate E1 deduped -> 6 active employees.
    assert result["headcount"] == 6
    # E6 has hours_worked = 0 (salaried) -> treated as missing -> 5 analyzed.
    assert result["analyzed_count"] == 5
    # E3 (700), E4 (260), E5 (350 annualized -> ~696) are < 1,000 hrs.
    assert result["part_time_count"] == 3
    assert result["part_time_pct"] == pytest.approx(3 / 6, abs=0.0005)
    labels = {b["label"]: b for b in result["distribution"]}
    assert labels["600-749 hrs/yr"]["count"] == 2
    assert labels["600-749 hrs/yr"]["empirical_pay_factor"] == pytest.approx(
        0.3, abs=0.02
    )
    assert sum(b["weight"] for b in result["distribution"]) == pytest.approx(1.0)


def test_hours_distribution_ignores_stray_future_hire_year_and_respects_annual_rate() -> (
    None
):
    rows = (
        [(f"H{i}", "2024-07-01", 20000.0, 800.0) for i in range(150)]
        + [(f"FT{i}", "2020-01-01", 60000.0, 2080.0) for i in range(50)]
        + [
            # Single stray future-dated hire (< 1% of 201 rows) must not hijack census_year.
            ("STRAY", "2030-01-15", 60000.0, 2080.0),
        ]
    )
    with duckdb.connect(":memory:") as conn:
        conn.execute("""
            CREATE TABLE census (
              employee_id VARCHAR,
              employee_hire_date DATE,
              employee_gross_compensation DOUBLE,
              hours_worked DOUBLE
            )
        """)
        conn.executemany("INSERT INTO census VALUES (?, ?, ?, ?)", rows)
        cols = [r[0] for r in conn.execute("DESCRIBE census").fetchall()]
        result = compute_hours_distribution(conn, cols, census_pay_basis="annual_rate")

    # All 150 July 2024 hires annualize from 800 hrs -> ~1,591 hrs (>= 1,000 hrs)!
    assert result["part_time_count"] == 0
    by_label = {b["label"]: b for b in result["distribution"]}
    assert "1,500-1,999 hrs/yr" in by_label
    # Under annual_rate, $20,000 is NOT doubled to $40,000 -> pay factor ~ 20k / 60k = 0.3333.
    assert by_label["1,500-1,999 hrs/yr"]["empirical_pay_factor"] == pytest.approx(
        1 / 3, abs=0.01
    )


def test_hours_distribution_absent_when_no_hours_columns() -> None:
    with duckdb.connect(":memory:") as conn:
        conn.execute("""
            CREATE TABLE census AS
            SELECT 'E1' AS employee_id, 50000.0 AS employee_gross_compensation
        """)
        result = compute_hours_distribution(
            conn, ["employee_id", "employee_gross_compensation"]
        )
    assert result["column_present"] is False
    assert result["hours_source"] == "none"
    assert result["distribution"] == []
