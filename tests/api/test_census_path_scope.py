"""Census paths stay in their own workspace and out of downloads (#1349)."""

from __future__ import annotations

import io
import json
import shutil
import zipfile
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Iterator

import duckdb
import pytest
import yaml
from fastapi import HTTPException
from fastapi.testclient import TestClient
from openpyxl import load_workbook

import planalign_api.config as api_config
from planalign_api.main import create_app, warn_if_root_reads_as_pattern
from planalign_api.models.export import ConflictResolution
from planalign_api.models.scenario import ScenarioCreate
from planalign_api.models.workspace import WorkspaceCreate
from planalign_api.routers import imports as imports_router
from planalign_api.routers import optimizer as optimizer_router
from planalign_api.services import census_rollforward_jobs
from planalign_api.services.comparison_export_service import ComparisonExportService
from planalign_api.services.database_path_resolver import ResolvedDatabasePath
from planalign_api.services.export_service import ExportService
from planalign_api.services.import_service import ImportService
from planalign_api.services.imported_workspace import prepare_imported_workspace
from planalign_api.services.path_guard import resolve_workspace_file_path
from planalign_api.services.provenance import capture as capture_module
from planalign_api.services.provenance.capture import initialize_manifest
from planalign_api.services.simulation.run_execution import (
    resolve_census_path,
    resolve_census_with_fallback,
    validate_census,
)
from planalign_api.services.sql_security import (
    SQLSecurityError,
    validate_file_path_for_sql,
)
from planalign_api.sessions import get_session_store
from planalign_api.storage.workspace_storage import WorkspaceStorage
from planalign_orchestrator.config import load_simulation_config
from planalign_orchestrator.config.dbt_var_validation import validate_dbt_vars
from planalign_orchestrator.config.export import to_dbt_vars
from planalign_orchestrator.exceptions import ConfigurationError

pytestmark = pytest.mark.fast

OUTSIDE = "The census path points outside this workspace"


def _census(path: Path, rows: int = 3) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with duckdb.connect() as conn:
        conn.execute(
            "COPY (SELECT 'E' || i AS employee_id, DATE '2020-01-01' AS "
            "employee_hire_date, 50000 + i AS employee_gross_compensation "
            f"FROM range({rows}) t(i)) TO '{path}' (FORMAT parquet)"
        )
    return path


def _workspace(storage: WorkspaceStorage, name: str, rows: int = 3) -> str:
    workspace = storage.create_workspace(WorkspaceCreate(name=name), {})
    census = _census(
        storage._workspace_path(workspace.id) / "data" / "census.parquet", rows
    )
    storage.update_base_config_key(
        workspace.id, "setup.census_parquet_path", str(census.resolve())
    )
    return workspace.id


def _setup(config: dict) -> str:
    return config["setup"]["census_parquet_path"]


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
# Workspace import rewrites census paths to the archive's own copy
# ---------------------------------------------------------------------------


def _exported(storage: WorkspaceStorage, workspace_id: str, tmp_path: Path) -> Path:
    scenario = storage.create_scenario(
        workspace_id,
        ScenarioCreate(
            name="Override",
            config_overrides={
                "setup": {"census_parquet_path": _setup(_base(storage, workspace_id))}
            },
        ),
    )
    assert scenario is not None
    out = tmp_path / "archives"
    out.mkdir(exist_ok=True)
    archive, _ = ExportService(storage).export_workspace(workspace_id, out)
    return archive


def _base(storage: WorkspaceStorage, workspace_id: str) -> dict:
    workspace = storage.get_workspace(workspace_id)
    assert workspace is not None
    return workspace.base_config


def _assert_points_at_own_copy(storage: WorkspaceStorage, workspace_id: str) -> None:
    own = storage._workspace_path(workspace_id).resolve() / "data" / "census.parquet"
    assert _setup(_base(storage, workspace_id)) == str(own)
    (scenario,) = storage.list_scenarios(workspace_id)
    assert _setup(scenario.config_overrides) == str(own)
    overrides = storage._scenario_path(workspace_id, scenario.id) / "overrides.yaml"
    assert _setup(yaml.safe_load(overrides.read_text())) == str(own)
    config = {"setup": {"census_parquet_path": _setup(scenario.config_overrides)}}
    validate_census(storage, config, scenario.id, workspace_id)
    assert _setup(config) == str(own)


