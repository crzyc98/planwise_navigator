"""Every DuckDB connection in the API is either locked down or listed here.

Result databases can come from workspace archives and synced repositories, so
the API reads them through ``planalign_api.services.duckdb_access``, which turns
DuckDB file and network access off. A new bare ``duckdb.connect`` fails this
test until it either uses that module or is added below with a reason.
"""

from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path

import pytest

pytestmark = [pytest.mark.fast]

ROOT = Path(__file__).resolve().parents[1]
SCANNED = (ROOT / "planalign_api", ROOT / "planalign_ensemble" / "studio_reader.py")

# path -> number of bare duckdb.connect calls allowed, with the reason. None of
# these open a result database: each is an in-memory connection running SQL
# written in this codebase over a file the API validated or wrote itself, or
# the API's own write to a database before it runs a simulation into it.
ALLOWED: dict[str, int] = {
    # The helper itself: a sandboxed in-memory connection for ATTACH exports.
    "planalign_api/services/duckdb_access.py": 1,
    # Read a census CSV/Parquet whose path was validated for SQL.
    "planalign_api/routers/files.py": 1,
    "planalign_api/services/band_service.py": 2,
    "planalign_api/services/census_analysis_service.py": 1,
    "planalign_api/services/compensation_solver.py": 1,
    "planalign_api/services/deferral_segment_service.py": 1,
    "planalign_api/services/file_service.py": 6,
    "planalign_api/services/opt_out_service.py": 1,
    "planalign_api/services/turnover_service.py": 1,
    # Query an in-memory DataFrame or write/read the import's own Parquet copy.
    "planalign_api/routers/imports.py": 2,
    "planalign_api/services/import_quality.py": 1,
    "planalign_api/services/import_service.py": 5,
    # DESCRIBE a Parquet file the roll-forward job just wrote.
    "planalign_api/services/census_rollforward_jobs.py": 1,
    # In-memory read of parameter-fit snapshot files (job storage, separate change).
    "planalign_api/services/param_fit/history.py": 1,
    # Deletes out-of-range years from a scenario database before a new run
    # writes to it; returns only row counts.
    "planalign_api/services/simulation/db_cleanup.py": 1,
}


def _is_duckdb_connect(node: ast.Call) -> bool:
    func = node.func
    if isinstance(func, ast.Attribute):
        return (
            func.attr == "connect"
            and isinstance(func.value, ast.Name)
            and func.value.id == "duckdb"
        )
    return False


def _imports_connect(tree: ast.AST) -> bool:
    return any(
        isinstance(node, ast.ImportFrom)
        and node.module == "duckdb"
        and any(alias.name == "connect" for alias in node.names)
        for node in ast.walk(tree)
    )


def _scan() -> Counter[str]:
    found: Counter[str] = Counter()
    for target in SCANNED:
        files = [target] if target.is_file() else sorted(target.rglob("*.py"))
        for path in files:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            relative = path.relative_to(ROOT).as_posix()
            if _imports_connect(tree):
                found[f"{relative} (from duckdb import connect)"] += 1
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and _is_duckdb_connect(node):
                    found[relative] += 1
    return found


def test_no_unreviewed_duckdb_connect_in_api() -> None:
    found = _scan()
    unexpected = {
        path: count for path, count in found.items() if count > ALLOWED.get(path, 0)
    }
    assert not unexpected, (
        "Open result databases with planalign_api.services.duckdb_access."
        "open_result_database; add other connections to ALLOWED with a reason: "
        f"{unexpected}"
    )


def test_allowlist_has_no_stale_entries() -> None:
    found = _scan()
    stale = {path: count for path, count in ALLOWED.items() if found[path] < count}
    assert not stale, f"Lower or remove these ALLOWED counts: {stale}"
