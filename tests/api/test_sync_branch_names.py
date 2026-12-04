"""Sync branch names follow ``git check-ref-format --branch`` rules (#1352)."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from planalign_api.models.sync import SyncConfig, SyncInitRequest
from planalign_api.services.git_refs import validate_branch_name

pytestmark = pytest.mark.fast

ACCEPTED = [
    "main",
    "dev",
    "feature/x",
    "release/1.0",
    "a/b/c",
    "a-",
    "a@b",
    "@a",
    "a/HEAD",
    "HEAD/a",
    "x.lock.y",
    "ü-branch",
]

REJECTED = [
    "",
    "-x",
    "-",
    "+main",
    "+",
    "HEAD",
    "@",
    "a..b",
    "a@{b",
    "a b",
    "a~b",
    "a^b",
    "a:b",
    "a?b",
    "a*b",
    "a[b",
    "a\\b",
    "a\tb",
    "a\x7fb",
    "/a",
    "a/",
    "a//b",
    "a.",
    ".",
    ".a",
    "a/.b",
    "a/.",
    "a.lock",
    "a/b.lock",
    "a.lock/b",
]


@pytest.mark.parametrize("name", ACCEPTED)
def test_valid_branch_names_are_accepted(name: str) -> None:
    assert validate_branch_name(name) == name
    assert SyncConfig(branch=name).branch == name
    assert SyncInitRequest(remote_url="https://example.com/r.git", branch=name)


@pytest.mark.parametrize("name", REJECTED)
def test_invalid_branch_names_are_refused(name: str) -> None:
    with pytest.raises(ValueError, match="Invalid branch name"):
        validate_branch_name(name)
    with pytest.raises(ValidationError):
        SyncConfig(branch=name)
    with pytest.raises(ValidationError):
        SyncInitRequest(remote_url="https://example.com/r.git", branch=name)


def test_default_branch_is_still_main() -> None:
    assert SyncConfig().branch == "main"
    assert SyncInitRequest(remote_url="https://example.com/r.git").branch == "main"


def test_service_init_refuses_a_bad_branch_before_touching_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("git")
    from planalign_api.services import sync_service as module

    monkeypatch.setattr(module, "validate_remote_url", lambda url, _settings: url)
    service = module.SyncService(workspaces_root=tmp_path)

    with pytest.raises(module.SyncValidationError, match="Invalid branch name"):
        service.init(remote_url="https://example.com/r.git", branch="--upload-pack=x")

    assert not (tmp_path / ".git").exists()
    assert not (tmp_path / module.SYNC_CONFIG_FILE).exists()


def test_a_stored_branch_git_would_refuse_asks_for_a_new_init(
    tmp_path: Path,
) -> None:
    from planalign_api.services import sync_service as module

    (tmp_path / module.SYNC_CONFIG_FILE).write_text(
        "enabled: true\nbranch: +main\n", encoding="utf-8"
    )
    service = module.SyncService(workspaces_root=tmp_path)

    with pytest.raises(module.SyncValidationError, match="Invalid branch name"):
        service.get_sync_config()


def test_the_sync_config_route_reports_a_stored_bad_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from planalign_api.routers import sync as router
    from planalign_api.services import sync_service as module

    (tmp_path / module.SYNC_CONFIG_FILE).write_text("branch: a..b\n", encoding="utf-8")
    monkeypatch.setattr(
        router, "get_sync_service", lambda: module.SyncService(workspaces_root=tmp_path)
    )
    app = FastAPI()
    app.include_router(router.router)

    response = TestClient(app).get(router.router.prefix + "/config")

    assert response.status_code == 400
    assert "Invalid branch name" in response.json()["detail"]
    assert str(tmp_path) not in response.json()["detail"]


@pytest.mark.parametrize("stored", ["null", "123", "[main]", "{a: b}"])
def test_a_stored_branch_that_is_not_text_gives_the_same_message(
    tmp_path: Path, stored: str
) -> None:
    from planalign_api.services import sync_service as module

    (tmp_path / module.SYNC_CONFIG_FILE).write_text(
        f"enabled: true\nbranch: {stored}\n", encoding="utf-8"
    )
    service = module.SyncService(workspaces_root=tmp_path)

    with pytest.raises(module.SyncValidationError, match="Set up sync again"):
        service.get_sync_config()


def _repo_with_bad_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[object, Path]:
    git = pytest.importorskip("git")
    from planalign_api.services import sync_service as module

    remote = tmp_path / "remote.git"
    git.Repo.init(remote, bare=True)
    root = tmp_path / "workspaces"
    monkeypatch.setattr(module, "validate_remote_url", lambda url, _settings=None: url)
    monkeypatch.setattr(
        module.SyncService, "_allowed_git_protocols", lambda _s: ["file"]
    )
    service = module.SyncService(workspaces_root=root)
    with git.Repo.init(root).config_writer() as writer:
        writer.set_value("user", "name", "Test")
        writer.set_value("user", "email", "test@example.com")
    service.init(remote_url=str(remote), branch="main")
    (root / module.SYNC_CONFIG_FILE).write_text(
        f"enabled: true\nremote: {remote}\nbranch: a..b\n", encoding="utf-8"
    )
    return service, remote


def test_disconnect_works_with_a_stored_bad_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, _ = _repo_with_bad_branch(tmp_path, monkeypatch)

    assert service.disconnect() is True  # type: ignore[attr-defined]

    config = service.get_sync_config()  # type: ignore[attr-defined]
    assert config.enabled is False and config.remote is None
    assert config.branch == "main"
    assert "origin" not in [r.name for r in service._get_repo().remotes]  # type: ignore[attr-defined]


def test_init_works_with_a_stored_bad_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, remote = _repo_with_bad_branch(tmp_path, monkeypatch)

    status = service.init(remote_url=str(remote), branch="dev")  # type: ignore[attr-defined]

    assert status.branch == "dev"
    assert service.get_sync_config().branch == "dev"  # type: ignore[attr-defined]