@pytest.mark.parametrize("resolution", ["rename", "replace"])
def test_import_points_census_at_the_archive_copy(
    tmp_path: Path, resolution: str
) -> None:
    storage = WorkspaceStorage(tmp_path / "workspaces")
    source = _workspace(storage, "Source")
    archive = _exported(storage, source, tmp_path)

    result = ExportService(storage).import_workspace(
        archive,
        conflict_resolution=ConflictResolution(resolution),
        new_name="Copy" if resolution == "rename" else None,
    )

    _assert_points_at_own_copy(storage, result.workspace_id)
    if resolution == "rename":  # the source workspace keeps its own census
        assert _setup(_base(storage, source)).startswith(
            str(storage._workspace_path(source).resolve())
        )


def test_import_from_another_workspaces_root(tmp_path: Path) -> None:
    exporting = WorkspaceStorage(tmp_path / "machine-a" / "workspaces")
    archive = _exported(exporting, _workspace(exporting, "Source"), tmp_path)
    shutil.rmtree(tmp_path / "machine-a")
    storage = WorkspaceStorage(tmp_path / "machine-b" / "workspaces")

    result = ExportService(storage).import_workspace(archive)

    _assert_points_at_own_copy(storage, result.workspace_id)


def _extracted(tmp_path: Path, stored: str, source_id: str | None = "src-id") -> Path:
    extracted = tmp_path / "extracted"
    (extracted / "scenarios").mkdir(parents=True)
    _census(extracted / "data" / "census.parquet")
    (extracted / "data" / "notes.txt").write_text("not a census")
    record = {"name": "Source"} if source_id is None else {"id": source_id}
    (extracted / "workspace.json").write_text(json.dumps(record))
    (extracted / "base_config.yaml").write_text(
        yaml.dump({"setup": {"census_parquet_path": stored}})
    )
    return extracted


@pytest.mark.parametrize(
    ("stored", "rewritten"),
    [
        ("C:\\Users\\a\\workspaces\\src-id\\data\\census.parquet", True),
        ("/srv/workspaces/src-id/data/census.parquet", True),
        ("data/census.parquet", True),
        # A census of some other workspace is not the one the archive carries.
        ("/srv/workspaces/other-id/data/census.parquet", False),
        # The archive has no such file.
        ("/srv/workspaces/src-id/data/missing.parquet", False),
        # The archive has the file, but it is no census file type.
        ("/srv/workspaces/src-id/data/notes.txt", False),
    ],
)
def test_import_rewrites_only_paths_to_the_archive_copy(
    tmp_path: Path, stored: str, rewritten: bool
) -> None:
    assert _imported_census(tmp_path, stored, "src-id") == (
        _own_census(tmp_path) if rewritten else stored
    )


@pytest.mark.parametrize(
    ("stored", "rewritten"),
    [
        ("data/census.parquet", True),
        ("./data/census.parquet", True),
        ("/srv/workspaces/third-id/data/census.parquet", False),
        ("C:\\Users\\a\\workspaces\\third-id\\data\\census.parquet", False),
        ("../third-id/data/census.parquet", False),
        ("scenarios/../data/census.parquet", False),
    ],
)
def test_import_without_a_source_id_rewrites_only_relative_paths(
    tmp_path: Path, stored: str, rewritten: bool
) -> None:
    assert _imported_census(tmp_path, stored, None) == (
        _own_census(tmp_path) if rewritten else stored
    )


def _imported_census(tmp_path: Path, stored: str, source_id: str | None) -> str:
    extracted = _extracted(tmp_path, stored, source_id)
    destination = tmp_path / "workspaces" / "new-id"
    destination.parent.mkdir()

    prepare_imported_workspace(extracted, destination, "new-id", "Copy", [])

    return _setup(yaml.safe_load((extracted / "base_config.yaml").read_text()))


def _own_census(tmp_path: Path) -> str:
    return str(
        (tmp_path / "workspaces").resolve() / "new-id" / "data" / "census.parquet"
    )


