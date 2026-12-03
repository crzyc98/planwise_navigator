"""SQL security utilities for preventing injection attacks.

This module provides validation and sanitization functions for use with
DuckDB queries where parameterized queries cannot be used (e.g., column names,
file paths in read_csv/read_parquet functions).

Security patterns implemented:
- Column name validation against allowlist pattern
- File path validation to prevent path traversal
- Numeric value validation for safe interpolation
"""

import logging
from pathlib import Path
from typing import Optional, Set

from planalign_core.sql_identifiers import (  # noqa: F401  (re-exported)
    MAX_IDENTIFIER_LENGTH,
    VALID_IDENTIFIER_PATTERN,
    SQLSecurityError,
    validate_column_name,
)

logger = logging.getLogger(__name__)


def validate_column_name_from_set(
    column_name: str, allowed_columns: Set[str], context: str = "column"
) -> str:
    """
    Validate a column name against an explicit allowlist.

    This is the strictest validation - only allows columns that are known safe.

    Args:
        column_name: The column name to validate
        allowed_columns: Set of allowed column names
        context: Description for error messages

    Returns:
        The validated column name

    Raises:
        SQLSecurityError: If the column name is not in the allowlist
    """
    # First validate the format
    validate_column_name(column_name, context)

    # Then check against allowlist
    if column_name not in allowed_columns:
        raise SQLSecurityError(
            f"Invalid {context} name '{column_name}': not in allowed list"
        )

    return column_name


def validate_file_path(
    file_path: Path, allowed_root: Path, context: str = "file"
) -> Path:
    """
    Validate a file path is safe and within allowed directory.

    Prevents path traversal attacks by ensuring the resolved path
    is within the allowed root directory. Error messages never name the
    path, since callers may return them to clients; it is logged instead.

    Args:
        file_path: The file path to validate
        allowed_root: The root directory that paths must be within
        context: Description for error messages

    Returns:
        The validated, resolved path

    Raises:
        SQLSecurityError: If the path is invalid or outside allowed root
    """
    resolved = _resolve(file_path, context)
    try:
        allowed_resolved = allowed_root.resolve()
    except OSError as e:
        raise SQLSecurityError(f"Invalid {context} path") from e
    if not resolved.is_relative_to(allowed_resolved):
        logger.warning(
            "Refused %s path outside %s: %s", context, allowed_root, file_path
        )
        raise SQLSecurityError(
            f"Invalid {context} path: path traversal detected - "
            "outside allowed directory"
        )
    return resolved


# DuckDB reads a file path holding any of these as a pattern (glob).
GLOB_CHARACTERS = ("*", "?", "[")
GLOB_CHARACTER_MESSAGE = (
    "the characters *, ? and [ are not allowed in a file or folder name, "
    "because DuckDB reads them as a pattern"
)
_DANGEROUS_PATTERNS = ("'", '"', ";", "--", "/*", "*/", "\\x00", "{", "}", "%")


def has_glob_character(path: str) -> bool:
    """Whether ``path`` holds a character DuckDB reads as a pattern."""
    return any(char in path for char in GLOB_CHARACTERS)


def validate_file_path_for_sql(
    file_path: Path, allowed_roots: list[Path], context: str = "file"
) -> str:
    """
    Validate a file path and return a safe string for SQL interpolation.

    This is specifically for use in DuckDB's read_csv/read_parquet functions
    where parameterized queries cannot be used. Glob characters are only
    checked in the part below the allowed root, so an install or workspaces
    folder with ``[`` in its name still works. Error messages never name the
    path; it is logged instead.

    Args:
        file_path: The file path to validate
        allowed_roots: List of allowed root directories
        context: Description for error messages

    Returns:
        The validated path as a string, safe for SQL interpolation

    Raises:
        SQLSecurityError: If the path is invalid or outside allowed roots
    """
    resolved = _resolve(file_path, context)
    below_root = _relative_to_any(resolved, allowed_roots)
    if below_root is None:
        logger.warning(
            "Refused %s path outside allowed directories: %s", context, file_path
        )
        raise SQLSecurityError(f"Invalid {context} path: outside allowed directories")
    path_str = str(resolved)
    for pattern in _DANGEROUS_PATTERNS:
        if pattern in path_str:
            raise SQLSecurityError(
                f"Invalid {context} path: contains potentially dangerous character '{pattern}'"
            )
    if has_glob_character(str(below_root)):
        raise SQLSecurityError(f"Invalid {context} path: {GLOB_CHARACTER_MESSAGE}")
    return path_str


def _resolve(file_path: Path, context: str) -> Path:
    """``file_path`` resolved; a null byte or OS error is an invalid path."""
    if "\x00" in str(file_path):
        raise SQLSecurityError(f"Invalid {context} path: contains a null byte")
    try:
        return file_path.resolve()
    except (OSError, RuntimeError) as e:
        raise SQLSecurityError(f"Invalid {context} path") from e


def _relative_to_any(resolved: Path, allowed_roots: list[Path]) -> Path | None:
    """``resolved`` relative to the first allowed root holding it, if any."""
    for allowed_root in allowed_roots:
        try:
            return resolved.relative_to(allowed_root.resolve())
        except (ValueError, OSError):
            continue
    return None


