"""Run warnings for employer core hire-date eligibility (#1424).

Surfaces advisory warnings when ``employer_core_contribution.eligibility.hired_on_or_after``
is configured after the last simulated year, or when active census employees lack a
hire date and therefore fail closed under the cutoff. Messages report counts and
configured dates only, never employee identifiers or row contents (PII).
"""

from __future__ import annotations

import logging
from datetime import date
from typing import Optional

import duckdb

from .census_plausibility_warnings import WarningSink

logger = logging.getLogger(__name__)


def _emit_warning(
    message: str,
    *,
    check: str,
    sink: Optional[WarningSink],
) -> None:
    if sink is not None:
        sink.log_warning(message, check=check)
    else:
        # No run log to write to: name the check only, so census-derived
        # detail stays out of the process log.
        logger.warning("Core eligibility warning: %s", check)


def warn_core_hire_date_after_horizon(
    hired_on_or_after: Optional[str],
    end_year: int,
    sink: Optional[WarningSink] = None,
) -> Optional[str]:
    """Warn when the core hire-date cutoff falls after the final simulated year."""
    if hired_on_or_after is None:
        return None
    if date.fromisoformat(hired_on_or_after) <= date(end_year, 12, 31):
        return None
    message = (
        f"Employer core hire-date cutoff ({hired_on_or_after}) is after the last "
        f"simulated year ({end_year}); no employees will receive employer core "
        "contributions in this run."
    )
    _emit_warning(
        message,
        check="core_hired_on_or_after_beyond_horizon",
        sink=sink,
    )
    return message


def missing_hire_date_message(
    conn: duckdb.DuckDBPyConnection, hired_on_or_after: str
) -> Optional[str]:
    """Return one warning line when active staged census rows lack a hire date."""
    row = conn.execute("""
        SELECT COUNT(*)
        FROM stg_census_data
        WHERE employee_termination_date IS NULL
          AND employee_hire_date IS NULL
        """).fetchone()
    if row is None or not row[0]:
        return None
    count = int(row[0])
    return (
        f"Core eligibility check: {count} active employee(s) have no hire date "
        "and will be marked ineligible for employer core contributions "
        f"(reason: missing_hire_date) under hired_on_or_after={hired_on_or_after}."
    )


def report_missing_hire_dates_for_core_cutoff(
    conn: duckdb.DuckDBPyConnection,
    hired_on_or_after: Optional[str],
    sink: Optional[WarningSink] = None,
) -> Optional[str]:
    """Record a run warning when active employees lack hire dates under a core cutoff."""
    if hired_on_or_after is None:
        return None
    try:
        message = missing_hire_date_message(conn, hired_on_or_after)
    except duckdb.CatalogException as exc:
        logger.info("Core cutoff missing-hire-date check skipped")
        logger.debug("Core cutoff missing-hire-date check skipped: %r", exc)
        return None
    if message is not None:
        _emit_warning(
            message,
            check="core_cutoff_missing_hire_date",
            sink=sink,
        )
    return message