# ---------------------------------------------------------------------------
# Run and analysis time: only the own workspace, no substitution
# ---------------------------------------------------------------------------


def test_census_of_another_workspace_is_refused_not_substituted(
    tmp_path: Path,
) -> None:
    storage = WorkspaceStorage(tmp_path / "workspaces")
    a, b = _workspace(storage, "A", rows=3), _workspace(storage, "B", rows=5)
    a_census = _setup(_base(storage, a))
    scenario = storage.create_scenario(
        b,
        ScenarioCreate(
            name="Names A",
            config_overrides={"setup": {"census_parquet_path": a_census}},
        ),
    )
    assert scenario is not None

    for path in (a_census, f"../{a}/data/census.parquet"):
        with pytest.raises(SQLSecurityError, match=OUTSIDE):
            resolve_census_with_fallback(storage, path, b)
        config = {"setup": {"census_parquet_path": path}}
        with pytest.raises(ConfigurationError, match=OUTSIDE) as exc:
            validate_census(storage, config, scenario.id, b)
        assert str(tmp_path) not in exc.value.message
        assert _setup(config) == path


def test_stale_path_into_another_workspace_falls_back(tmp_path: Path) -> None:
    storage = WorkspaceStorage(tmp_path / "workspaces")
    a, b = _workspace(storage, "A"), _workspace(storage, "B")
    stale = str(storage._workspace_path(a) / "data" / "deleted.parquet")
    config = {"setup": {"census_parquet_path": stale}}

    validate_census(storage, config, "scenario", b)

    assert _setup(config) == _setup(_base(storage, b))


def test_own_workspace_paths_still_resolve(tmp_path: Path) -> None:
    storage = WorkspaceStorage(tmp_path / "workspaces")
    ws = _workspace(storage, "W")
    own = storage._workspace_path(ws).resolve() / "data" / "census.parquet"

    assert resolve_census_path(storage, "data/census.parquet", ws) == own
    assert resolve_census_path(storage, str(own), ws) == own
    assert resolve_census_path(storage, "data/missing.parquet", ws) is None


def test_analysis_paths_are_scoped_to_the_workspace(tmp_path: Path) -> None:
    storage = WorkspaceStorage(tmp_path / "workspaces")
    a, b = _workspace(storage, "A"), _workspace(storage, "B")
    root = Path(storage.workspaces_root)

    for path in (
        f"../{a}/data/census.parquet",
        str(root / a / "data" / "census.parquet"),
        f"../{a}/data/missing.parquet",
    ):
        with pytest.raises(SQLSecurityError, match="^Invalid census file path$"):
            resolve_workspace_file_path(root, b, path)
    assert resolve_workspace_file_path(root, b, "data/census.parquet") == (
        storage._workspace_path(b).resolve() / "data" / "census.parquet"
    )


def test_null_byte_is_an_invalid_path(tmp_path: Path) -> None:
    storage = WorkspaceStorage(tmp_path / "workspaces")
    ws = _workspace(storage, "W")

    with pytest.raises(SQLSecurityError, match="null byte"):
        resolve_census_path(storage, "data/c\x00.parquet", ws)
    with pytest.raises(SQLSecurityError, match="null byte"):
        validate_file_path_for_sql(Path("c\x00.parquet"), [tmp_path], context="census")


# ---------------------------------------------------------------------------
# Through the API
# ---------------------------------------------------------------------------


@pytest.fixture()
def client(client_factory) -> TestClient:
    return client_factory(None)


def _api_workspace(client: TestClient, tmp_path: Path, name: str) -> str:
    workspace_id = client.post("/api/workspaces", json={"name": name}).json()["id"]
    _census(tmp_path / "workspaces" / workspace_id / "data" / "census.parquet")
    return workspace_id


