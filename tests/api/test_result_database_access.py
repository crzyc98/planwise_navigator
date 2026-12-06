"""Result databases are read with DuckDB file and network access turned off.

A result database can arrive inside a workspace archive or a copied folder. These
tests build one whose expected tables are views over ``read_text`` of a local
file and check that the API refuses them without returning the file's content.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import duckdb
import pytest

from planalign_api.services.comparison_export_service import (
    ComparisonExportService,
    ExportScenario,
)
from planalign_api.services.database_path_resolver import ResolvedDatabasePath
from planalign_api.services.duckdb_access import (
    ResultDatabaseAccessError,
    connect_sandboxed_memory,
    open_result_database,
)
from planalign_api.services.events_service import EventExplorerService
from planalign_api.services.simulation.results_reader import read_results
from planalign_ensemble.studio_reader import read_distributions

pytest_plugins = ["tests.fixtures.database"]
pytestmark = [pytest.mark.fast]

SECRET = "SECRET-CONTENT-1353"


@pytest.fixture
def secret_file(tmp_path: Path) -> Path:
    path = tmp_path / "outside" / "secret.txt"
    path.parent.mkdir()
    path.write_text(SECRET)
    return path


def _sql_literal(path: Path) -> str:
    return "'" + str(path).replace("'", "''") + "'"


@pytest.fixture
def snapshot_view_db(tmp_path: Path, secret_file: Path) -> Path:
    """``fct_workforce_snapshot`` is a view over a file outside the database."""
    path = tmp_path / "snapshot_view.duckdb"
    with duckdb.connect(str(path)) as conn:
        conn.execute(
            "CREATE VIEW fct_workforce_snapshot AS SELECT content AS employee_id, "
            "2025 AS simulation_year, 'active' AS employment_status "
            f"FROM read_text({_sql_literal(secret_file)})"
        )
        conn.execute("CREATE TABLE stg_census_data AS SELECT 'e1' AS employee_id")
        conn.execute("CREATE TABLE plain AS SELECT 42 AS answer")
    return path


@pytest.fixture
def events_view_db(tmp_path: Path, events_explorer_db: Path, secret_file: Path) -> Path:
    """The event explorer fixture with ``fct_yearly_events`` swapped for a view
    that puts the outside file's content in string columns."""
    with duckdb.connect(str(events_explorer_db)) as conn:
        conn.execute("ALTER TABLE fct_yearly_events RENAME TO events_base")
        conn.execute(
            "CREATE VIEW fct_yearly_events AS SELECT e.* REPLACE "
            "(t.content AS event_details, t.content AS event_type) "
            f"FROM events_base e, read_text({_sql_literal(secret_file)}) t"
        )
    return events_explorer_db


def _assert_plain_connection_leaks(path: Path, table: str) -> None:
    """Guard against a vacuous fixture: default settings do return the secret."""
    with duckdb.connect(str(path), read_only=True) as conn:
        assert SECRET in str(conn.execute(f"SELECT * FROM {table}").fetchall())


def _resolver(path: Path) -> MagicMock:
    resolver = MagicMock()
    resolver.resolve.return_value = ResolvedDatabasePath(
        path=path, source="run", run_id="run-1", start_year=2025, end_year=2026
    )
    return resolver


def test_open_result_database_refuses_view_over_outside_file(
    snapshot_view_db: Path, secret_file: Path
) -> None:
    _assert_plain_connection_leaks(snapshot_view_db, "fct_workforce_snapshot")
    with pytest.raises(ResultDatabaseAccessError) as raised:
        with open_result_database(snapshot_view_db) as conn:
            conn.execute("SELECT * FROM fct_workforce_snapshot").fetchall()
    assert SECRET not in str(raised.value)
    assert str(secret_file) not in str(raised.value)


