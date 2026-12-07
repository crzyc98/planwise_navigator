"""Exports and clean-up stay inside the workspace when it holds links."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from unittest.mock import MagicMock

import duckdb
import py7zr
import pytest

from planalign_api.services.current_result import publish_current_result
from planalign_api.services.export_service import ExportService
from planalign_api.services.path_guard import ProtectedPathError
from planalign_api.services.simulation.run_execution import prepare_dbt_project
from planalign_api.services.workspace_files import iter_workspace_files
from planalign_api.storage.workspace_storage import WorkspaceStorage

pytestmark = pytest.mark.fast

WORKSPACE_ID = str(uuid.uuid4())
SCENARIO_ID = str(uuid.uuid4())
RUN_ID = str(uuid.uuid4())


def _link(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlinks unavailable here: {exc}")


def _run(scenario: Path, run_id: str) -> Path:
    run = scenario / "runs" / run_id
    run.mkdir(parents=True)
    (run / "run_metadata.json").write_text(
        json.dumps({"run_id": run_id, "status": "completed"})
    )
    with duckdb.connect(str(run / "simulation.duckdb")) as connection:
        connection.execute("CREATE TABLE fct_workforce_snapshot AS SELECT 1 AS n")
    return run


def _workspace(root: Path) -> Path:
    workspace = root / WORKSPACE_ID
    scenario = workspace / "scenarios" / SCENARIO_ID
    scenario.mkdir(parents=True)
    (workspace / "workspace.json").write_text(
        json.dumps({"id": WORKSPACE_ID, "name": "Linked"})
    )
    (scenario / "scenario.json").write_text(
        json.dumps({"id": SCENARIO_ID, "workspace_id": WORKSPACE_ID, "name": "Base"})
    )
    _run(scenario, RUN_ID)
    return workspace


def _outside(root: Path) -> Path:
    outside = root / "outside"
    (outside / "nested").mkdir(parents=True)
    (outside / "secret.txt").write_text("outside")
    (outside / "nested" / "data.csv").write_text("outside")
    return outside


def _archive_names(service: ExportService, workspace: Path, out: Path) -> set[str]:
    manifest = service.create_manifest(WORKSPACE_ID, "Linked", workspace)
    service.create_archive(workspace, manifest, out)
    with py7zr.SevenZipFile(out, "r") as archive:
        return set(archive.getnames())


# -- export -------------------------------------------------------------------


def test_export_leaves_out_linked_files_and_folders(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path / "workspaces")
    outside = _outside(tmp_path)
    _link(workspace / "secret.txt", outside / "secret.txt")
    _link(workspace / "scenarios" / "linked", outside / "nested")

    files = {
        p.relative_to(workspace).as_posix() for p in iter_workspace_files(workspace)
    }
    assert "secret.txt" not in files
    assert not any(name.startswith("scenarios/linked") for name in files)

    service = ExportService(MagicMock())
    manifest = service.create_manifest(WORKSPACE_ID, "Linked", workspace)
    real_files = [p for p in workspace.rglob("*") if p.is_file() and not p.is_symlink()]
    assert manifest.contents.file_count == len(real_files)
    names = _archive_names(service, workspace, tmp_path / "export.7z")
    assert "secret.txt" not in names
    assert not any(name.startswith("scenarios/linked") for name in names)


def test_export_of_a_run_with_its_dbt_project_imports_and_shows_results(
    tmp_path: Path,
) -> None:
    workspace = _workspace(tmp_path / "workspaces")
    scenario = workspace / "scenarios" / SCENARIO_ID
    run = scenario / "runs" / RUN_ID
    (run / "seeds").mkdir()
    (run / "seeds" / "seed.csv").write_text("a\n1\n")
    publish_current_result(scenario, RUN_ID)
    overlay = prepare_dbt_project(run)
    if not any(entry.is_symlink() for entry in overlay.iterdir()):
        pytest.skip("dbt project overlay has no links here")

    names = _archive_names(ExportService(MagicMock()), workspace, tmp_path / "x.7z")
    run_prefix = f"scenarios/{SCENARIO_ID}/runs/{RUN_ID}"
    assert not any(name.startswith(f"{run_prefix}/dbt_project") for name in names)
    assert f"{run_prefix}/simulation.duckdb" in names
    assert f"{run_prefix}/seeds/seed.csv" in names

    storage = WorkspaceStorage(tmp_path / "imported")
    result = ExportService(storage).import_workspace(tmp_path / "x.7z")

    context = storage.get_scenario_read_context(result.workspace_id, SCENARIO_ID)
    assert str(context.result_run_id) == RUN_ID
    assert context.database_path is not None and context.database_path.is_file()


def test_manifest_lists_only_scenarios_the_archive_holds(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path / "workspaces")
    outside = tmp_path / "outside"
    (outside / "other").mkdir(parents=True)
    (outside / "other" / "scenario.json").write_text(json.dumps({"name": "Outside"}))
    (outside / "own.json").write_text(json.dumps({"name": "Also outside"}))
    (outside / "workspace.json").write_text(json.dumps({"id": "elsewhere"}))
    _link(workspace / "scenarios" / "other", outside / "other")
    own = workspace / "scenarios" / "own"
    own.mkdir()
    _link(own / "scenario.json", outside / "own.json")
    (workspace / "workspace.json").unlink()
    _link(workspace / "workspace.json", outside / "workspace.json")

    manifest = ExportService(MagicMock()).create_manifest(
        WORKSPACE_ID, "Linked", workspace
    )

    assert manifest.contents.scenarios == ["Base"]
    assert manifest.contents.scenario_count == 1
    assert manifest.contents.checksum_sha256 == ""


def test_walk_refuses_a_linked_workspace_folder(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path / "real")
    linked = tmp_path / "linked"
    _link(linked, workspace)
    with pytest.raises(ValueError):
        list(iter_workspace_files(linked))


# -- deletion -----------------------------------------------------------------


def _relinked(folder: Path, outside_root: Path) -> Path:
    """Move ``folder`` outside the workspace and leave a link in its place."""
    moved = outside_root / folder.name
    folder.rename(moved)
    _link(folder, moved)
    return moved


def _storage_with_runs(
    tmp_path: Path, run_count: int = 1
) -> tuple[WorkspaceStorage, Path]:
    root = tmp_path / "workspaces"
    workspace = _workspace(root)
    scenario = workspace / "scenarios" / SCENARIO_ID
    for _ in range(run_count):
        _run(scenario, str(uuid.uuid4()))
    (tmp_path / "elsewhere").mkdir()
    return WorkspaceStorage(root), workspace


def test_scenario_delete_refuses_a_linked_scenarios_folder(tmp_path: Path) -> None:
    storage, workspace = _storage_with_runs(tmp_path)
    moved = _relinked(workspace / "scenarios", tmp_path / "elsewhere")

    for delete in (storage.delete_scenario, storage.delete_scenario_database):
        with pytest.raises(ProtectedPathError):
            delete(WORKSPACE_ID, SCENARIO_ID)
    assert (moved / SCENARIO_ID / "runs" / RUN_ID / "simulation.duckdb").is_file()


@pytest.mark.parametrize("linked", ["scenarios", "scenario", "runs"])
def test_run_delete_refuses_a_linked_folder_on_the_way(
    tmp_path: Path, linked: str
) -> None:
    storage, workspace = _storage_with_runs(tmp_path)
    folders = {
        "scenarios": workspace / "scenarios",
        "scenario": workspace / "scenarios" / SCENARIO_ID,
        "runs": workspace / "scenarios" / SCENARIO_ID / "runs",
    }
    moved = _relinked(folders[linked], tmp_path / "elsewhere")

    assert storage.delete_run(WORKSPACE_ID, SCENARIO_ID, RUN_ID) is False
    assert any(moved.rglob(f"{RUN_ID}/simulation.duckdb"))


@pytest.mark.parametrize("linked", ["scenarios", "runs"])
def test_run_pruning_refuses_a_linked_folder_on_the_way(
    tmp_path: Path, linked: str
) -> None:
    storage, workspace = _storage_with_runs(tmp_path, run_count=3)
    folders = {
        "scenarios": workspace / "scenarios",
        "runs": workspace / "scenarios" / SCENARIO_ID / "runs",
    }
    moved = _relinked(folders[linked], tmp_path / "elsewhere")

    with pytest.raises(ProtectedPathError):
        storage.cleanup_old_runs(WORKSPACE_ID, SCENARIO_ID, max_runs=1)
    assert len(list(moved.rglob("simulation.duckdb"))) == 4


def test_run_delete_still_removes_a_real_run(tmp_path: Path) -> None:
    storage, workspace = _storage_with_runs(tmp_path)
    assert storage.delete_run(WORKSPACE_ID, SCENARIO_ID, RUN_ID) is True
    assert not (workspace / "scenarios" / SCENARIO_ID / "runs" / RUN_ID).exists()


def test_require_unlinked_within_refuses_a_linked_target(tmp_path: Path) -> None:
    from planalign_core.path_ids import PathIdError, require_unlinked_within

    base = tmp_path / "base"
    (base / "real").mkdir(parents=True)
    try:
        (base / "runs").symlink_to(base / "real", target_is_directory=True)
    except OSError:
        pytest.skip("links cannot be created here")
    with pytest.raises(PathIdError):
        require_unlinked_within(base, base / "runs")
    assert require_unlinked_within(base, base / "real") == base / "real"


def test_require_unlinked_within_refuses_dot_parts(tmp_path: Path) -> None:
    from planalign_core.path_ids import PathIdError, require_unlinked_within

    base = tmp_path / "base"
    (base / "real").mkdir(parents=True)
    outside = tmp_path / "outside"
    (outside / "sub").mkdir(parents=True)
    _link(base / "link", outside)
    with pytest.raises(PathIdError):
        require_unlinked_within(base, base / "nonexistent" / ".." / "link" / "sub")
    with pytest.raises(PathIdError):
        require_unlinked_within(base, base / "real" / ".." / "real")


# -- run details ---------------------------------------------------------------


@pytest.mark.parametrize("linked", ["runs", "run"])
def test_run_details_do_not_read_metadata_through_a_link(
    tmp_path: Path, linked: str
) -> None:
    from planalign_api.routers.simulations import _read_run_metadata

    root = tmp_path / "workspaces"
    scenario = _workspace(root) / "scenarios" / SCENARIO_ID
    assert _read_run_metadata(root, scenario, RUN_ID) == {
        "run_id": RUN_ID,
        "status": "completed",
    }
    folder = scenario / "runs" if linked == "runs" else scenario / "runs" / RUN_ID
    (tmp_path / "elsewhere").mkdir()
    _relinked(folder, tmp_path / "elsewhere")

    assert _read_run_metadata(root, scenario, RUN_ID) is None
