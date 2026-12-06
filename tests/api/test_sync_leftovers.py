"""Files left in the workspaces folder by the removed workspace sync.

Installs that used sync keep ``.git/``, ``.gitignore`` and the sync settings
and log files in the workspaces root. They are user data and stay untouched:
nothing lists, serves, exports or cleans them, and ``/api/sync`` is gone.
"""

from __future__ import annotations

import logging
from pathlib import Path

import py7zr
import pytest
from typer.testing import CliRunner

from planalign_api.main import note_leftover_sync_files
from planalign_api.models.workspace import WorkspaceCreate
from planalign_api.services.export_service import ExportService
from planalign_api.services.storage_usage import workspace_totals
from planalign_api.storage.workspace_storage import WorkspaceStorage
from planalign_cli.commands.gc import (
    find_stale_param_fit_scratch,
    prune_workspace_runs,
)
from planalign_cli.main import app as cli_app

pytestmark = [pytest.mark.fast]

_LEFTOVER_FILES = {
    ".gitignore": "*.duckdb\n",
    ".planalign-sync.yaml": "remote_url: https://example.com/w.git\n",
    ".planalign-sync-log.json": "[]\n",
    ".git/HEAD": "ref: refs/heads/main\n",
    ".git/config": "[core]\n",
}


def _plant_leftovers(root: Path) -> None:
    for name, content in _LEFTOVER_FILES.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def _assert_leftovers_untouched(root: Path) -> None:
    for name, content in _LEFTOVER_FILES.items():
        assert (root / name).read_text(encoding="utf-8") == content
    assert sorted(p.name for p in (root / ".git").iterdir()) == ["HEAD", "config"]


def _root_with_one_workspace(tmp_path: Path) -> tuple[Path, WorkspaceStorage, str]:
    root = tmp_path / "workspaces"
    root.mkdir()
    _plant_leftovers(root)
    storage = WorkspaceStorage(root)
    workspace = storage.create_workspace(WorkspaceCreate(name="Real"), {})
    return root, storage, workspace.id


def test_startup_notes_leftover_sync_files_once(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="planalign_api.main")
    note_leftover_sync_files(tmp_path)
    assert not caplog.records

    _plant_leftovers(tmp_path)
    note_leftover_sync_files(tmp_path)

    assert len(caplog.records) == 1
    record = caplog.records[0]
    assert record.levelno == logging.INFO
    assert "docs/runbook.md" in record.getMessage()
    assert str(tmp_path) not in record.getMessage()
    _assert_leftovers_untouched(tmp_path)


def test_leftovers_are_not_listed_served_or_counted(tmp_path, client_factory) -> None:
    client = client_factory(None)
    root = tmp_path / "workspaces"
    root.mkdir(exist_ok=True)
    _plant_leftovers(root)
    created = client.post("/api/workspaces", json={"name": "Real"})
    assert created.status_code == 201

    listed = client.get("/api/workspaces").json()["items"]
    assert [workspace["id"] for workspace in listed] == [created.json()["id"]]
    for hidden in (".git", ".planalign-sync.yaml"):
        assert client.get(f"/api/workspaces/{hidden}").status_code in {400, 404}
    totals = workspace_totals(root)
    assert totals is not None and totals.workspace_count == 1
    _assert_leftovers_untouched(root)


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("get", "/api/sync/status"),
        ("post", "/api/sync/init"),
        ("post", "/api/sync/push"),
    ],
)
def test_sync_routes_are_unknown(client_factory, method: str, path: str) -> None:
    assert getattr(client_factory(None), method)(path).status_code == 404


def test_export_leaves_out_leftovers(tmp_path: Path) -> None:
    root, storage, workspace_id = _root_with_one_workspace(tmp_path)
    out = tmp_path / "archives"
    out.mkdir()

    archive, _ = ExportService(storage).export_workspace(workspace_id, out)

    with py7zr.SevenZipFile(archive, "r") as handle:
        names = handle.getnames()
    assert "workspace.json" in names
    assert not [name for name in names if "git" in name or "sync" in name]
    _assert_leftovers_untouched(root)


def test_gc_leaves_leftovers_alone(tmp_path: Path) -> None:
    root, _, _ = _root_with_one_workspace(tmp_path)

    assert prune_workspace_runs(root, max_runs=0, dry_run=False)["runs"] == 0
    assert find_stale_param_fit_scratch(root, max_age_days=0) == []
    _assert_leftovers_untouched(root)


def test_sync_is_an_unknown_cli_command() -> None:
    result = CliRunner().invoke(cli_app, ["sync", "status"])

    assert result.exit_code == 2
    assert "No such command" in result.output
