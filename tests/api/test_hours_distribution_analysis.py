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


def test_hours_distribution_infers_census_year_from_raw_rows_and_preserves_precision() -> (
    None
):
    # H8: Active Jul 2023 hire (550 hrs) + terminated 2024 hire -> census_year = 2024,
    #     so active Jul 2023 hire is NOT annualized to 1,091 hrs.
    # M8: 599.99-hr employee in 500-599 band must stay < 600.0 (not round up to 600.0).
    with duckdb.connect(":memory:") as conn:
        conn.execute("""
            CREATE TABLE census AS
            SELECT * FROM (VALUES
              ('E_JUL23', DATE '2023-07-01', NULL::DATE, TRUE, 15000.0, 550.0),
              ('E_59999', DATE '2020-01-01', NULL::DATE, TRUE, 18000.0, 599.99),
              ('E_TERM24', DATE '2024-02-01', DATE '2024-08-01', FALSE, 40000.0, 1200.0),
              ('E_FT', DATE '2020-01-01', NULL::DATE, TRUE, 60000.0, 2080.0)
            ) t(employee_id, employee_hire_date, employee_termination_date, active,
                employee_gross_compensation, hours_worked)
        """)
        cols = [r[0] for r in conn.execute("DESCRIBE census").fetchall()]
        result = compute_hours_distribution(conn, cols)

    by_label = {b["label"]: b for b in result["distribution"]}
    assert "500-599 hrs/yr" in by_label
    assert by_label["500-599 hrs/yr"]["count"] == 2
    assert by_label["500-599 hrs/yr"]["annual_hours"] < 600.0
    assert "1,000-1,499 hrs/yr" not in by_label

    # M8 solo 599.99 employee in 500-599 band must remain strictly below 600.0.
    with duckdb.connect(":memory:") as conn:
        conn.execute("""
            CREATE TABLE census AS
            SELECT * FROM (VALUES
              ('E_59999', DATE '2020-01-01', NULL::DATE, TRUE, 18000.0, 599.99),
              ('E_FT', DATE '2020-01-01', NULL::DATE, TRUE, 60000.0, 2080.0)
            ) t(employee_id, employee_hire_date, employee_termination_date, active,
                employee_gross_compensation, hours_worked)
        """)
        cols = [r[0] for r in conn.execute("DESCRIBE census").fetchall()]
        solo = compute_hours_distribution(conn, cols)
    solo_band = next(b for b in solo["distribution"] if b["label"] == "500-599 hrs/yr")
    assert solo_band["annual_hours"] == pytest.approx(599.99)
    assert solo_band["annual_hours"] < 600.0


