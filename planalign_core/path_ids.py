"""Identifiers that become directory names: parameter pack ids and run ids.

A pack id names ``var/param_packs/<pack_id>`` and a run id names
``var/artifacts/runs/<run_id>``, and both are written into generated files.
So both must be one plain path segment on a single line. Every id the product
generates passes: ``fit-2023-2025-20261206T120000Z`` from ``planalign fit``,
``pack`` from Studio jobs, and ``20261206_120000-1a2b3c4d`` run ids.
"""

from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path

_PATH_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
# Names Windows reserves for devices, with or without an extension.
_RESERVED = re.compile(r"(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(\..*)?", re.IGNORECASE)
PATH_ID_RULE = (
    "1-64 characters from letters, digits, '.', '_' and '-', starting with a "
    "letter or digit, not ending with '.', without '..', and not a reserved "
    "device name such as CON or NUL"
)


class PathIdError(ValueError):
    """An id or the path built from it is not allowed."""


def is_path_id(value: object) -> bool:
    """Whether ``value`` may name a directory (see :data:`PATH_ID_RULE`)."""
    return (
        isinstance(value, str)
        and _PATH_ID.fullmatch(value) is not None
        and ".." not in value
        and not value.endswith(".")
        and _RESERVED.fullmatch(value) is None
    )


def require_path_id(value: object, *, label: str) -> str:
    """Return ``value`` if it may name a directory, else raise ``PathIdError``."""
    if isinstance(value, str) and is_path_id(value):
        return value
    raise PathIdError(f"{label} {value!r} is not valid: use {PATH_ID_RULE}.")


def _resolve(path: Path) -> Path:
    try:
        return path.resolve()
    except (OSError, RuntimeError) as exc:
        raise PathIdError(f"{path} cannot be resolved: {exc}") from exc


def require_within(base: Path, path: Path) -> Path:
    """Return ``path`` if it is not a symlink and resolves strictly inside ``base``.

    Both are resolved, so symlinks and relative parts above ``path`` are
    followed before the comparison. The unresolved ``path`` is returned so
    callers keep the same path strings as before.
    """
    if path.is_symlink():
        raise PathIdError(f"{path} is a symbolic link.")
    root = _resolve(base)
    resolved = _resolve(path)
    if resolved == root or not resolved.is_relative_to(root):
        raise PathIdError(f"{path} is not inside {base}.")
    return path


def require_unlinked_within(base: Path, path: Path) -> Path:
    """Return ``path`` if neither it nor any folder above it below ``base`` is a symlink.

    ``base`` itself may be reached through a symlink, as a configured root
    can be. ``path`` must also resolve strictly inside ``base`` (see
    :func:`require_within`), and may not contain ``.`` or ``..`` parts.
    A folder that cannot be read raises its ``OSError``, so callers can tell
    an unreadable folder from a link.
    """
    try:
        parts = path.relative_to(base).parts
    except ValueError as exc:
        raise PathIdError(f"{path} is not inside {base}.") from exc
    if any(part in (".", "..") for part in parts):
        raise PathIdError(f"{path} contains '.' or '..'.")
    current = base
    for part in parts:
        current = current / part
        if current.is_symlink():
            raise PathIdError(f"{current} is a symbolic link.")
    return require_within(base, path)


def is_unlinked_within(base: Path, path: Path) -> bool:
    """Whether :func:`require_unlinked_within` accepts ``path``.

    A folder on the way that cannot be read counts as not accepted.
    """
    try:
        require_unlinked_within(base, path)
    except (PathIdError, OSError):
        return False
    return True


def child_path(base: Path, name: str, *, label: str) -> Path:
    """``base / name`` once ``name`` is a valid id and the result is a direct child."""
    child = require_within(base, base / require_path_id(name, label=label))
    if _resolve(child).parent != _resolve(base):
        raise PathIdError(f"{child} is not directly inside {base}.")
    return child


def replace_file_text(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` through a temporary file and a rename.

    A symlink already at ``path`` is replaced by the new file, never written
    through, and readers never see a partly written file.
    """
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
