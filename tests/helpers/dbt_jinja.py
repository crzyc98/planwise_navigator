"""Stand-ins for dbt-only macros when tests render models in plain Jinja."""

from __future__ import annotations

from typing import Any


def require_number(value: Any, name: str, allow_none: bool = False) -> Any:
    """The dbt macro returns ``value`` unchanged for valid numbers; so does this.

    Its checks need dbt's ``return()``, so tests that render without dbt use
    this pass-through. ``tests/unit/config/test_dbt_numeric_vars.py`` tests
    the macro itself.
    """
    return value
