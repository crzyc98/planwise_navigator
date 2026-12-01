"""Open result databases with DuckDB file and network access turned off.

Result databases can come from workspace archives and synced repositories, so
the API treats their contents as untrusted. A read-only DuckDB connection still
runs table functions such as ``read_text`` or ``read_csv`` when a view calls
them, so every connection that reads a result database disables external
access and locks its configuration before any SQL from the database runs.

Every ``duckdb.connect`` in ``planalign_api`` goes through this module unless it
is listed in ``tests/test_api_duckdb_connect_guard.py``.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Final

import duckdb

from planalign_core.duckdb_access import NO_EXTENSION_LOADING, connect_locked_read_only

logger = logging.getLogger(__name__)

ACCESS_REFUSED_MESSAGE: Final = (
    "Result database is not readable: it refers to data outside the database"
)


class ResultDatabaseAccessError(duckdb.Error):
    """A result database asked DuckDB for a file or network resource.

    It subclasses ``duckdb.Error`` so existing "database unreadable" handling
    applies unchanged; its message never includes a path.
    """

    def __init__(self) -> None:
        super().__init__(ACCESS_REFUSED_MESSAGE)


@contextmanager
def open_result_database(path: Path | str) -> Iterator[duckdb.DuckDBPyConnection]:
    """Yield a read-only connection to ``path`` that cannot reach files or network.

    DuckDB's refusal names the requested file, so it is re-raised as the
    path-free :class:`ResultDatabaseAccessError`.
    """
    connection = connect_locked_read_only(path)
    try:
        with refused_access_as_error(path):
            yield connection
    finally:
        connection.close()


@contextmanager
def refused_access_as_error(path: Path | str) -> Iterator[None]:
    """Turn DuckDB's external-access refusal into a path-free error."""
    try:
        yield
    except duckdb.PermissionException as exc:
        logger.warning("Refused external access from result database %s", path)
        raise ResultDatabaseAccessError() from exc


def connect_sandboxed_memory(
    *,
    allowed_paths: Iterable[Path],
    allowed_directories: Iterable[Path] = (),
    timezone: str | None = None,
) -> duckdb.DuckDBPyConnection:
    """An in-memory connection that may touch only the listed files/directories.

    Used to ATTACH result databases (each path plus its ``.wal``) and to write
    exports into a fresh, empty staging directory. Never list a directory that
    holds anything besides files this process writes there.
    """
    connection = duckdb.connect(":memory:", config=dict(NO_EXTENSION_LOADING))
    try:
        if timezone is not None:
            connection.execute("SET TimeZone = ?", [timezone])
        connection.execute("SET allowed_paths = ?", [_wal_paths(allowed_paths)])
        connection.execute(
            "SET allowed_directories = ?", [[str(d) for d in allowed_directories]]
        )
        connection.execute("SET enable_external_access = false")
        connection.execute("SET lock_configuration = true")
    except BaseException:
        connection.close()
        raise
    return connection


def _wal_paths(paths: Iterable[Path]) -> list[str]:
    """Each database path plus the ``.wal`` DuckDB checks when attaching it."""
    return [str(p) + suffix for p in paths for suffix in ("", ".wal")]
