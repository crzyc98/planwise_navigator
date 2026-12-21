"""Census annual-hours distribution analysis for new-hire schedule fitting."""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

import duckdb

from .census_schema import active_filter_sql
from .sql_security import (
    CENSUS_COMPENSATION_COLUMNS,
    CENSUS_HIRE_DATE_COLUMNS,
    CENSUS_HOURS_WORKED_COLUMNS,
    CENSUS_SCHEDULED_HOURS_COLUMNS,
    CENSUS_TERMINATION_DATE_COLUMNS,
    validate_column_name_from_set,
)

HOURS_BANDS: Tuple[Tuple[float, Optional[float], str], ...] = (
    (0.0, 500.0, "0-499 hrs/yr"),
    (500.0, 600.0, "500-599 hrs/yr"),
    (600.0, 750.0, "600-749 hrs/yr"),
    (750.0, 1000.0, "750-999 hrs/yr"),
    (1000.0, 1500.0, "1,000-1,499 hrs/yr"),
    (1500.0, 2000.0, "1,500-1,999 hrs/yr"),
    (2000.0, None, "2,000+ hrs/yr (Full-time)"),
)

MIN_ANNUALIZATION_DAYS = 30
_EMPLOYEE_ID_COLUMNS = frozenset({"employee_id"})


def _pick_column(
    columns: Sequence[str], allowed: frozenset[str], label: str
) -> Optional[str]:
    for col in allowed:
        if col in columns:
            return validate_column_name_from_set(col, set(allowed), label)
    return None


def _build_starting_workforce_cte(
    columns: Sequence[str],
    scheduled_col: Optional[str],
    hours_worked_col: Optional[str],
    hire_col: Optional[str],
    comp_col: Optional[str],
    term_col: Optional[str],
    census_pay_basis: str,
) -> str:
    """Build DuckDB CTE matching stg_census_data deduplication, active filter, and annualization."""
    id_col = _pick_column(columns, _EMPLOYEE_ID_COLUMNS, "employee id column")
    sched_expr = (
        f"TRY_CAST({scheduled_col} AS DOUBLE)" if scheduled_col else "NULL::DOUBLE"
    )
    worked_expr = (
        f"TRY_CAST({hours_worked_col} AS DOUBLE)"
        if hours_worked_col
        else "NULL::DOUBLE"
    )
    hire_expr = f"TRY_CAST({hire_col} AS DATE)" if hire_col else "NULL::DATE"
    comp_expr = f"TRY_CAST({comp_col} AS DOUBLE)" if comp_col else "NULL::DOUBLE"
    term_expr = f"TRY_CAST({term_col} AS DATE)" if term_col else "NULL::DATE"
    active_pred = (
        active_filter_sql(list(columns))
        if "active" in columns
        else (
            "LOWER(CAST(status AS VARCHAR)) = 'active'"
            if "status" in columns
            else "TRUE"
        )
    )

    if id_col:
        dedupe_cte = f"""
        deduped AS (
          SELECT
            {sched_expr} AS sched_weekly,
            {worked_expr} AS worked_annual,
            {hire_expr} AS hire_date,
            {comp_expr} AS pay,
            {term_expr} AS term_date,
            ({active_pred}) AS is_active,
            ROW_NUMBER() OVER (
              PARTITION BY {id_col}
              ORDER BY {hire_expr} DESC NULLS LAST, {comp_expr} DESC NULLS LAST
            ) AS rn
          FROM census
        ),
        base AS (
          SELECT sched_weekly, worked_annual, hire_date, pay
          FROM deduped
          WHERE rn = 1 AND is_active AND term_date IS NULL
        )
        """
    else:
        dedupe_cte = f"""
        base AS (
          SELECT
            {sched_expr} AS sched_weekly,
            {worked_expr} AS worked_annual,
            {hire_expr} AS hire_date,
            {comp_expr} AS pay
          FROM census
          WHERE ({active_pred}) AND ({term_expr}) IS NULL
        )
        """

    if census_pay_basis == "annual_rate":
        qualifying_pay_sql = "NULL::DOUBLE"
        annualize_pay_sql = "pay"
    else:
        qualifying_pay_sql = f"""CASE
          WHEN wd.pay IS NOT NULL AND wd.pay > 0 AND wd.is_census_hire
           AND wd.days_employed >= {MIN_ANNUALIZATION_DAYS}
          THEN wd.pay * wd.days_in_year / wd.days_employed
        END"""
        annualize_pay_sql = """CASE
          WHEN is_census_hire THEN COALESCE(
            qualifying_pay,
            MEDIAN(qualifying_pay) OVER (),
            pay
          )
          ELSE pay
        END"""

    return f"""
    WITH {dedupe_cte},
    raw_hire_dates AS (
      SELECT {hire_expr} AS hire_date
      FROM census
    ),
    hire_years AS (
      SELECT YEAR(hire_date) AS hire_year, COUNT(*) AS hire_count
      FROM raw_hire_dates
      GROUP BY YEAR(hire_date)
    ),
    census_year AS (
      SELECT COALESCE(
        (
          SELECT MAX(hire_year)
          FROM hire_years
          WHERE hire_year IS NOT NULL
            AND hire_count >= GREATEST(1, (SELECT COUNT(*) FROM raw_hire_dates) * 0.01)
        ),
        2024
      ) AS yr
    ),
    with_days AS (
      SELECT
        b.*,
        cy.yr,
        (b.hire_date IS NOT NULL AND YEAR(b.hire_date) = cy.yr) AS is_census_hire,
        DATE_DIFF('day', MAKE_DATE(cy.yr, 1, 1), MAKE_DATE(cy.yr + 1, 1, 1)) AS days_in_year,
        CASE
          WHEN b.hire_date IS NOT NULL AND YEAR(b.hire_date) = cy.yr
          THEN GREATEST(0, DATE_DIFF('day', b.hire_date, MAKE_DATE(cy.yr, 12, 31)) + 1)
          ELSE DATE_DIFF('day', MAKE_DATE(cy.yr, 1, 1), MAKE_DATE(cy.yr + 1, 1, 1))
        END AS days_employed
      FROM base b
      CROSS JOIN census_year cy
    ),
    with_qualifying AS (
      SELECT
        wd.*,
        CASE
          WHEN wd.sched_weekly IS NULL
           AND wd.worked_annual IS NOT NULL
           AND wd.worked_annual > 0
           AND wd.is_census_hire
           AND wd.days_employed >= {MIN_ANNUALIZATION_DAYS}
          THEN LEAST(2080.0, GREATEST(0.0, wd.worked_annual * wd.days_in_year / wd.days_employed))
        END AS qualifying_annual_hours,
        {qualifying_pay_sql} AS qualifying_pay
      FROM with_days wd
    ),
    resolved AS (
      SELECT
        CASE
          WHEN sched_weekly IS NOT NULL THEN GREATEST(0.0, sched_weekly * 52.0)
          WHEN worked_annual IS NULL THEN NULL::DOUBLE
          WHEN is_census_hire THEN COALESCE(
            qualifying_annual_hours,
            MEDIAN(qualifying_annual_hours) OVER (),
            CASE WHEN worked_annual > 0 THEN LEAST(2080.0, worked_annual) ELSE NULL::DOUBLE END
          )
          WHEN worked_annual <= 0 THEN NULL::DOUBLE
          ELSE LEAST(2080.0, worked_annual)
        END AS annual_hours,
        {annualize_pay_sql} AS annualized_pay
      FROM with_qualifying
    )
    """