def test_saving_a_census_outside_the_workspace_is_refused(
    client: TestClient, tmp_path: Path
) -> None:
    a = _api_workspace(client, tmp_path, "A")
    b = _api_workspace(client, tmp_path, "B")

    for path in (f"../{a}/data/census.parquet", str(tmp_path / "outside.parquet")):
        saved = client.put(
            f"/api/workspaces/{b}",
            json={"base_config": {"setup": {"census_parquet_path": path}}},
        )
        assert saved.status_code == 400
        assert saved.json()["detail"].startswith(OUTSIDE)
        assert str(tmp_path) not in saved.text
        chosen = client.post(
            f"/api/workspaces/{b}/set-census-path", json={"file_path": path}
        )
        assert chosen.status_code == 400
        assert str(tmp_path) not in chosen.text


def test_creating_a_workspace_checks_its_census_path(
    client: TestClient, tmp_path: Path
) -> None:
    a = _api_workspace(client, tmp_path, "A")
    before = sorted(p.name for p in (tmp_path / "workspaces").iterdir())

    refused = client.post(
        "/api/workspaces",
        json={
            "name": "B",
            "base_config": {
                "setup": {"census_parquet_path": f"../{a}/data/census.parquet"}
            },
        },
    )
    created = client.post(
        "/api/workspaces",
        json={
            "name": "C",
            "base_config": {"setup": {"census_parquet_path": "data/census.parquet"}},
        },
    )

    assert refused.status_code == 400
    assert refused.json()["detail"].startswith(OUTSIDE)
    assert created.status_code == 201
    c = created.json()["id"]
    assert sorted(p.name for p in (tmp_path / "workspaces").iterdir()) == sorted(
        [*before, c]
    )
    stored = _setup(_base(WorkspaceStorage(tmp_path / "workspaces"), c))
    assert stored == str(
        (tmp_path / "workspaces").resolve() / c / "data/census.parquet"
    )
    assert _setup(created.json()["base_config"]) == "data/census.parquet"


@pytest.mark.parametrize("name", ["census*.parquet", "c[1].parquet", "c?.parquet"])
def test_saving_a_census_name_duckdb_reads_as_a_pattern_is_refused(
    client: TestClient, tmp_path: Path, name: str
) -> None:
    ws = _api_workspace(client, tmp_path, "W")
    config = {"setup": {"census_parquet_path": f"data/{name}"}}

    saved = client.put(f"/api/workspaces/{ws}", json={"base_config": config})
    previewed = client.post(
        f"/api/workspaces/{ws}/config-preview",
        json={"target": "workspace", "config": config},
    )

    assert saved.status_code == 400
    assert "*, ? and [" in saved.json()["detail"]
    assert previewed.status_code == 422
    assert "*, ? and [" in previewed.json()["detail"]


def test_set_census_path_stores_own_path_and_keeps_as_of_date(
    client: TestClient, tmp_path: Path
) -> None:
    ws = _api_workspace(client, tmp_path, "W")
    imported = _census(tmp_path / "workspaces" / ws / "data" / "imports" / "c.parquet")
    ImportService(tmp_path / "workspaces").register_external_parquet(
        workspace_id=ws,
        storage_path=str(imported),
        original_filename="c.csv",
        row_count=3,
        columns=["employee_id"],
        file_size_bytes=imported.stat().st_size,
        census_as_of_date=date(2025, 12, 31),
    )

    chosen = client.post(
        f"/api/workspaces/{ws}/set-census-path",
        json={"file_path": "data/imports/c.parquet"},
    )

    assert chosen.status_code == 200, chosen.text
    setup = _base(WorkspaceStorage(tmp_path / "workspaces"), ws)["setup"]
    assert setup["census_parquet_path"] == str(imported.resolve())
    assert setup["census_as_of_date"] == "2025-12-31"


def test_compensation_solver_answers_like_other_analyses(
    client: TestClient, tmp_path: Path
) -> None:
    a = _api_workspace(client, tmp_path, "A")
    b = _api_workspace(client, tmp_path, "B")
    linked = tmp_path / "workspaces" / "linked"
    linked.symlink_to(tmp_path / "workspaces" / b)
    body = {"file_path": "data/census.parquet", "target_growth_rate": 0.03}

    other = client.post(
        f"/api/workspaces/{b}/solve-compensation-growth",
        json={**body, "file_path": f"../{a}/data/census.parquet"},
    )
    refused = client.post("/api/workspaces/linked/solve-compensation-growth", json=body)
    analysed = client.post(
        "/api/workspaces/linked/analyze-age-distribution",
        json={"file_path": "data/census.parquet"},
    )

    assert other.status_code == 400
    # Was 200 with default figures; now an error, as the analyses give.
    assert refused.status_code >= 400
    assert analysed.status_code >= 400
    assert "Total headcount" not in refused.text
    for response in (other, refused):
        assert str(tmp_path) not in response.text
        assert str(tmp_path.resolve()) not in response.text


