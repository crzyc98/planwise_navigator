"""Open result databases with DuckDB file and network access turned off.

Result databases can come from workspace archives and synced repositories, so
the API treats their contents as untrusted. The implementation lives in
:mod:`planalign_core.duckdb_access` so the ensemble, evidence and optimizer
readers the API calls in-process share it; this module re-exports it.

Every ``duckdb.connect`` in ``planalign_api`` goes through this module unless it
is listed in ``tests/test_api_duckdb_connect_guard.py``.
"""

from __future__ import annotations

from planalign_core.duckdb_access import (
    ACCESS_REFUSED_MESSAGE,
    ResultDatabaseAccessError,
    connect_sandboxed_memory,
    open_result_database,
    refused_access_as_error,
)

__all__ = [
    "ACCESS_REFUSED_MESSAGE",
    "ResultDatabaseAccessError",
    "connect_sandboxed_memory",
    "open_result_database",
    "refused_access_as_error",
]
