"""DuckDB connections that cannot reach files or the network.

A read-only connection still runs table functions such as ``read_text`` or
``read_csv`` when a view in the database calls them. Readers of databases that
may come from outside this process (workspace archives, synced repositories,
client-selected files) open them with external access off, no extension
loading, and the configuration locked so SQL cannot turn access back on.

With external access off DuckDB still lets a connection reach the database's
own sidecar files (``.wal``, ``.wal.recovery``, ``.wal.checkpoint`` and the
``.tmp`` spill directory), following symlinks, so a symlinked database or
sidecar is refused before connecting.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Final

import duckdb

logger = logging.getLogger(__name__)

ConfigValue = str | bool | int | float | list[str]

NO_EXTENSION_LOADING: Final[dict[str, ConfigValue]] = {
    "autoinstall_known_extensions": False,
    "autoload_known_extensions": False,
}
LOCKED_READ_CONFIG: Final[dict[str, ConfigValue]] = {
    **NO_EXTENSION_LOADING,
    "enable_external_access": False,
    "lock_configuration": True,
}
# Bounded, reproducible settings for a read-only export that is the only
# connection its process holds to the file (see ``open_result_database``).
BOUNDED_READ_CONFIG: Final[dict[str, ConfigValue]] = {
    "threads": 1,
    "preserve_insertion_order": True,
    "memory_limit": "1GB",
}
# Paths DuckDB lets a connection to ``<db>`` reach even with external access off.
SIDECAR_SUFFIXES: Final = ("", ".wal", ".wal.recovery", ".wal.checkpoint", ".tmp")

ACCESS_REFUSED_MESSAGE: Final = (
    "Result database is not readable: it refers to data outside the database"
)
LINKED_FILE_MESSAGE: Final = (
    "Result database is not readable: the database or one of its companion "
    "files (.wal, .tmp) is a symbolic link"
)


class ResultDatabaseAccessError(duckdb.Error):
    """A result database asked for, or links to, a file outside itself.

    It subclasses ``duckdb.Error`` so existing "database unreadable" handling
    applies unchanged. Raise it only with one of this module's messages, which
    never include a path. The message is its only argument, so it pickles
    (it can cross the Excel export worker's process boundary).
    """

    def __init__(self, message: str = ACCESS_REFUSED_MESSAGE) -> None:
        super().__init__(message)


@contextmanager
def refused_access_as_error(label: Path | str) -> Iterator[None]:
    """Turn DuckDB's external-access refusal (which names the file) path-free."""
    try:
        yield
    except duckdb.PermissionException as exc:
        logger.warning("Refused external access from result database %s", label)
        raise ResultDatabaseAccessError() from exc


def require_no_linked_sidecars(path: Path | str) -> None:
    """Refuse a database whose file or any sidecar DuckDB allows is a symlink."""
    for suffix in SIDECAR_SUFFIXES:
        candidate = Path(f"{path}{suffix}")
        if candidate.is_symlink():
            logger.warning("Refused result database with linked file %s", candidate)
            raise ResultDatabaseAccessError(LINKED_FILE_MESSAGE)


def connect_locked(
    path: Path | str,
    *,
    read_only: bool = True,
    extra_config: dict[str, ConfigValue] | None = None,
) -> duckdb.DuckDBPyConnection:
    """Open ``path`` with external access off and settings locked.

    Read-write is for this process's own cleanup of a database it is about to
    rebuild: writes to the database itself still work.
    """
    require_no_linked_sidecars(path)
    config = {**(extra_config or {}), **LOCKED_READ_CONFIG}
    with refused_access_as_error(path):
        return duckdb.connect(str(path), read_only=read_only, config=config)


def connect_locked_read_only(path: Path | str) -> duckdb.DuckDBPyConnection:
    """Open ``path`` read-only with external access off and settings locked."""
    return connect_locked(path)


@contextmanager
def open_result_database(
    path: Path | str, *, extra_config: dict[str, ConfigValue] | None = None
) -> Iterator[duckdb.DuckDBPyConnection]:
    """Yield a locked read-only connection to ``path`` and close it afterwards.

    DuckDB's refusals, at connect time or in any query run inside the block,
    are re-raised as the path-free :class:`ResultDatabaseAccessError`.

    Every connection one process holds to the same database file must use the
    same settings: DuckDB shares one instance per file and refuses a second
    connection with different settings (``ConnectionException: ... different
    configuration than existing connections``). So every in-process reader of
    a result database uses this locked configuration, with no extra settings.
    ``extra_config`` (e.g. :data:`BOUNDED_READ_CONFIG`) is only for a process
    whose every connection to the file passes the same extras, such as the
    Excel export worker.
    """
    with refused_access_as_error(path):
        connection = connect_locked(path, extra_config=extra_config)
        try:
            yield connection
        finally:
            connection.close()


def connect_sandboxed_memory(
    *,
    attach: Iterable[Path],
    temp_directory: Path,
    allowed_directories: Iterable[Path] = (),
    timezone: str | None = None,
) -> duckdb.DuckDBPyConnection:
    """An in-memory connection that may touch only the listed files/directories.

    ``attach`` lists databases the caller will ATTACH (each is allowed with its
    ``.wal``). ``temp_directory`` must be a private, empty directory: DuckDB
    allows it for spilling. ``allowed_directories`` must be fresh directories
    that hold only files this process writes there.
    """
    databases = list(attach)
    for database in databases:
        require_no_linked_sidecars(database)
    connection = duckdb.connect(":memory:", config=dict(NO_EXTENSION_LOADING))
    try:
        if timezone is not None:
            connection.execute("SET TimeZone = ?", [timezone])
        connection.execute("SET temp_directory = ?", [str(temp_directory)])
        connection.execute("SET allowed_paths = ?", [_wal_paths(databases)])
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
    """Each database path plus the ``.wal`` DuckDB checks when attaching it.

    ``.wal.recovery`` and ``.wal.checkpoint`` are left out: on DuckDB 2.0.0 a
    read-only open or ATTACH ignores them (only read-write recovery uses them),
    with or without these settings. They are still symlink-checked.
    """
    return [str(p) + suffix for p in paths for suffix in ("", ".wal")]
