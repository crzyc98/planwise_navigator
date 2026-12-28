"""The hire-date cohorts Cost Comparison and its reports filter by.

One definition, so gross cost and the forfeitures netted against it always
cover the same employees. Employees without a hire date are in neither cohort.
"""

from __future__ import annotations

from typing import Literal, Optional

import duckdb

from planalign_core.constants import TABLE_FCT_WORKFORCE_SNAPSHOT

Cohort = Literal["all", "new_hires", "baseline"]


def cohort_predicate(cohort: Cohort, cutoff_year: Optional[int]) -> str:
    """SQL condition (no leading WHERE) selecting a cohort; empty for ``all``.

    ``new_hires`` were hired on or after January 1 of ``cutoff_year``;
    ``baseline`` is everyone hired earlier.
    """
    if cohort != "all" and cutoff_year is None:
        raise ValueError("cutoff_year is required for a cohort predicate")
    if cohort == "new_hires":
        return f"employee_hire_date >= DATE '{cutoff_year}-01-01'"
    if cohort == "baseline":
        return f"employee_hire_date < DATE '{cutoff_year}-01-01'"
    return ""


def resolve_first_year(conn: duckdb.DuckDBPyConnection) -> Optional[int]:
    """The first simulated year, which separates the two cohorts."""
    row = conn.execute(
        f"SELECT MIN(simulation_year) FROM {TABLE_FCT_WORKFORCE_SNAPSHOT}"
    ).fetchone()
    return int(row[0]) if row and row[0] is not None else None


def cohort_where_clause(conn: duckdb.DuckDBPyConnection, cohort: Cohort) -> str:
    """``WHERE`` clause for a cohort of an open run; empty for ``all``."""
    if cohort == "all":
        return ""
    first_year = resolve_first_year(conn)
    # No simulated years means no rows to filter.
    return "" if first_year is None else f"WHERE {cohort_predicate(cohort, first_year)}"