def test_refusals_name_no_server_path(client: TestClient, tmp_path: Path) -> None:
    storage = WorkspaceStorage(tmp_path / "workspaces")
    a = _api_workspace(client, tmp_path, "A")
    b = client.post("/api/workspaces", json={"name": "B"}).json()["id"]
    for path in (
        str(tmp_path / "outside.parquet"),
        f"{storage.workspaces_root}/{a}/data/census.parquet",
    ):
        storage.update_base_config_key(b, "setup.census_parquet_path", path)
        with pytest.raises(HTTPException) as optimizer_error:
            optimizer_router._workspace_baseline_path(b, storage)
        started = client.post(f"/api/workspaces/{b}/census/roll-forward")
        with pytest.raises(SQLSecurityError) as roll_forward_error:
            census_rollforward_jobs._census_path(storage, b, _base(storage, b))
        config = {"setup": {"census_parquet_path": path}}
        with pytest.raises(ConfigurationError) as run_error:
            validate_census(storage, config, "scenario", b)

        assert started.status_code == 409
        assert str(tmp_path) not in started.text
        for shown in (
            str(optimizer_error.value.detail),
            str(roll_forward_error.value),
            run_error.value.message,
        ):
            assert OUTSIDE in shown
            assert str(tmp_path) not in shown


def test_provenance_capture_redacts_server_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A workspaces root outside the home and temp folders, so only its own
    # label can hide it.
    root = Path("/srv/planalign-1349/workspaces")
    census = root / "ws" / "data" / "census.parquet"
    monkeypatch.setattr(api_config.settings, "workspaces_root", root)

    def unreadable(path: Path, logical_name: str) -> None:
        raise OSError(f"[Errno 13] Permission denied: '{path}'")

    monkeypatch.setattr(capture_module, "fingerprint_input", unreadable)
    seeds = tmp_path / "seeds"
    seeds.mkdir()
    run_id = "6f1c3f5e-8f3b-4a59-9d2a-3d2b1c0e4f5a"
    recorder = initialize_manifest(
        run_dir=tmp_path / "runs" / run_id,
        run_id=run_id,
        workspace_id="workspace",
        scenario_id="scenario",
        config={
            "simulation": {"start_year": 2025, "end_year": 2025},
            "setup": {"census_parquet_path": str(census)},
        },
        seed_root=seeds,
        project_root=tmp_path,
    )

    [finding] = [
        item
        for item in recorder.read().capture_findings
        if item.field_path == "census_input"
    ]
    assert "<workspaces>/ws/data/census.parquet" in finding.reason
    assert str(root) not in finding.reason


# ---------------------------------------------------------------------------
# DuckDB glob characters
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["census*.parquet", "census?.parquet", "c[1].parquet"])
def test_glob_characters_are_refused_in_census_file_names(
    tmp_path: Path, name: str
) -> None:
    with pytest.raises(SQLSecurityError, match=r"census file path: the characters"):
        validate_file_path_for_sql(tmp_path / name, [tmp_path], context="census file")

    problems = validate_dbt_vars({"census_parquet_path": str(tmp_path / name)})

    assert [problem["field"] for problem in problems] == ["census_parquet_path"]
    assert "*, ? or [" in problems[0]["message"]


def test_engine_refuses_a_census_path_with_a_null_byte() -> None:
    problems = validate_dbt_vars({"census_parquet_path": "data/census\x00.parquet"})

    assert [problem["field"] for problem in problems] == ["census_parquet_path"]
    assert "null byte" in problems[0]["message"]


