"""The one definition of the hire-date cohorts on Cost Comparison and its reports."""

from __future__ import annotations

from typing import Literal, Optional

Cohort = Literal["all", "new_hires", "baseline"]


def cohort_predicate(cohort: Cohort, cutoff_year: Optional[int]) -> str:
    """Return a WHERE-fragment (no leading AND/WHERE) classifying rows by cohort.

    `all` has no predicate; `new_hires` is hired on/after January 1 of the
    cutoff year (normally the first simulation year); `baseline` is hired
    before it. A row with no hire date is in neither cohort, only in `all`.
    """
    if cohort == "all":
        return ""
    if cutoff_year is None:
        raise ValueError("cutoff_year is required for a cohort predicate")
    operator = ">=" if cohort == "new_hires" else "<"
    return f"employee_hire_date {operator} DATE '{int(cutoff_year)}-01-01'"
