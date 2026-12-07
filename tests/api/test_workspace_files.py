"""Workspace exports leave out DuckDB spill folders."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import py7zr
import pytest

from planalign_api.services.export_service import ExportService
from planalign_api.services.workspace_files import (
    duckdb_spill_directory,
    iter_workspace_files,
)
from planalign_api.storage.workspace_storage import WorkspaceStorage

pytestmark = pytest.mark.fast

WORKSPACE_ID = "7f3c2a1e-4b5d-4c6e-8f90-1a2b3c4d5e6f"


def _workspace(root: Path) -> Path:
    workspace = root / WORKSPACE_ID
    run = workspace / "scenarios" / "s1" / "runs" / "r1"
    run.mkdir(parents=True)
    (workspace / "workspace.json").write_text(json.dumps({"id": WORKSPACE_ID}))
    (run / "simulation.duckdb").write_bytes(b"db")
    spill = duckdb_spill_directory(run / "simulation.duckdb")
    (spill / "nested").mkdir(parents=True)
    (spill / "duckdb_temp_storage_DEFAULT-0.tmp").write_bytes(b"x" * 4096)
    (spill / "nested" / "block.tmp").write_bytes(b"y")
    return workspace


def _relative(paths: list[Path], root: Path) -> set[str]:
    return {path.relative_to(root).as_posix() for path in paths}


EXPECTED = {"workspace.json", "scenarios/s1/runs/r1/simulation.duckdb"}


def test_spill_directory_is_beside_the_database(tmp_path: Path) -> None:
    database = tmp_path / "run" / "simulation.duckdb"
    assert duckdb_spill_directory(database) == tmp_path / "run/simulation.duckdb.tmp"


def test_walk_skips_spill_folders(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    assert _relative(list(iter_workspace_files(workspace)), workspace) == EXPECTED


def test_walk_leaves_out_file_links_and_folder_links(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "data.csv").write_text("a")
    (workspace / "linked_dir").symlink_to(outside, target_is_directory=True)
    (workspace / "linked.csv").symlink_to(outside / "data.csv")
    (workspace / "inner.json").symlink_to(workspace / "workspace.json")
    assert _relative(list(iter_workspace_files(workspace)), workspace) == EXPECTED


def test_walk_leaves_out_run_dbt_project_folders(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    overlay = workspace / "scenarios" / "s1" / "runs" / "r1" / "dbt_project"
    (overlay / "target").mkdir(parents=True)
    (overlay / "dbt_project.yml").write_text("name: x")
    (overlay / "target" / "manifest.json").write_text("{}")
    assert _relative(list(iter_workspace_files(workspace)), workspace) == EXPECTED


def test_storage_export_file_list_skips_spill_folders(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    storage = WorkspaceStorage(workspaces_root=tmp_path)
    files = storage.get_workspace_files_for_export(WORKSPACE_ID)
    assert _relative(files, workspace) == EXPECTED


def test_manifest_and_archive_skip_spill_folders(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    service = ExportService(MagicMock())
    manifest = service.create_manifest(WORKSPACE_ID, "Spill", workspace)
    assert manifest.contents.file_count == 2
    assert (
        manifest.contents.total_size_bytes == len(json.dumps({"id": WORKSPACE_ID})) + 2
    )

    archive_path = tmp_path / "export.7z"
    service.create_archive(workspace, manifest, archive_path)
    with py7zr.SevenZipFile(archive_path, "r") as archive:
        names = {name for name in archive.getnames() if name != "manifest.json"}
    assert names == EXPECTED
