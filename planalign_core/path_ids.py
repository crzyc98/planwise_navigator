"""Identifiers that become directory names: parameter pack ids and run ids.

A pack id names ``var/param_packs/<pack_id>`` and a run id names
``var/artifacts/runs/<run_id>``, and both are written into generated files.
So both must be one plain path segment on a single line. Every id the product
generates passes: ``fit-2023-2025-20261206T120000Z`` from ``planalign fit``,
``pack`` from Studio jobs, and ``20261206_120000-1a2b3c4d`` run ids.
"""

from __future__ import annotations

import re
from pathlib import Path

_PATH_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
PATH_ID_RULE = (
    "1-64 characters from letters, digits, '.', '_' and '-', starting with a "
    "letter or digit, without '..'"
)


class PathIdError(ValueError):
    """An id or the path built from it is not allowed."""


def is_path_id(value: object) -> bool:
    """Whether ``value`` may name a directory (see :data:`PATH_ID_RULE`)."""
    return (
        isinstance(value, str)
        and _PATH_ID.fullmatch(value) is not None
        and ".." not in value
    )


def require_path_id(value: object, *, label: str) -> str:
    """Return ``value`` if it may name a directory, else raise ``PathIdError``."""
    if isinstance(value, str) and is_path_id(value):
        return value
    raise PathIdError(f"{label} {value!r} is not valid: use {PATH_ID_RULE}.")


def require_within(base: Path, path: Path) -> Path:
    """Return ``path`` if it resolves strictly inside ``base``.

    Both are resolved, so symlinks and relative parts are followed before the
    comparison. The unresolved ``path`` is returned so callers keep the same
    path strings as before.
    """
    root = base.resolve()
    resolved = path.resolve()
    if resolved == root or not resolved.is_relative_to(root):
        raise PathIdError(f"{path} is not inside {base}.")
    return path


def child_dir(base: Path, name: str, *, label: str) -> Path:
    """``base / name`` once ``name`` is a valid id and the result stays inside."""
    return require_within(base, base / require_path_id(name, label=label))
