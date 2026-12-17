"""Stand-ins for dbt-only macros when tests render models in plain Jinja."""

from __future__ import annotations

from datetime import date
import re
from typing import Any

_ISO_DATE_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")


def require_number(value: Any, name: str, allow_none: bool = False) -> Any:
    """The dbt macro returns ``value`` unchanged for valid numbers; so does this.

    Its checks need dbt's ``return()``, so tests that render without dbt use
    this pass-through. ``tests/unit/config/test_dbt_numeric_vars.py`` tests
    the macro itself.
    """
    return value


def require_optional_iso_date(value: Any, name: str) -> str | None:
    """Mirror ``dbt/macros/utils/require_optional_iso_date.sql`` in plain Jinja."""
    if value is None:
        return None
    if isinstance(value, (bool, int, float)):
        raise ValueError(f"{name} must be an ISO date (YYYY-MM-DD)")
    text = str(value).strip()
    if text == "":
        return None
    if not _ISO_DATE_RE.fullmatch(text):
        raise ValueError(f"{name} must be an ISO date (YYYY-MM-DD)")
    try:
        date.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"{name} must be an ISO date (YYYY-MM-DD)") from exc
    return text
