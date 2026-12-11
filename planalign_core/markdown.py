"""Escape outside text before it goes into a generated Markdown report.

Scenario names, ids, file names, config values and messages can carry text a
user typed. Written into a report verbatim, a ``|`` adds a table column, a line
break starts a forged heading or row, and ``<script>`` becomes raw HTML.

``&`` and ``>`` are left alone: neither can open a tag, and Studio shows some
reports as plain text, where an entity would be read literally. Underscores
are left alone too: inside a word they never start emphasis, and ids
such as ``scenario_id_1`` must render exactly as they do today. A ``<`` is only
escaped where it could open a tag or autolink, so band labels like ``< 25``
keep their bytes.
"""

from __future__ import annotations

import re

_LINE_BREAKS = re.compile(r"[\r\n]+")
_TAG_OPEN = re.compile(r"<(?=[A-Za-z/!?])")
_INLINE = str.maketrans(
    {
        "\\": "\\\\",
        "|": "\\|",
        "`": "\\`",
        "*": "\\*",
        "[": "\\[",
        "]": "\\]",
    }
)


def escape_markdown(value: object) -> str:
    """``value`` as one line of literal text, safe in prose, headings and table cells."""
    text = _LINE_BREAKS.sub(" ", str(value)).translate(_INLINE)
    return _TAG_OPEN.sub("&lt;", text)


def markdown_code(value: object) -> str:
    """``value`` as an inline code span, safe in prose and table cells.

    Backslash escapes do not work inside a code span, so a backtick becomes
    ``'`` instead. A ``|`` is written as ``\\|``: GitHub tables would otherwise
    split the cell even inside a code span, and the table drops the backslash.
    """
    text = _LINE_BREAKS.sub(" ", str(value)).replace("`", "'").replace("|", "\\|")
    return f"`{text}`"
