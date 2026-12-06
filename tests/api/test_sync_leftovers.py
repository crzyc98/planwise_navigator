"""Files left in the workspaces folder by the removed workspace sync.

Installs that used sync keep ``.git/``, ``.gitignore`` and the sync settings
and log files in the workspaces root. They are user data and stay untouched:
nothing lists, serves, exports, repairs or cleans them, and ``/api/sync`` is
gone. The sync settings left in ``.env`` or the environment are ignored with a
warning instead of stopping the API and CLI from starting.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from pathlib import Path

import py7zr
import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

import planalign_api.config as api_config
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

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SECRET_HOST = "git.example.com"

_LEFTOVER_FILES = {
    ".gitignore": "*.duckdb\n",
    ".planalign-sync.yaml": "remote_url: https://example.com/w.git\n",
    ".planalign-sync-log.json": "[]\n",
    ".git/HEAD": "ref: refs/heads/main\n",
    ".git/config": "[core]\n",
}
_NOTE_TRIGGERS = (".git", ".planalign-sync.yaml", ".planalign-sync-log.json")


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


def _sync_notes(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if "workspace sync" in r.getMessage()]


def test_app_startup_notes_leftover_sync_files_once(
    tmp_path: Path, client_factory, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="planalign_api.main")
    root = tmp_path / "workspaces"
    root.mkdir()
    _plant_leftovers(root)

    with client_factory(None):
        pass

    notes = _sync_notes(caplog)
    assert len(notes) == 1
    assert notes[0].levelno == logging.INFO
    assert "docs/runbook.md" in notes[0].getMessage()
    assert str(tmp_path) not in notes[0].getMessage()
    _assert_leftovers_untouched(root)


@pytest.mark.parametrize("name", _NOTE_TRIGGERS)
def test_each_sync_leftover_triggers_the_note(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, name: str
) -> None:
    caplog.set_level(logging.INFO, logger="planalign_api.main")
    (tmp_path / ".gitignore").write_text("*.duckdb\n", encoding="utf-8")
    note_leftover_sync_files(tmp_path)
    assert not _sync_notes(caplog)  # .gitignore alone may have other uses

    (tmp_path / name).mkdir()
    note_leftover_sync_files(tmp_path)

    assert len(_sync_notes(caplog)) == 1


def test_leftovers_are_not_listed_served_or_deleted(tmp_path, client_factory) -> None:
    client = client_factory(None)
    root = tmp_path / "workspaces"
    root.mkdir(exist_ok=True)
    _plant_leftovers(root)
    created = client.post("/api/workspaces", json={"name": "Real"})
    assert created.status_code == 201

    listed = client.get("/api/workspaces").json()["items"]
    assert [workspace["id"] for workspace in listed] == [created.json()["id"]]
    for request in (
        client.get("/api/workspaces/.git"),
        client.delete("/api/workspaces/.git"),
        client.post("/api/workspaces/.git/export"),
    ):
        assert request.status_code == 400
        assert request.json()["detail"] == "workspace_id is not a valid identifier"
    _assert_leftovers_untouched(root)


def test_storage_totals_leave_out_leftovers(tmp_path: Path) -> None:
    root, _, _ = _root_with_one_workspace(tmp_path)
    big = 4 * 1024 * 1024
    (root / ".git" / "objects").mkdir()
    (root / ".git" / "objects" / "pack").write_bytes(b"\0" * big)

    totals = workspace_totals(root)

    assert totals is not None
    assert totals.workspace_count == 1
    assert totals.total_bytes < big


def test_workspace_repair_skips_leftovers(tmp_path: Path) -> None:
    root, storage, _ = _root_with_one_workspace(tmp_path)
    before = sorted(path.relative_to(root) for path in root.rglob("*"))

    report = storage.repair_workspaces()

    assert report["workspaces_scanned"] == 1
    assert report["repairs"] == []
    assert report["errors"] == []
    assert sorted(path.relative_to(root) for path in root.rglob("*")) == before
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
    leftover_names = {name.split("/")[0] for name in _LEFTOVER_FILES}
    assert not leftover_names & {name.split("/")[0] for name in names}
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


# --- Retired sync settings ------------------------------------------------


@pytest.fixture()
def retired_settings_env(monkeypatch):
    """No retired settings in the environment, and a fresh warn-once cache."""
    for name in api_config.RETIRED_SETTINGS:
        monkeypatch.delenv(name, raising=False)
    api_config._warn_retired_settings.cache_clear()
    yield
    api_config._warn_retired_settings.cache_clear()


def _retired_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("Ignoring PLANALIGN_API_GIT_REMOTE_")
    ]


def test_retired_settings_in_env_file_are_ignored_with_one_warning(
    tmp_path: Path, retired_settings_env, caplog: pytest.LogCaptureFixture
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"PLANALIGN_API_GIT_REMOTE_ALLOWED_HOSTS={_SECRET_HOST}\n"
        "PLANALIGN_API_GIT_REMOTE_ALLOWED_SCHEMES=https\n"
        "planalign_api_git_remote_allow_private_networks=true\n",
        encoding="utf-8",
    )

    for _ in range(3):
        api_config.APISettings(_env_file=env_file)  # type: ignore[call-arg]

    warnings = _retired_warnings(caplog)
    assert len(warnings) == 1
    assert all(name in warnings[0] for name in api_config.RETIRED_SETTINGS)
    assert "docs/runbook.md" in warnings[0]
    assert _SECRET_HOST not in warnings[0] and "true" not in warnings[0]


def test_retired_settings_in_process_environment_warn(
    tmp_path: Path, retired_settings_env, monkeypatch, caplog
) -> None:
    monkeypatch.setenv("PLANALIGN_API_GIT_REMOTE_ALLOWED_HOSTS", _SECRET_HOST)

    api_config.APISettings(_env_file=tmp_path / ".env")  # type: ignore[call-arg]

    warnings = _retired_warnings(caplog)
    assert len(warnings) == 1
    assert "PLANALIGN_API_GIT_REMOTE_ALLOWED_HOSTS" in warnings[0]
    assert _SECRET_HOST not in warnings[0]


def test_other_unknown_settings_in_env_file_are_still_refused(
    tmp_path: Path, retired_settings_env
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("PLANALIGN_API_NOT_A_SETTING=1\n", encoding="utf-8")

    with pytest.raises(ValidationError, match="planalign_api_not_a_setting"):
        api_config.APISettings(_env_file=env_file)  # type: ignore[call-arg]


def test_cli_starts_and_shows_the_warning_with_retired_settings_in_env_file(
    tmp_path: Path,
) -> None:
    (tmp_path / ".env").write_text(
        f"PLANALIGN_API_GIT_REMOTE_ALLOWED_HOSTS={_SECRET_HOST}\n", encoding="utf-8"
    )
    env = {
        key: value
        for key, value in os.environ.items()
        if key.upper() not in api_config.RETIRED_SETTINGS
    }
    env["PYTHONPATH"] = str(_REPO_ROOT)

    result = subprocess.run(
        [sys.executable, "-c", "from planalign_cli.main import app; app(['--help'])"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "Usage" in result.stdout
    assert result.stderr.count("Ignoring PLANALIGN_API_GIT_REMOTE_ALLOWED_HOSTS") == 1
    assert _SECRET_HOST not in result.stderr
