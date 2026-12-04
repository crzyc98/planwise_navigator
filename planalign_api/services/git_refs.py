"""Branch-name rules of ``git check-ref-format --branch``, without running git."""

from __future__ import annotations

from typing import Optional

_FORBIDDEN_CHARACTERS = frozenset(" ~^:?*[\\")


def validate_branch_name(name: str) -> str:
    """Return ``name`` when git accepts it as a branch name.

    Raises:
        ValueError: ``name`` breaks a ``git check-ref-format --branch`` rule.
    """
    problem = _branch_name_problem(name)
    if problem is not None:
        raise ValueError(f"Invalid branch name: {problem}")
    return name


def _branch_name_problem(name: str) -> Optional[str]:
    if not name:
        return "it must not be empty"
    if name.startswith(("-", "+")):
        # git reads a leading '+' in a refspec as "force".
        return "it must not start with '-' or '+'"
    if name in ("HEAD", "@"):
        return f"'{name}' is reserved"
    if any(_is_forbidden(char) for char in name):
        return "it contains a space, control character, or one of ~ ^ : ? * [ \\"
    if ".." in name or "@{" in name:
        return "it must not contain '..' or '@{'"
    if name.startswith("/") or name.endswith(("/", ".")) or "//" in name:
        return "it must not start or end with '/', end with '.', or contain '//'"
    if any(part.startswith(".") or part.endswith(".lock") for part in name.split("/")):
        return "no part may start with '.' or end with '.lock'"
    return None


def _is_forbidden(char: str) -> bool:
    return ord(char) < 0x20 or ord(char) == 0x7F or char in _FORBIDDEN_CHARACTERS
