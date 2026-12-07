"""Workspace files that belong in exports, and DuckDB's spill folders.

DuckDB spills to a ``<database>.tmp`` folder beside each database file and
removes it on a clean close. A run that is stopped can leave one behind. Its
files are scratch data that can disappear at any moment, so workspace walks
that count or copy files leave these folders out.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Iterator

from .upload_stream import is_upload_temp_file

DUCKDB_SPILL_SUFFIX = ".duckdb.tmp"


def duckdb_spill_directory(database: Path) -> Path:
    """Return DuckDB's default spill folder for a database file."""
    return database.with_name(f"{database.name}.tmp")


def is_duckdb_spill_directory(name: str) -> bool:
    """Return whether a folder name is a DuckDB spill folder."""
    return name.endswith(DUCKDB_SPILL_SUFFIX)


def iter_workspace_files(root: Path) -> Iterator[Path]:
    """Yield the files under ``root`` that an export includes.

    Matches ``root.rglob("*")`` filtered by ``is_file()``: symlinked folders
    are not entered, and links to files are yielded. Spill folders below
    ``root`` are not entered, and in-progress upload files are left out.
    """
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not is_duckdb_spill_directory(d)]
        current = Path(dirpath)
        for filename in filenames:
            path = current / filename
            if path.is_file() and not is_upload_temp_file(path):
                yield path
