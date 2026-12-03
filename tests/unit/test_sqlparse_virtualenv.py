"""The sqlparse ``.pth`` fix is written only inside a virtualenv (#1352)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from planalign_orchestrator import sqlparse_config

pytestmark = pytest.mark.fast


@pytest.fixture
def site_packages(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(
        sqlparse_config.site, "getsitepackages", lambda: [str(tmp_path)]
    )
    return tmp_path


def _outside_virtualenv(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "prefix", "/opt/python")
    monkeypatch.setattr(sys, "base_prefix", "/opt/python")


def test_nothing_is_written_outside_a_virtualenv(
    site_packages: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _outside_virtualenv(monkeypatch)

    assert sqlparse_config.ensure_pth_installed(silent=True) is False
    assert sqlparse_config.ensure_sitecustomize_installed(silent=True) is False
    assert list(site_packages.iterdir()) == []


def test_the_process_is_still_configured_outside_a_virtualenv(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _outside_virtualenv(monkeypatch)

    assert sqlparse_config.configure_sqlparse() is True
    assert sqlparse_config.is_configured()


def test_the_pth_is_installed_inside_a_virtualenv(
    site_packages: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "prefix", "/opt/venv")
    monkeypatch.setattr(sys, "base_prefix", "/opt/python")

    assert sqlparse_config.ensure_pth_installed(silent=True) is True
    assert (site_packages / "sqlparse_config.pth").is_file()
    assert (site_packages / "_sqlparse_config.py").is_file()
