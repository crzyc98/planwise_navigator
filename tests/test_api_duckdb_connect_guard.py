"""Every DuckDB connection the API makes in-process is locked down or listed here.

Result and ensemble databases can come from workspace archives, copied
folders or a client's selection, so the API and the packages it calls
in-process read them through ``planalign_core.duckdb_access``, which turns
DuckDB file and network access off. A new bare connection fails this test until
it either uses that module or is added below with a reason.
"""

from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path

import pytest

pytestmark = [pytest.mark.fast]

ROOT = Path(__file__).resolve().parents[1]
API = ROOT / "planalign_api"
SCANNED = (
    API,
    ROOT / "planalign_core" / "duckdb_access.py",
    ROOT / "planalign_ensemble",
    ROOT / "planalign_evidence",
    ROOT / "planalign_optimizer",
    # Orchestrator modules the API calls in-process on result databases.
    ROOT / "planalign_orchestrator" / "utils.py",
    ROOT / "planalign_orchestrator" / "calibration_runner.py",
    ROOT / "planalign_orchestrator" / "excel_exporter.py",
    # Read-only connects the API does not reach in-process; listed so a new
    # one is reviewed. The API imports only errors/report/split from
    # planalign_backtest; simulate/predicted run in the param-fit child process.
    ROOT / "planalign_backtest" / "simulate.py",
    ROOT / "planalign_backtest" / "predicted.py",
    ROOT / "planalign_orchestrator" / "change_validation.py",
    ROOT / "planalign_orchestrator" / "state_pipeline_validation.py",
    ROOT / "planalign_cli" / "commands" / "analyze.py",
)

# Module-level duckdb functions that run SQL on the shared default connection.
_DEFAULT_CONNECTION_CALLS = {"sql", "execute", "query", "default_connection"}
_DEFAULT_CONNECTION_PREFIXES = ("read_", "from_")

# finding -> allowed count, with the reason. A finding is "<path>" for a bare
# duckdb.connect, or "<path> <kind>" for the other patterns.
ALLOWED: dict[str, int] = {
    # The helper module itself: the locked connect and the sandboxed memory one.
    "planalign_core/duckdb_access.py": 2,
    # In-memory connections running this codebase's SQL over a census file
    # whose path was validated for SQL; no result database is opened.
    "planalign_api/routers/files.py": 1,
    "planalign_api/services/band_service.py": 2,
    "planalign_api/services/census_analysis_service.py": 1,
    "planalign_api/services/compensation_solver.py": 1,
    "planalign_api/services/deferral_segment_service.py": 1,
    # Includes the memory-limited connection that checks a CSV upload's shape
    # and the in-memory connections for census previews (incl. hire-date split).
    "planalign_api/services/file_service.py": 8,
    "planalign_api/services/opt_out_service.py": 1,
    "planalign_api/services/turnover_service.py": 1,
    # In-memory DataFrame queries, or the import's own Parquet copy.
    "planalign_api/routers/imports.py": 2,
    "planalign_api/services/import_quality.py": 1,
    "planalign_api/services/import_service.py": 5,
    # DESCRIBE a Parquet file the roll-forward job just wrote.
    "planalign_api/services/census_rollforward_jobs.py": 1,
    # In-memory read of parameter-fit snapshot files (job storage, separate change).
    "planalign_api/services/param_fit/history.py": 1,
    # Read-only pool: DatabaseConnectionPool opens it with the locked settings
    # (the run's Excel export, in a spawned worker process).
    "planalign_api/services/simulation/result_handlers.py DatabaseConnectionManager": 1,
    # Ensemble engine writes the aggregate database it is building (CLI and
    # the ensemble job subprocess, never the API process).
    "planalign_ensemble/aggregate.py": 1,
    "planalign_ensemble/attribution.py": 1,
    "planalign_ensemble/provenance.py": 1,
    # The engine's own read-write connections (dbt and engine code legitimately
    # read the census Parquet); read-only pools use the locked connect.
    "planalign_orchestrator/utils.py": 1,
    # Not reached in the API process (see SCANNED): the param-fit child process
    # reads seed databases it just simulated, and CLI-only commands
    # (`planalign validate-change`, state-pipeline validation, `analyze`) read
    # databases the operator names.
    "planalign_backtest/simulate.py": 2,
    "planalign_backtest/predicted.py": 1,
    "planalign_orchestrator/change_validation.py": 4,
    "planalign_orchestrator/state_pipeline_validation.py": 2,
    "planalign_cli/commands/analyze.py": 1,
    # Calibration's own scratch copy: deletes the rows each evaluation rebuilds,
    # in the calibration worker process. Sources are checked before copying.
    "planalign_orchestrator/calibration_runner.py": 1,
}