def _api_and_engine_agree(path: Path, root: Path) -> bool:
    try:
        validate_file_path_for_sql(path, [root], context="census")
        api_accepts = True
    except SQLSecurityError:
        api_accepts = False
    engine_accepts = validate_dbt_vars({"census_parquet_path": str(path)}) == []
    assert api_accepts == engine_accepts
    return api_accepts


def test_glob_checks_cover_only_the_named_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "Clients [2026]" / "workspaces"
    data = root / "ws" / "data"
    _census(data / "real[1].parquet")
    _census(data / "safe.parquet")
    (data / "dir[1]").mkdir()
    (data / "link.parquet").symlink_to(data / "real[1].parquet")

    assert _api_and_engine_agree(data / "safe.parquet", root)
    assert _api_and_engine_agree(data / "dir[1]" / ".." / "safe.parquet", root)
    assert not _api_and_engine_agree(data / "link.parquet", root)
    monkeypatch.chdir(root / "ws")
    assert _api_and_engine_agree(Path("data/safe.parquet"), root)


def test_engine_vars_from_a_bracketed_checkout_validate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkout = tmp_path / "Clients [2026]" / "planalign"
    census = _census(checkout / "data" / "census_preprocessed.parquet")
    config = load_simulation_config(env_overrides=False)
    setup = getattr(config, "setup")  # an extra section the engine reads
    setup["census_parquet_path"] = str(census)

    assert validate_dbt_vars(to_dbt_vars(config)) == []
    monkeypatch.chdir(checkout)
    assert (
        validate_dbt_vars({"census_parquet_path": "data/census_preprocessed.parquet"})
        == []
    )


@pytest.fixture()
def bracketed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[TestClient, Path]]:
    get_session_store().clear()
    monkeypatch.delenv("PLANALIGN_API_TOKEN", raising=False)
    root = tmp_path / "Clients [2026]" / "workspaces"
    monkeypatch.setattr(
        api_config, "settings", api_config.APISettings(workspaces_root=root)
    )
    yield TestClient(create_app()), root


def test_a_bracketed_workspaces_root_still_works(
    bracketed: tuple[TestClient, Path],
) -> None:
    client, root = bracketed
    ws = client.post("/api/workspaces", json={"name": "W"}).json()["id"]
    csv = b"employee_id,employee_hire_date,employee_birth_date,employee_gross_compensation,active\nE1,2020-01-01,1980-01-01,50000,true\n"

    uploaded = client.post(
        f"/api/workspaces/{ws}/upload",
        files={"file": ("census.csv", io.BytesIO(csv), "text/csv")},
    )
    analysed = client.post(
        f"/api/workspaces/{ws}/analyze-age-distribution",
        json={"file_path": "data/census.parquet"},
    )
    storage = WorkspaceStorage(root)
    config = {"setup": {"census_parquet_path": "data/census.parquet"}}
    validate_census(storage, config, "scenario", ws)

    assert uploaded.status_code < 300, uploaded.text
    assert analysed.status_code == 200, analysed.text
    assert validate_dbt_vars({"census_parquet_path": _setup(config)}) == []


def test_startup_warns_about_a_bracketed_workspaces_root(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    warn_if_root_reads_as_pattern(tmp_path / "plain")
    assert not caplog.records
    warn_if_root_reads_as_pattern(tmp_path / "Clients [2026]")
    assert "DuckDB reads as a file pattern" in caplog.text


# ---------------------------------------------------------------------------
# Parquet file download header
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "header"),
    [
        ("census.parquet", 'attachment; filename="census.parquet"'),
        ('a"b; c.parquet', "attachment; filename*=utf-8''a%22b%3B%20c.parquet"),
        ("Zürich.parquet", "attachment; filename*=utf-8''Z%C3%BCrich.parquet"),
    ],
)
def test_parquet_download_quotes_the_file_name(
    tmp_path: Path, name: str, header: str
) -> None:
    stored = tmp_path / name
    stored.write_bytes(b"PAR1")
    service = SimpleNamespace(
        get_parquet_file=lambda *_: object(),
        resolve_parquet_path=lambda *_: stored,
    )

    response = imports_router.download_parquet_file("ws", "f1", service)  # type: ignore[arg-type]

    assert response.headers["content-disposition"] == header
