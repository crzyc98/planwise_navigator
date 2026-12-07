"""Workspace files that belong in exports, and DuckDB's spill folders.

DuckDB spills to a ``<database>.tmp`` folder beside each database file and
removes it on a clean close. A run that is stopped can leave one behind. Its
files are scratch data that can disappear at any moment, so workspace walks
that count or copy files leave these folders out.

A run also gets a ``dbt_project`` folder of links into the repository's dbt
project, rebuilt each time the run starts. It belongs to the server, not to
the workspace, so walks leave it out too.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Iterator

from .upload_stream import is_upload_temp_file

DUCKDB_SPILL_SUFFIX = ".duckdb.tmp"
DBT_PROJECT_DIRNAME = "dbt_project"


def duckdb_spill_directory(database: Path) -> Path:
    """Return DuckDB's default spill folder for a database file."""
    return database.with_name(f"{database.name}.tmp")


def is_duckdb_spill_directory(name: str) -> bool:
    """Return whether a folder name is a DuckDB spill folder."""
    return name.endswith(DUCKDB_SPILL_SUFFIX)


def _walks_into(folder: Path) -> bool:
    name = folder.name
    return not (
        folder.is_symlink()
        or is_duckdb_spill_directory(name)
        or name == DBT_PROJECT_DIRNAME
    )


def iter_workspace_files(root: Path) -> Iterator[Path]:
    """Yield the regular files under ``root`` that an export includes.

    Links are left out, whether to files or folders, and every file yielded
    resolves inside ``root``. Spill folders and run ``dbt_project`` folders
    are not entered, and in-progress upload files are left out.

    Raises:
        ValueError: ``root`` itself is a symbolic link.
    """
    if root.is_symlink():
        raise ValueError("The workspace folder is a symbolic link")
    resolved_root = root.resolve()
    for dirpath, dirnames, filenames in os.walk(root):
        current = Path(dirpath)
        dirnames[:] = [d for d in dirnames if _walks_into(current / d)]
        for filename in filenames:
            path = current / filename
            if (
                not path.is_symlink()
                and path.is_file()
                and not is_upload_temp_file(path)
                and path.resolve().is_relative_to(resolved_root)
            ):
                yield path
