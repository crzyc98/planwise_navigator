"""Strength rules for PLANALIGN_API_TOKEN.

Kept free of other imports so the CLI can check a token before it starts the
API, without loading the API settings.
"""

from __future__ import annotations

MIN_API_TOKEN_LENGTH = 16
# Random hex, base64 and UUID tokens of the minimum length almost never have
# fewer distinct characters than this (about 4 in 10 million for 16 hex chars).
MIN_DISTINCT_TOKEN_CHARACTERS = 5

_UNSET_HINT = "(unset it to disable token authentication)"


def _is_repeated_unit(token: str) -> bool:
    """Return whether token is a shorter block repeated, such as abcdabcdabcd."""
    return token in (token + token)[1:-1]


def api_token_problem(value: str | None) -> str | None:
    """Describe why a configured token is rejected, or None when it is usable.

    The message never includes the token itself.
    """
    if value is None:
        return None
    stripped = value.strip()
    if len(stripped) < MIN_API_TOKEN_LENGTH:
        return (
            f"PLANALIGN_API_TOKEN must be at least {MIN_API_TOKEN_LENGTH} "
            f"non-whitespace characters {_UNSET_HINT}."
        )
    if len(set(stripped)) < MIN_DISTINCT_TOKEN_CHARACTERS or _is_repeated_unit(
        stripped
    ):
        return (
            "PLANALIGN_API_TOKEN is too easy to guess: use at least "
            f"{MIN_DISTINCT_TOKEN_CHARACTERS} different characters and no repeated "
            "pattern, for example the output of "
            '`python -c "import secrets; print(secrets.token_urlsafe(32))"` '
            f"{_UNSET_HINT}."
        )
    return None