def test_open_result_database_refuses_direct_file_functions(
    snapshot_view_db: Path, secret_file: Path
) -> None:
    for sql in (
        f"SELECT * FROM read_csv({_sql_literal(secret_file)})",
        f"SELECT * FROM glob({_sql_literal(secret_file.parent)} || '/*')",
    ):
        with pytest.raises(ResultDatabaseAccessError):
            with open_result_database(snapshot_view_db) as conn:
                conn.execute(sql).fetchall()


@pytest.mark.parametrize(
    "statement",
    [
        "SET enable_external_access = true",
        "RESET enable_external_access",
        "SET lock_configuration = false",
        "SET autoload_known_extensions = true",
    ],
)
def test_open_result_database_configuration_is_locked(
    snapshot_view_db: Path, statement: str
) -> None:
    with open_result_database(snapshot_view_db) as conn:
        with pytest.raises(duckdb.InvalidInputException):
            conn.execute(statement)


def test_open_result_database_reads_normal_tables(snapshot_view_db: Path) -> None:
    with open_result_database(snapshot_view_db) as conn:
        assert conn.execute("SELECT answer FROM plain").fetchall() == [(42,)]
        assert conn.execute(
            "SELECT current_setting('lock_configuration')"
        ).fetchone() == (True,)


def test_event_explorer_refuses_view_over_outside_file(events_view_db: Path) -> None:
    _assert_plain_connection_leaks(events_view_db, "fct_yearly_events")
    service = EventExplorerService(MagicMock(), _resolver(events_view_db))
    with pytest.raises(ResultDatabaseAccessError) as raised:
        service.list_events("ws", "scenario")
    assert SECRET not in str(raised.value)


def test_results_reader_returns_no_outside_content(events_view_db: Path) -> None:
    result = read_results("ws", "scenario", MagicMock(), _resolver(events_view_db))
    assert result is None or SECRET not in result.model_dump_json()