def _aliases(tree: ast.AST) -> set[str]:
    """Names bound to the duckdb module (``import duckdb [as X]``)."""
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(
                alias.asname or alias.name
                for alias in node.names
                if alias.name == "duckdb"
            )
    return names


def _duckdb_function(node: ast.Call, aliases: set[str]) -> str | None:
    func = node.func
    if (
        isinstance(func, ast.Attribute)
        and isinstance(func.value, ast.Name)
        and func.value.id in aliases
    ):
        return func.attr
    return None


def _default_connection_call(name: str) -> bool:
    return name in _DEFAULT_CONNECTION_CALLS or name.startswith(
        _DEFAULT_CONNECTION_PREFIXES
    )


def _findings(path: Path, source: str | None = None) -> Counter[str]:
    text = path.read_text(encoding="utf-8") if source is None else source
    tree = ast.parse(text, filename=str(path))
    relative = path.relative_to(ROOT).as_posix()
    in_api = path.is_relative_to(API)
    aliases = _aliases(tree)
    found: Counter[str] = Counter()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "duckdb":
            found[f"{relative} from-duckdb-import"] += 1
        if not isinstance(node, ast.Call):
            continue
        name = _duckdb_function(node, aliases)
        if name == "connect":
            found[relative] += 1
        elif in_api and name is not None and _default_connection_call(name):
            found[f"{relative} duckdb.{name}"] += 1
        elif (
            in_api
            and isinstance(node.func, ast.Name)
            and node.func.id == "DatabaseConnectionManager"
        ):
            found[f"{relative} DatabaseConnectionManager"] += 1
    return found


def _scan() -> Counter[str]:
    found: Counter[str] = Counter()
    for target in SCANNED:
        files = [target] if target.is_file() else sorted(target.rglob("*.py"))
        for path in files:
            found.update(_findings(path))
    return found


def test_no_unreviewed_duckdb_connection() -> None:
    found = _scan()
    unexpected = {
        key: count for key, count in found.items() if count > ALLOWED.get(key, 0)
    }
    assert not unexpected, (
        "Open result databases with planalign_core.duckdb_access."
        "open_result_database; add other connections to ALLOWED with a reason: "
        f"{unexpected}"
    )


def test_allowlist_has_no_stale_entries() -> None:
    found = _scan()
    stale = {key: count for key, count in ALLOWED.items() if found[key] < count}
    assert not stale, f"Lower or remove these ALLOWED counts: {stale}"


def test_guard_sees_aliases_and_default_connection_calls() -> None:
    sample = API / "services" / "_guard_sample.py"
    source = (
        "import duckdb as ddb\n"
        "from duckdb import connect\n"
        "ddb.connect('x')\n"
        "ddb.sql('SELECT 1')\n"
        "ddb.read_csv('x')\n"
        "DatabaseConnectionManager('x', read_only=True)\n"
    )
    relative = sample.relative_to(ROOT).as_posix()
    assert _findings(sample, source) == Counter(
        {
            relative: 1,
            f"{relative} from-duckdb-import": 1,
            f"{relative} duckdb.sql": 1,
            f"{relative} duckdb.read_csv": 1,
            f"{relative} DatabaseConnectionManager": 1,
        }
    )
