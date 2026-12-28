"""Run warnings for core, match and auto-enrollment hire-date cutoffs (#1424, #1425, #1459).

Surfaces advisory warnings when ``employer_core_contribution.eligibility.hired_on_or_after``
or ``employer_match.eligibility.hired_on_or_after`` is configured after the last
simulated year, or when active census employees lack a hire date and therefore
fail closed under the cutoff. The auto-enrollment cutoff gets the same
after-horizon warning. Messages report counts and configured dates only,
never employee identifiers or row contents (PII).
"""

from __future__ import annotations

import logging
from datetime import date
from typing import Any, Literal, Mapping, Optional

import duckdb

from .census_plausibility_warnings import WarningSink

logger = logging.getLogger(__name__)

BenefitKind = Literal["core", "match"]

_BENEFIT_LABELS: dict[BenefitKind, tuple[str, str]] = {
    "core": ("Employer core", "employer core contributions"),
    "match": ("Employer match", "employer match contributions"),
}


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
        logger.warning("Employer eligibility warning: %s", check)


def _warn_cutoff_after_horizon(
    cutoff: Optional[str],
    end_year: int,
    *,
    title: str,
    effect: str,
    check: str,
    sink: Optional[WarningSink],
) -> Optional[str]:
    if cutoff is None or date.fromisoformat(cutoff) <= date(end_year, 12, 31):
        return None
    message = (
        f"{title} hire-date cutoff ({cutoff}) is after the last "
        f"simulated year ({end_year}); {effect}"
    )
    _emit_warning(message, check=check, sink=sink)
    return message


def warn_hire_date_cutoff_after_horizon(
    hired_on_or_after: Optional[str],
    end_year: int,
    *,
    kind: BenefitKind,
    sink: Optional[WarningSink] = None,
) -> Optional[str]:
    """Warn when a core or match hire-date cutoff falls after the final simulated year."""
    title, benefit = _BENEFIT_LABELS[kind]
    return _warn_cutoff_after_horizon(
        hired_on_or_after,
        end_year,
        title=title,
        effect=f"no employees will receive {benefit} in this run.",
        check=f"{kind}_hired_on_or_after_beyond_horizon",
        sink=sink,
    )


def warn_auto_enrollment_cutoff_after_horizon(
    dbt_vars: Mapping[str, Any],
    end_year: int,
    *,
    sink: Optional[WarningSink] = None,
) -> Optional[str]:
    """Warn when auto-enrollment is on but its cutoff excludes every employee.

    Reads the exported dbt vars, where Studio's ``dc_plan`` already overrides
    YAML. Plan designs can set their own scope, but both scopes apply this one
    run-wide cutoff, so the scope does not matter here.
    """
    if not dbt_vars.get("auto_enrollment_enabled", True):
        return None
    return _warn_cutoff_after_horizon(
        dbt_vars.get("auto_enrollment_hire_date_cutoff"),
        end_year,
        title="Auto-enrollment",
        effect=(
            "no employees will be auto-enrolled in this run, except by a "
            "periodic re-enrollment sweep."
        ),
        check="auto_enrollment_hire_date_cutoff_beyond_horizon",
        sink=sink,
    )


def _active_missing_hire_date_count(conn: duckdb.DuckDBPyConnection) -> int:
    row = conn.execute("""
        SELECT COUNT(*)
        FROM stg_census_data
        WHERE employee_termination_date IS NULL
          AND employee_hire_date IS NULL
        """).fetchone()
    return int(row[0]) if row is not None and row[0] else 0


def _format_missing_hire_date_message(
    count: int, hired_on_or_after: str, *, kind: BenefitKind
) -> str:
    _, benefit = _BENEFIT_LABELS[kind]
    return (
        f"{kind.capitalize()} eligibility check: {count} active employee(s) have no "
        f"hire date and will be marked ineligible for {benefit} "
        f"(reason: missing_hire_date) under hired_on_or_after={hired_on_or_after}."
    )


def missing_hire_date_message(
    conn: duckdb.DuckDBPyConnection,
    hired_on_or_after: str,
    *,
    kind: BenefitKind = "core",
) -> Optional[str]:
    """Return one warning line when active staged census rows lack a hire date."""
    count = _active_missing_hire_date_count(conn)
    if not count:
        return None
    return _format_missing_hire_date_message(count, hired_on_or_after, kind=kind)


def report_missing_hire_dates_for_cutoff(
    conn: duckdb.DuckDBPyConnection,
    hired_on_or_after: Optional[str],
    *,
    kind: BenefitKind,
    sink: Optional[WarningSink] = None,
) -> Optional[str]:
    """Record a run warning when active employees lack hire dates under a cutoff."""
    if hired_on_or_after is None:
        return None
    try:
        message = missing_hire_date_message(conn, hired_on_or_after, kind=kind)
    except duckdb.CatalogException as exc:
        logger.info("%s cutoff missing-hire-date check skipped", kind.capitalize())
        logger.debug(
            "%s cutoff missing-hire-date check skipped: %r", kind.capitalize(), exc
        )
        return None
    if message is not None:
        _emit_warning(
            message,
            check=f"{kind}_cutoff_missing_hire_date",
            sink=sink,
        )
    return message