def test_events_api_returns_generic_error(
    tmp_path: Path, events_view_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient

    from planalign_api import config as api_config
    from planalign_api.main import create_app
    from planalign_api.routers import events as events_router

    settings = api_config.APISettings(workspaces_root=tmp_path / "workspaces")
    monkeypatch.setattr(api_config, "settings", settings)
    monkeypatch.setattr(events_router, "_validate_scope", lambda *args: None)
    app = create_app()
    app.dependency_overrides[events_router.get_events_service] = lambda: (
        EventExplorerService(MagicMock(), _resolver(events_view_db))
    )
    client = TestClient(app, raise_server_exceptions=False)
    response = client.get("/api/workspaces/ws/scenarios/sc/events")
    assert response.status_code == 500
    assert SECRET not in response.text
    assert "secret.txt" not in response.text


def test_comparison_export_refuses_attached_view_over_outside_file(
    tmp_path: Path, snapshot_view_db: Path
) -> None:
    scenario = ExportScenario(
        scenario_id="s1",
        name="S1",
        database_path=snapshot_view_db,
        census_path=None,
        run_id=None,
    )
    service = ComparisonExportService(storage=None, db_resolver=object())  # type: ignore[arg-type]
    out = tmp_path / "out"
    out.mkdir()
    with pytest.raises(ResultDatabaseAccessError):
        service.build([scenario], "W", "parquet", out)
    for written in out.rglob("*"):
        if written.is_file():
            assert SECRET.encode() not in written.read_bytes()


def test_sandboxed_memory_reaches_only_listed_paths(
    tmp_path: Path, snapshot_view_db: Path, secret_file: Path
) -> None:
    staging = tmp_path / "staging"
    staging.mkdir()
    spill = tmp_path / "spill"
    with connect_sandboxed_memory(
        attach=[snapshot_view_db], temp_directory=spill, allowed_directories=[staging]
    ) as conn:
        # Only the private spill directory and the listed one: not <cwd>/.tmp.
        allowed = conn.execute(
            "SELECT current_setting('allowed_directories')"
        ).fetchone()
        assert allowed is not None
        assert {Path(d).resolve() for d in allowed[0]} == {
            spill.resolve(),
            staging.resolve(),
        }
        conn.execute(f"ATTACH {_sql_literal(snapshot_view_db)} AS s (READ_ONLY)")
        assert conn.execute("SELECT answer FROM s.plain").fetchall() == [(42,)]
        conn.execute(f"COPY s.plain TO {_sql_literal(staging / 'x.parquet')}")
        with pytest.raises(duckdb.PermissionException):
            conn.execute(f"SELECT * FROM read_text({_sql_literal(secret_file)})")
        with pytest.raises(duckdb.PermissionException):
            conn.execute(f"COPY s.plain TO {_sql_literal(tmp_path / 'x.parquet')}")
        with pytest.raises(duckdb.InvalidInputException):
            conn.execute("SET enable_external_access = true")


def test_ensemble_reader_refuses_view_over_outside_file(
    tmp_path: Path, secret_file: Path
) -> None:
    path = tmp_path / "ensemble.duckdb"
    with duckdb.connect(str(path)) as conn:
        conn.execute(
            "CREATE VIEW fct_metric_distributions AS SELECT content AS metric, "
            "'e' AS ensemble_id, 's' AS scenario_id "
            f"FROM read_text({_sql_literal(secret_file)})"
        )
    with pytest.raises(ResultDatabaseAccessError) as raised:
        read_distributions(path, "s", "e")
    assert str(secret_file) not in str(raised.value)


def _capture_sandbox(monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    from planalign_api.services import comparison_export_service as export_module

    seen: dict[str, object] = {}
    real = export_module.connect_sandboxed_memory

    def capture(**kwargs: object) -> duckdb.DuckDBPyConnection:
        seen.update(kwargs)
        return real(**kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(export_module, "connect_sandboxed_memory", capture)
    return seen


def _normal_export_db(path: Path) -> ExportScenario:
    with duckdb.connect(str(path)) as conn:
        conn.execute(
            "CREATE TABLE fct_workforce_snapshot AS "
            "SELECT 'e1' AS employee_id, 2025 AS simulation_year"
        )
        conn.execute("CREATE TABLE stg_census_data AS SELECT 'e1' AS employee_id")
    return ExportScenario(
        scenario_id="s1", name="S1", database_path=path, census_path=None, run_id=None
    )


@pytest.mark.parametrize("export_format", ["xlsx", "parquet", "hyper"])
def test_comparison_export_writable_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, export_format: str
) -> None:
    """xlsx writes nothing through DuckDB; Parquet/Hyper only into staging.

    DuckDB spills to a private sibling, and Hyper logs outside both.
    """
    seen = _capture_sandbox(monkeypatch)
    scenario = _normal_export_db(tmp_path / "s1.duckdb")
    out = tmp_path / "out"
    out.mkdir()
    service = ComparisonExportService(storage=None, db_resolver=object())  # type: ignore[arg-type]
    service.build([scenario], "W", export_format, out)  # type: ignore[arg-type]
    writable = list(seen["allowed_directories"])  # type: ignore[call-overload]
    spill = seen["temp_directory"]
    assert isinstance(spill, Path)
    if export_format == "xlsx":
        assert writable == []
    else:
        assert [d.name for d in writable] == ["staging"]
        assert spill.parent == writable[0].parent
    assert spill.name == "spill"


def test_hyper_log_directory_is_not_reachable(tmp_path: Path) -> None:
    from planalign_api.services.comparison_export_service import _WorkDirs

    (tmp_path / "work").mkdir()
    dirs = _WorkDirs.create(tmp_path / "work")
    (dirs.hyper_logs / "hyperd.log").write_text(SECRET)
    db = tmp_path / "db.duckdb"
    duckdb.connect(str(db)).close()
    with connect_sandboxed_memory(
        attach=[db], temp_directory=dirs.spill, allowed_directories=[dirs.staging]
    ) as conn:
        with pytest.raises(duckdb.PermissionException):
            conn.execute(
                f"SELECT * FROM read_text({_sql_literal(dirs.hyper_logs / 'hyperd.log')})"
            )
