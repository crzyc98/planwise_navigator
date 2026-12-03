"""Census paths stay in their own workspace and out of downloads (#1349)."""

from __future__ import annotations

import zipfile
from pathlib import Path
from types import SimpleNamespace

import duckdb
import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from planalign_api.models.workspace import WorkspaceCreate
from planalign_api.routers import imports as imports_router
from planalign_api.services.comparison_export_service import ComparisonExportService
from planalign_api.services.compensation_solver import CompensationSolver
from planalign_api.services.database_path_resolver import ResolvedDatabasePath
from planalign_api.services.path_guard import resolve_workspace_file_path
from planalign_api.services.simulation.run_execution import (
    resolve_census_path,
    validate_census,
)
from planalign_api.services.sql_security import (
    SQLSecurityError,
    validate_file_path_for_sql,
)
from planalign_api.storage.workspace_storage import WorkspaceStorage
from planalign_orchestrator.config.dbt_var_validation import validate_dbt_vars
from planalign_orchestrator.exceptions import ConfigurationError

pytestmark = pytest.mark.fast


def _storage_with_two_workspaces(tmp_path: Path) -> tuple[WorkspaceStorage, str, str]:
    storage = WorkspaceStorage(tmp_path / "workspaces")
    ids = [
        storage.create_workspace(WorkspaceCreate(name=name), {}).id
        for name in ("source", "copy")
    ]
    return storage, ids[0], ids[1]


def _census(path: Path, content: bytes = b"PAR1dummy") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


# ---------------------------------------------------------------------------
# Comparison export metadata
# ---------------------------------------------------------------------------


def _run_database(run_dir: Path, census_path: str) -> Path:
    run_dir.mkdir(parents=True)
    (run_dir / "config.yaml").write_text(
        f"setup:\n  census_parquet_path: {census_path}\n"
    )
    database = run_dir / "simulation.duckdb"
    with duckdb.connect(str(database)) as conn:
        conn.execute(
            "CREATE TABLE fct_workforce_snapshot AS SELECT 'default' AS scenario_id, "
            "'e1' AS employee_id, 2025 AS simulation_year"
        )
        conn.execute("CREATE TABLE stg_census_data AS SELECT 'e1' AS employee_id")
    return database


def _metadata(path: Path, export_format: str, tmp_path: Path) -> dict[str, str]:
    if export_format == "xlsx":
        sheet = load_workbook(path, read_only=True)["Metadata"]
        rows = list(sheet.iter_rows(values_only=True))[1:]
    elif export_format == "parquet":
        with zipfile.ZipFile(path) as archive:
            archive.extract("metadata.parquet", tmp_path / "extracted")
        with duckdb.connect() as conn:
            rows = conn.execute(
                "SELECT field, value FROM read_parquet(?)",
                [str(tmp_path / "extracted" / "metadata.parquet")],
            ).fetchall()
    else:
        hyperapi = pytest.importorskip("tableauhyperapi")
        with (
            hyperapi.HyperProcess(
                hyperapi.Telemetry.DO_NOT_SEND_USAGE_DATA_TO_TABLEAU,
                parameters={"log_dir": str(tmp_path)},
            ) as hyper,
            hyperapi.Connection(hyper.endpoint, str(path)) as conn,
        ):
            rows = conn.execute_list_query("SELECT field, value FROM metadata")
    return {str(field): str(value) for field, value in rows}


@pytest.mark.parametrize("export_format", ["xlsx", "hyper", "parquet"])
@pytest.mark.parametrize(
    ("stored", "shown"),
    [
        ("{root}/ws-1/data/census.parquet", "ws-1/data/census.parquet"),
        ("/srv/elsewhere/census.parquet", "census.parquet"),
    ],
)
def test_export_metadata_has_no_absolute_census_path(
    tmp_path: Path, export_format: str, stored: str, shown: str
) -> None:
    if export_format == "hyper":
        pytest.importorskip("tableauhyperapi")
    root = tmp_path / "workspaces"
    database = _run_database(
        root / "ws-1" / "scenarios" / "s1" / "runs" / "r1",
        stored.format(root=root.resolve()),
    )
    resolver = SimpleNamespace(
        resolve=lambda *_: ResolvedDatabasePath(
            path=database, source="run", run_id="r1"
        )
    )
    service = ComparisonExportService(
        SimpleNamespace(workspaces_root=root), resolver  # type: ignore[arg-type]
    )
    scenarios = service.resolve_scenarios("ws-1", ["s1"], {"s1": "Base"})
    out = tmp_path / "out"
    out.mkdir()

    path = service.build(scenarios, "W", export_format, out)  # type: ignore[arg-type]

    metadata = _metadata(path, export_format, tmp_path)
    assert metadata["census_path"] == shown
    assert not any(str(tmp_path) in value for value in metadata.values())
    assert not any(value.startswith("/") for value in metadata.values())


# ---------------------------------------------------------------------------
# Census and analysis paths: the run's own workspace only
# ---------------------------------------------------------------------------


def test_run_census_in_another_workspace_is_refused(tmp_path: Path) -> None:
    storage, source, copy = _storage_with_two_workspaces(tmp_path)
    other = _census(storage._workspace_path(source) / "data" / "census.parquet")

    for path in (str(other), f"../{source}/data/census.parquet"):
        with pytest.raises(SQLSecurityError, match="outside allowed directories"):
            resolve_census_path(storage, path, copy)
        config = {"setup": {"census_parquet_path": path}}
        with pytest.raises(ConfigurationError, match="outside allowed directories"):
            validate_census(storage, config, "scenario", copy)


