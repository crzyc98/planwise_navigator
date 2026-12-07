"""Helpers to keep exported spreadsheet text cells from running as formulas."""

from __future__ import annotations

import re

# Spreadsheet apps (Excel, Sheets, Calc) read text as a formula when it starts
# with a tab, carriage return or newline, or when the first character after any
# leading spaces, tabs, line breaks or byte-order mark is =, +, - or @ (or the
# full-width form of one). Mirrors FORMULA_PREFIX_RE in
# planalign_studio/services/spreadsheetSafety.ts; keep the two in step.
_FORMULA_START = re.compile(r"[\t\r\n]|[ \t\r\n\ufeff]*[=+\-@\uff1d\uff0b\uff0d\uff20]")


def neutralize_formula(value: str) -> str:
    """Prefix an apostrophe when a spreadsheet would read *value* as a formula."""
    return f"'{value}" if _FORMULA_START.match(value) else value
