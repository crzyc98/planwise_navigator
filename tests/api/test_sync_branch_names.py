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