def test_imported_workspace_reads_its_own_copy_of_the_census(tmp_path: Path) -> None:
    """An imported workspace keeps the source's census paths; its own copy is read."""
    storage, source, copy = _storage_with_two_workspaces(tmp_path)
    stored = _census(storage._workspace_path(source) / "data" / "census.parquet")
    own = _census(
        storage._workspace_path(copy) / "data" / "census.parquet", b"PAR1copy"
    )
    config = {"setup": {"census_parquet_path": str(stored.resolve())}}

    validate_census(storage, config, "scenario", copy)

    assert config["setup"]["census_parquet_path"] == str(own.resolve())
    # Once the source workspace is gone, the copy still runs.
    stored.unlink()
    assert resolve_census_path(storage, str(stored), copy) == own.resolve()


def test_own_workspace_census_paths_still_resolve(tmp_path: Path) -> None:
    storage, _, copy = _storage_with_two_workspaces(tmp_path)
    own = _census(storage._workspace_path(copy) / "data" / "imports" / "c.parquet")

    assert resolve_census_path(storage, "data/imports/c.parquet", copy) == (
        own.resolve()
    )
    assert resolve_census_path(storage, str(own), copy) == own.resolve()
    assert resolve_census_path(storage, "data/missing.parquet", copy) is None


def test_analysis_paths_are_scoped_to_the_workspace(tmp_path: Path) -> None:
    storage, source, copy = _storage_with_two_workspaces(tmp_path)
    root = Path(storage.workspaces_root)
    _census(storage._workspace_path(source) / "data" / "only_there.parquet")
    own = _census(storage._workspace_path(copy) / "data" / "census.parquet")

    for path in (
        f"../{source}/data/only_there.parquet",
        str(root / source / "data" / "only_there.parquet"),
        f"../{source}/data/missing.parquet",
    ):
        with pytest.raises(SQLSecurityError, match="^Invalid census file path$"):
            resolve_workspace_file_path(root, copy, path)
    assert resolve_workspace_file_path(root, copy, "data/census.parquet") == (
        own.resolve()
    )
    assert resolve_workspace_file_path(
        root, copy, f"../{source}/data/census.parquet"
    ) == (own.resolve())


def test_compensation_solver_refuses_another_workspace(tmp_path: Path) -> None:
    storage, source, copy = _storage_with_two_workspaces(tmp_path)
    _census(storage._workspace_path(source) / "data" / "census.csv")

    with pytest.raises(SQLSecurityError):
        CompensationSolver(Path(storage.workspaces_root)).solve_with_census(
            copy, f"../{source}/data/census.csv", 0.03
        )


def test_validate_path_endpoint_refuses_another_workspace(
    client_factory, tmp_path: Path
) -> None:
    client: TestClient = client_factory(None)
    ids = [
        client.post("/api/workspaces", json={"name": name}).json()["id"]
        for name in ("A", "B")
    ]
    other = f"../{ids[0]}/data/census.parquet"
    _census(tmp_path / "workspaces" / ids[0] / "data" / "census.parquet")

    response = client.post(
        f"/api/workspaces/{ids[1]}/validate-path", json={"file_path": other}
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "Invalid census file path"


# ---------------------------------------------------------------------------
# DuckDB glob characters
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["census*.parquet", "census?.parquet", "c[1].parquet"])
def test_glob_characters_are_refused_in_census_paths(tmp_path: Path, name: str) -> None:
    with pytest.raises(SQLSecurityError, match=r"census file path: the characters"):
        validate_file_path_for_sql(tmp_path / name, [tmp_path], context="census file")

    problems = validate_dbt_vars({"census_parquet_path": f"/data/{name}"})

    assert [problem["field"] for problem in problems] == ["census_parquet_path"]
    assert "*, ? or [" in problems[0]["message"]


def test_plain_and_long_windows_census_paths_are_accepted(tmp_path: Path) -> None:
    assert validate_file_path_for_sql(
        tmp_path / "census (1).parquet", [tmp_path], context="census"
    ) == str((tmp_path / "census (1).parquet").resolve())
    for path in ("/data/census.parquet", "\\\\?\\C:\\data\\census.parquet"):
        assert validate_dbt_vars({"census_parquet_path": path}) == []


# ---------------------------------------------------------------------------
# Parquet file download header
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "header"),
    [
        ("census.parquet", 'attachment; filename="census.parquet"'),
        (
            'a"b; c.parquet',
            "attachment; filename*=utf-8''a%22b%3B%20c.parquet",
        ),
        ("Zürich.parquet", "attachment; filename*=utf-8''Z%C3%BCrich.parquet"),
    ],
)
def test_parquet_download_quotes_the_file_name(
    tmp_path: Path, name: str, header: str
) -> None:
    stored = _census(tmp_path / name)
    service = SimpleNamespace(
        get_parquet_file=lambda *_: object(),
        resolve_parquet_path=lambda *_: stored,
    )

    response = imports_router.download_parquet_file("ws", "f1", service)  # type: ignore[arg-type]

    assert response.headers["content-disposition"] == header
