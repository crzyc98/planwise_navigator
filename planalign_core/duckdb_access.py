"""Read-only DuckDB connections that cannot reach files or the network.

A read-only connection still runs table functions such as ``read_text`` or
``read_csv`` when a view in the database calls them. Readers of databases that
may come from outside this process (workspace archives, synced repositories,
client-selected files) open them with external access off, no extension
loading, and the configuration locked so SQL cannot turn access back on.
"""

from __future__ import annotations

from pathlib import Path
from typing import Final

import duckdb

NO_EXTENSION_LOADING: Final[dict[str, bool]] = {
    "autoinstall_known_extensions": False,
    "autoload_known_extensions": False,
}
LOCKED_READ_CONFIG: Final[dict[str, bool]] = {
    **NO_EXTENSION_LOADING,
    "enable_external_access": False,
    "lock_configuration": True,
}


def connect_locked_read_only(path: Path | str) -> duckdb.DuckDBPyConnection:
    """Open ``path`` read-only with external access off and settings locked."""
    return duckdb.connect(str(path), read_only=True, config=dict(LOCKED_READ_CONFIG))
