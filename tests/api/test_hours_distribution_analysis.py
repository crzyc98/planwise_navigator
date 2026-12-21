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
              ('E1', DATE '2020-01-01', 60000.0, 2080.0),
              ('E2', DATE '2020-01-01', 60000.0, 2080.0),
              ('E3', DATE '2020-01-01', 18000.0, 700.0),
              ('E4', DATE '2020-01-01', 6000.0,  260.0),
              ('E5', DATE '2024-07-01', 9000.0,  350.0)
            ) t(employee_id, employee_hire_date, employee_gross_compensation, hours_worked)
        """)
        cols = [r[0] for r in conn.execute("DESCRIBE census").fetchall()]
        result = compute_hours_distribution(conn, cols)

    assert result["column_present"] is True
    assert result["hours_source"] == "hours_worked"
    assert result["headcount"] == 5
    assert result["analyzed_count"] == 5
    # E3 (700), E4 (260), and E5 (350 annualized -> ~696) are all < 1,000 hrs.
    assert result["part_time_count"] == 3
    labels = {b["label"]: b for b in result["distribution"]}
    assert "0-499 hrs/yr" in labels
    assert "600-749 hrs/yr" in labels
    assert "2,000+ hrs/yr (Full-time)" in labels
    assert labels["600-749 hrs/yr"]["count"] == 2
    assert labels["600-749 hrs/yr"]["empirical_pay_factor"] == pytest.approx(
        0.3, abs=0.02
    )
    assert sum(b["weight"] for b in result["distribution"]) == pytest.approx(1.0)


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