def _band_case_sql() -> str:
    clauses = []
    for idx, (low, high, _label) in enumerate(HOURS_BANDS):
        if high is None:
            clauses.append(f"WHEN annual_hours >= {low} THEN {idx}")
        else:
            clauses.append(
                f"WHEN annual_hours >= {low} AND annual_hours < {high} THEN {idx}"
            )
    return "CASE " + " ".join(clauses) + " END"


def _normalize_weights(counts: List[int], total: int) -> List[float]:
    if not counts or total <= 0:
        return []
    weights = [round(c / total, 4) for c in counts]
    diff = round(1.0 - sum(weights), 4)
    if diff != 0.0:
        max_idx = max(range(len(counts)), key=lambda i: counts[i])
        weights[max_idx] = round(weights[max_idx] + diff, 4)
    return weights


def attach_resolved_annual_hours(
    conn: duckdb.DuckDBPyConnection,
    columns: Sequence[str],
    *,
    column_name: str = "_annual_hours",
) -> bool:
    """Attach per-row resolved annual hours onto `census` using the shared staging logic.

    Uses `scheduled_hours_per_week * 52` whenever non-null on a row, falling back
    to annualized `hours_worked` (matching `stg_census_data` and `compute_hours_distribution`)
    when `scheduled_hours_per_week` is null or absent. Returns True if at least one
    row resolved to a non-null annual hours figure.
    """
    scheduled_col = _pick_column(
        columns, CENSUS_SCHEDULED_HOURS_COLUMNS, "scheduled hours column"
    )
    hours_worked_col = _pick_column(
        columns, CENSUS_HOURS_WORKED_COLUMNS, "hours worked column"
    )
    hire_col = _pick_column(columns, CENSUS_HIRE_DATE_COLUMNS, "hire date column")
    comp_col = _pick_column(columns, CENSUS_COMPENSATION_COLUMNS, "compensation column")
    term_col = _pick_column(
        columns, CENSUS_TERMINATION_DATE_COLUMNS, "termination date column"
    )
    id_col = _pick_column(columns, _EMPLOYEE_ID_COLUMNS, "employee id column")

    conn.execute(f"ALTER TABLE census ADD COLUMN {column_name} DOUBLE")
    if not scheduled_col and not hours_worked_col:
        return False

    sched_expr = (
        f"TRY_CAST({scheduled_col} AS DOUBLE)" if scheduled_col else "NULL::DOUBLE"
    )
    worked_expr = (
        f"TRY_CAST({hours_worked_col} AS DOUBLE)"
        if hours_worked_col
        else "NULL::DOUBLE"
    )
    hire_expr = f"TRY_CAST({hire_col} AS DATE)" if hire_col else "NULL::DATE"
    comp_expr = f"TRY_CAST({comp_col} AS DOUBLE)" if comp_col else "NULL::DOUBLE"
    term_expr = f"TRY_CAST({term_col} AS DATE)" if term_col else "NULL::DATE"
    active_pred = (
        active_filter_sql(list(columns))
        if "active" in columns
        else (
            "LOWER(CAST(status AS VARCHAR)) = 'active'"
            if "status" in columns
            else "TRUE"
        )
    )
    rn_expr = (
        f"ROW_NUMBER() OVER (PARTITION BY {id_col} ORDER BY {hire_expr} DESC NULLS LAST, {comp_expr} DESC NULLS LAST)"
        if id_col
        else "1"
    )

    conn.execute(f"""
        CREATE OR REPLACE TEMP TABLE _resolved_hours_map AS
        WITH raw_rows AS (
          SELECT
            rowid AS _rid,
            {sched_expr} AS sched_weekly,
            {worked_expr} AS worked_annual,
            {hire_expr} AS hire_date,
            (({active_pred}) AND ({term_expr}) IS NULL) AS is_active_unterminated,
            {rn_expr} AS rn
          FROM census
        ),
        hire_years AS (
          SELECT YEAR(hire_date) AS hire_year, COUNT(*) AS hire_count
          FROM raw_rows
          GROUP BY YEAR(hire_date)
        ),
        census_year AS (
          SELECT COALESCE(
            (
              SELECT MAX(hire_year)
              FROM hire_years
              WHERE hire_year IS NOT NULL
                AND hire_count >= GREATEST(1, (SELECT COUNT(*) FROM raw_rows) * 0.01)
            ),
            2024
          ) AS yr
        ),
        with_days AS (
          SELECT
            r.*,
            (r.rn = 1 AND r.is_active_unterminated) AS is_starting_workforce,
            (r.hire_date IS NOT NULL AND YEAR(r.hire_date) = cy.yr) AS is_census_hire,
            DATE_DIFF('day', MAKE_DATE(cy.yr, 1, 1), MAKE_DATE(cy.yr + 1, 1, 1)) AS days_in_year,
            CASE
              WHEN r.hire_date IS NOT NULL AND YEAR(r.hire_date) = cy.yr
              THEN GREATEST(0, DATE_DIFF('day', r.hire_date, MAKE_DATE(cy.yr, 12, 31)) + 1)
              ELSE DATE_DIFF('day', MAKE_DATE(cy.yr, 1, 1), MAKE_DATE(cy.yr + 1, 1, 1))
            END AS days_employed
          FROM raw_rows r
          CROSS JOIN census_year cy
        ),
        with_qualifying AS (
          SELECT
            wd.*,
            CASE
              WHEN wd.is_starting_workforce
               AND wd.sched_weekly IS NULL
               AND wd.worked_annual IS NOT NULL
               AND wd.worked_annual > 0
               AND wd.is_census_hire
               AND wd.days_employed >= {MIN_ANNUALIZATION_DAYS}
              THEN LEAST(2080.0, GREATEST(0.0, wd.worked_annual * wd.days_in_year / wd.days_employed))
            END AS qualifying_annual_hours
          FROM with_days wd
        )
        SELECT
          _rid,
          CASE
            WHEN NOT is_starting_workforce THEN NULL::DOUBLE
            WHEN sched_weekly IS NOT NULL THEN GREATEST(0.0, sched_weekly * 52.0)
            WHEN worked_annual IS NULL THEN NULL::DOUBLE
            WHEN is_census_hire THEN COALESCE(
              qualifying_annual_hours,
              MEDIAN(qualifying_annual_hours) OVER (),
              CASE WHEN worked_annual > 0 THEN LEAST(2080.0, worked_annual) ELSE NULL::DOUBLE END
            )
            WHEN worked_annual <= 0 THEN NULL::DOUBLE
            ELSE LEAST(2080.0, worked_annual)
          END AS annual_hours
        FROM with_qualifying
    """)
    conn.execute(f"""
        UPDATE census
        SET {column_name} = m.annual_hours
        FROM _resolved_hours_map m
        WHERE census.rowid = m._rid
    """)
    conn.execute("DROP TABLE _resolved_hours_map")
    non_null_row = conn.execute(
        f"SELECT COUNT(*) FROM census WHERE {column_name} IS NOT NULL"
    ).fetchone()
    return bool(non_null_row and int(non_null_row[0]) > 0)