def test_analyze_compensation_full_time_only_avoids_part_time_discount(
    tmp_path,
) -> None:
    # H9: full_time_only=True restricts census compensation ranges to >= 1,750 hrs/yr.
    from planalign_api.services.file_service import FileService

    ws_id = "ws_fte_test"
    ws_dir = tmp_path / ws_id / "data"
    ws_dir.mkdir(parents=True)
    parquet_path = ws_dir / "census.parquet"

    rows = [
        (f"FT_{i}", "2020-01-01", 1, 60000.0 + i * 1000.0, 2080.0) for i in range(15)
    ] + [(f"PT_{i}", "2020-01-01", 1, 12000.0 + i * 500.0, 500.0) for i in range(15)]
    with duckdb.connect(":memory:") as conn:
        conn.execute("""
            CREATE TABLE census (
              employee_id VARCHAR,
              employee_hire_date DATE,
              job_level INTEGER,
              employee_gross_compensation DOUBLE,
              hours_worked DOUBLE
            )
        """)
        conn.executemany("INSERT INTO census VALUES (?, ?, ?, ?, ?)", rows)
        conn.execute(f"COPY census TO '{parquet_path}' (FORMAT PARQUET)")

    svc = FileService(tmp_path)
    mixed = svc.analyze_compensation_by_level(
        ws_id, "data/census.parquet", lookback_years=0, full_time_only=False
    )
    fte = svc.analyze_compensation_by_level(
        ws_id, "data/census.parquet", lookback_years=0, full_time_only=True
    )
    assert mixed["total_employees"] == 30
    assert fte["total_employees"] == 15
    assert fte["levels"][0]["min_compensation"] >= 60000.0
    assert "full-time only" in fte["analysis_type"]
    assert mixed["levels"][0]["min_compensation"] < 30000.0

    # H9 edge case 1: NULL scheduled_hours_per_week with populated hours_worked must NOT treat PT as FT.
    null_sched_path = ws_dir / "census_null_sched.parquet"
    rows_null_sched = [
        (f"FT_{i}", "2020-01-01", 1, 60000.0 + i * 1000.0, None, 2080.0)
        for i in range(10)
    ] + [
        (f"PT_{i}", "2020-01-01", 1, 12000.0 + i * 500.0, None, 500.0)
        for i in range(20)
    ]
    with duckdb.connect(":memory:") as conn:
        conn.execute("""
            CREATE TABLE census (
              employee_id VARCHAR,
              employee_hire_date DATE,
              job_level INTEGER,
              employee_gross_compensation DOUBLE,
              scheduled_hours_per_week DOUBLE,
              hours_worked DOUBLE
            )
        """)
        conn.executemany(
            "INSERT INTO census VALUES (?, ?, ?, ?, ?, ?)", rows_null_sched
        )
        conn.execute(f"COPY census TO '{null_sched_path}' (FORMAT PARQUET)")

    fte_null_sched = svc.analyze_compensation_by_level(
        ws_id, "data/census_null_sched.parquet", lookback_years=0, full_time_only=True
    )
    assert fte_null_sched["total_employees"] == 10
    assert fte_null_sched["levels"][0]["min_compensation"] >= 60000.0

    # H9 edge case 2: Fewer than 10 FT employees must raise ValueError instead of silently mixing PT.
    small_ft_path = ws_dir / "census_small_ft.parquet"
    rows_small_ft = [
        (f"FT_{i}", "2020-01-01", 1, 60000.0 + i * 1000.0, 2080.0) for i in range(9)
    ] + [(f"PT_{i}", "2020-01-01", 1, 12000.0 + i * 500.0, 500.0) for i in range(20)]
    with duckdb.connect(":memory:") as conn:
        conn.execute("""
            CREATE TABLE census (
              employee_id VARCHAR,
              employee_hire_date DATE,
              job_level INTEGER,
              employee_gross_compensation DOUBLE,
              hours_worked DOUBLE
            )
        """)
        conn.executemany("INSERT INTO census VALUES (?, ?, ?, ?, ?)", rows_small_ft)
        conn.execute(f"COPY census TO '{small_ft_path}' (FORMAT PARQUET)")

    with pytest.raises(ValueError, match="Insufficient full-time sample"):
        svc.analyze_compensation_by_level(
            ws_id, "data/census_small_ft.parquet", lookback_years=0, full_time_only=True
        )

    # H9 edge case 3: Inactive employees must NOT contaminate the short-hire hours fallback median.
    inactive_median_path = ws_dir / "census_inactive_median.parquet"
    rows_inactive_median = (
        [
            (f"FT_{i}", "2020-01-01", None, True, 1, 60000.0 + i * 1000.0, 2080.0)
            for i in range(10)
        ]
        # 1 active qualifying 2024 part-time hire (600 hrs/yr annualized) -> fallback median = 600 hrs
        + [("PT_Q", "2024-07-01", None, True, 1, 15000.0, 300.0)]
        # 4 active Dec 2024 short-service hires (<30 days) -> should inherit active median (600 hrs, PT), NOT FT!
        + [(f"SHORT_{i}", "2024-12-20", None, True, 1, 1000.0, 40.0) for i in range(4)]
        # 2 INACTIVE 2024 FT records that must NOT pull the qualifying fallback median up to 2080 hrs!
        + [
            ("INACT_1", "2024-06-01", "2024-10-01", False, 1, 60000.0, 1200.0),
            ("INACT_2", "2024-06-01", "2024-10-01", False, 1, 60000.0, 1200.0),
        ]
    )
    with duckdb.connect(":memory:") as conn:
        conn.execute("""
            CREATE TABLE census (
              employee_id VARCHAR,
              employee_hire_date DATE,
              employee_termination_date DATE,
              active BOOLEAN,
              job_level INTEGER,
              employee_gross_compensation DOUBLE,
              hours_worked DOUBLE
            )
        """)
        conn.executemany(
            "INSERT INTO census VALUES (?, ?, ?, ?, ?, ?, ?)", rows_inactive_median
        )
        conn.execute(f"COPY census TO '{inactive_median_path}' (FORMAT PARQUET)")

    fte_inactive = svc.analyze_compensation_by_level(
        ws_id,
        "data/census_inactive_median.parquet",
        lookback_years=0,
        full_time_only=True,
    )
    assert fte_inactive["total_employees"] == 10
    assert fte_inactive["levels"][0]["min_compensation"] >= 60000.0

    # H9 edge case 4: Superseded duplicate row must NOT inherit FT median and inflate FT count from 9 to 10.
    dup_path = ws_dir / "census_dup_ft.parquet"
    rows_dup = [
        (f"FT_{i}", "2024-02-01", None, True, 1, 60000.0 + i * 1000.0, 2080.0)
        for i in range(9)
    ] + [
        # Superseded duplicate of FT_0 with an earlier hire date & 300 hrs
        ("FT_0", "2024-01-15", None, True, 1, 15000.0, 300.0),
    ]
    with duckdb.connect(":memory:") as conn:
        conn.execute("""
            CREATE TABLE census (
              employee_id VARCHAR,
              employee_hire_date DATE,
              employee_termination_date DATE,
              active BOOLEAN,
              job_level INTEGER,
              employee_gross_compensation DOUBLE,
              hours_worked DOUBLE
            )
        """)
        conn.executemany("INSERT INTO census VALUES (?, ?, ?, ?, ?, ?, ?)", rows_dup)
        conn.execute(f"COPY census TO '{dup_path}' (FORMAT PARQUET)")

    with pytest.raises(ValueError, match="Insufficient full-time sample"):
        svc.analyze_compensation_by_level(
            ws_id, "data/census_dup_ft.parquet", lookback_years=0, full_time_only=True
        )

    # H9 edge case 5: Terminated row with active=True must NOT inherit FT median and inflate FT count from 9 to 10.
    term_active_path = ws_dir / "census_term_active.parquet"
    rows_term_active = [
        (f"FT_{i}", "2024-02-01", None, True, 1, 60000.0 + i * 1000.0, 2080.0)
        for i in range(9)
    ] + [
        ("TERM_ACT", "2024-01-15", "2024-06-01", True, 1, 20000.0, 300.0),
    ]
    with duckdb.connect(":memory:") as conn:
        conn.execute("""
            CREATE TABLE census (
              employee_id VARCHAR,
              employee_hire_date DATE,
              employee_termination_date DATE,
              active BOOLEAN,
              job_level INTEGER,
              employee_gross_compensation DOUBLE,
              hours_worked DOUBLE
            )
        """)
        conn.executemany(
            "INSERT INTO census VALUES (?, ?, ?, ?, ?, ?, ?)", rows_term_active
        )
        conn.execute(f"COPY census TO '{term_active_path}' (FORMAT PARQUET)")

    with pytest.raises(ValueError, match="Insufficient full-time sample"):
        svc.analyze_compensation_by_level(
            ws_id,
            "data/census_term_active.parquet",
            lookback_years=0,
            full_time_only=True,
        )