def validate_integer(
    value: int,
    min_val: Optional[int] = None,
    max_val: Optional[int] = None,
    context: str = "value",
) -> int:
    """
    Validate an integer value for safe SQL interpolation.

    Args:
        value: The integer value to validate
        min_val: Optional minimum allowed value
        max_val: Optional maximum allowed value
        context: Description for error messages

    Returns:
        The validated integer

    Raises:
        SQLSecurityError: If the value is not a valid integer or out of range
    """
    if not isinstance(value, int) or isinstance(value, bool):
        raise SQLSecurityError(
            f"Invalid {context}: must be an integer, got {type(value).__name__}"
        )

    if min_val is not None and value < min_val:
        raise SQLSecurityError(
            f"Invalid {context}: {value} is less than minimum {min_val}"
        )

    if max_val is not None and value > max_val:
        raise SQLSecurityError(
            f"Invalid {context}: {value} is greater than maximum {max_val}"
        )

    return value


def validate_numeric(value: float, context: str = "value") -> float:
    """
    Validate a numeric value for safe SQL interpolation.

    Args:
        value: The numeric value to validate
        context: Description for error messages

    Returns:
        The validated numeric value

    Raises:
        SQLSecurityError: If the value is not a valid number
    """
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise SQLSecurityError(
            f"Invalid {context}: must be numeric, got {type(value).__name__}"
        )

    # Check for special float values that could cause issues
    import math

    if math.isnan(value) or math.isinf(value):
        raise SQLSecurityError(f"Invalid {context}: NaN and Infinity are not allowed")

    return float(value)


# Common column name allowlists for census data
CENSUS_BIRTH_DATE_COLUMNS = frozenset(
    {
        "employee_birth_date",
        "birth_date",
        "birthdate",
        "dob",
    }
)

CENSUS_HIRE_DATE_COLUMNS = frozenset(
    {
        "employee_hire_date",
        "hire_date",
        "hiredate",
        "start_date",
    }
)

CENSUS_TERMINATION_DATE_COLUMNS = frozenset(
    {
        "employee_termination_date",
        "termination_date",
        "term_date",
    }
)

CENSUS_COMPENSATION_COLUMNS = frozenset(
    {
        "employee_gross_compensation",
        "annual_salary",
        "compensation",
        "salary",
        "base_salary",
    }
)

CENSUS_JOB_LEVEL_COLUMNS = frozenset(
    {
        "employee_job_level",
        "job_level",
        "level",
        "grade",
        "band",
    }
)

CENSUS_STATUS_COLUMNS = frozenset(
    {
        "active",
        "status",
        "employment_status",
    }
)

CENSUS_DEFERRAL_COLUMNS = frozenset(
    {
        "employee_deferral_rate",
        "deferral_rate",
    }
)

CENSUS_SCHEDULED_HOURS_COLUMNS = frozenset(
    {
        "scheduled_hours_per_week",
        "hours_per_week",
        "scheduled_hours",
        "weekly_hours",
    }
)

# Census hourly pay inputs (#1230). Only unambiguous names: "hours" or "rate"
# alone could mean anything.
CENSUS_HOURLY_RATE_COLUMNS = frozenset(
    {
        "hourly_rate",
        "hourly_pay_rate",
        "hourly_wage",
        "rate_per_hour",
    }
)

CENSUS_HOURS_WORKED_COLUMNS = frozenset(
    {
        "hours_worked",
        "annual_hours_worked",
        "paid_hours",
        "hours_paid",
    }
)

CENSUS_EMPLOYER_MATCH_COLUMNS = frozenset(
    {
        "employer_match_contribution",
        "er_match",
        "ermatch",
        "employer_match",
        "matching",
        "match_contribution",
        "matchcontribution",
        "employer_matching",
    }
)

CENSUS_EMPLOYER_CORE_COLUMNS = frozenset(
    {
        "employer_core_contribution",
        "er_core",
        "ercore",
        "non_elective",
        "nonelective",
        "employer_core",
        "profit_sharing",
        "profitsharing",
        "core_contribution",
    }
)

CENSUS_ELIGIBILITY_DATE_COLUMNS = frozenset(
    {
        "eligibility_entry_date",
        "entry_date",
        "eligibility_date",
        "plan_entry",
        "eligibility_entry",
    }
)

# All known safe census columns
ALL_CENSUS_COLUMNS = (
    CENSUS_BIRTH_DATE_COLUMNS
    | CENSUS_HIRE_DATE_COLUMNS
    | CENSUS_TERMINATION_DATE_COLUMNS
    | CENSUS_COMPENSATION_COLUMNS
    | CENSUS_JOB_LEVEL_COLUMNS
    | CENSUS_STATUS_COLUMNS
    | CENSUS_DEFERRAL_COLUMNS
    | CENSUS_SCHEDULED_HOURS_COLUMNS
    | CENSUS_HOURLY_RATE_COLUMNS
    | CENSUS_HOURS_WORKED_COLUMNS
    | CENSUS_EMPLOYER_MATCH_COLUMNS
    | CENSUS_EMPLOYER_CORE_COLUMNS
    | CENSUS_ELIGIBILITY_DATE_COLUMNS
    | frozenset({"employee_id", "department", "location"})
)