def compute_hours_distribution(
    conn: duckdb.DuckDBPyConnection,
    columns: Sequence[str],
    *,
    census_pay_basis: str = "earnings",
) -> Dict[str, Any]:
    """Compute census annual-hours bands and empirical pay factors."""
    scheduled_col = _pick_column(
        columns, CENSUS_SCHEDULED_HOURS_COLUMNS, "scheduled hours column"
    )
    hours_worked_col = _pick_column(
        columns, CENSUS_HOURS_WORKED_COLUMNS, "hours worked column"
    )
    hire_col = _pick_column(columns, CENSUS_HIRE_DATE_COLUMNS, "hire date column")
    comp_col = _pick_column(columns, CENSUS_COMPENSATION_COLUMNS, "compensation column")
    term_col = _pick_column(
        columns, CENSUS_TERMINATION_DATE_COLUMNS, "termination date column"
    )

    cte = _build_starting_workforce_cte(
        columns,
        scheduled_col,
        hours_worked_col,
        hire_col,
        comp_col,
        term_col,
        census_pay_basis,
    )

    summary_row = conn.execute(f"""
        {cte}
        SELECT
          COUNT(*) AS headcount,
          COUNT(*) FILTER (WHERE annual_hours IS NOT NULL) AS analyzed_count,
          COUNT(*) FILTER (WHERE annual_hours IS NOT NULL AND annual_hours < 1000.0) AS pt_count,
          MEDIAN(annualized_pay) FILTER (
            WHERE annual_hours >= 1750.0 AND annualized_pay > 0
          ) AS ft_median_pay
        FROM resolved
        """).fetchone()
    headcount = int(summary_row[0]) if summary_row and summary_row[0] else 0
    analyzed_count = int(summary_row[1]) if summary_row and summary_row[1] else 0
    pt_count = int(summary_row[2]) if summary_row and summary_row[2] else 0
    ft_median_pay = (
        float(summary_row[3]) if summary_row and summary_row[3] is not None else None
    )

    if not scheduled_col and not hours_worked_col:
        return {
            "column_present": False,
            "hours_source": "none",
            "headcount": headcount,
            "analyzed_count": 0,
            "part_time_count": 0,
            "part_time_pct": 0.0,
            "distribution": [],
        }

    hours_source = "scheduled_hours_per_week" if scheduled_col else "hours_worked"

    band_rows = conn.execute(f"""
        {cte},
        banded AS (
          SELECT
            {_band_case_sql()} AS band_idx,
            annual_hours,
            annualized_pay
          FROM resolved
          WHERE annual_hours IS NOT NULL
        )
        SELECT
          band_idx,
          COUNT(*) AS band_count,
          MEDIAN(annual_hours) AS median_hours,
          MEDIAN(annualized_pay) FILTER (WHERE annualized_pay > 0) AS median_pay
        FROM banded
        WHERE band_idx IS NOT NULL
        GROUP BY band_idx
        ORDER BY band_idx
        """).fetchall()

    counts = [int(row[1]) for row in band_rows]
    weights = _normalize_weights(counts, analyzed_count)
    distribution: List[Dict[str, Any]] = []
    for (band_idx, count, median_hours, median_pay), weight in zip(
        band_rows, weights, strict=True
    ):
        raw_median = float(median_hours)
        _band_low, band_high, band_label = HOURS_BANDS[int(band_idx)]
        rep_hours = round(raw_median, 4)
        if band_high is not None and rep_hours >= band_high:
            rep_hours = math.floor(raw_median * 10000.0) / 10000.0
        proportional = round(min(1.0, max(0.01, rep_hours / 2080.0)), 4)
        if ft_median_pay and ft_median_pay > 0 and median_pay is not None:
            empirical = round(min(2.0, max(0.01, float(median_pay) / ft_median_pay)), 4)
        else:
            empirical = proportional
        distribution.append(
            {
                "annual_hours": rep_hours,
                "weight": weight,
                "count": int(count),
                "label": band_label,
                "pay_factor": empirical,
                "empirical_pay_factor": empirical,
                "proportional_pay_factor": proportional,
            }
        )

    part_time_pct = round(pt_count / headcount, 4) if headcount > 0 else 0.0
    return {
        "column_present": True,
        "hours_source": hours_source,
        "headcount": headcount,
        "analyzed_count": analyzed_count,
        "part_time_count": pt_count,
        "part_time_pct": part_time_pct,
        "distribution": distribution,
    }
