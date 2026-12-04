"""The sqlparse ``.pth`` fix installs itself only in an isolated environment (#1352)."""

from __future__ import annotations

import importlib.util
import logging
import sys
from pathlib import Path
from types import ModuleType

import pytest

from planalign_orchestrator import sqlparse_config

pytestmark = pytest.mark.fast

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def site_packages(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    target = tmp_path / "site-packages"
    target.mkdir()
    monkeypatch.setattr("site.getsitepackages", lambda: [str(target)])
    monkeypatch.setattr(sqlparse_config, "_warned_outside_isolated_environment", False)
    return target


def _interpreter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, venv: bool, conda: bool
) -> None:
    prefix = tmp_path / "prefix"
    prefix.mkdir()
    if conda:
        (prefix / "conda-meta").mkdir()
    monkeypatch.setattr(sys, "prefix", str(tmp_path / "venv") if venv else str(prefix))
    monkeypatch.setattr(sys, "base_prefix", str(prefix))


def test_nothing_is_written_outside_an_isolated_environment(
    site_packages: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _interpreter(tmp_path, monkeypatch, venv=False, conda=False)

    assert sqlparse_config.ensure_pth_installed(silent=True) is False
    assert sqlparse_config.ensure_sitecustomize_installed(silent=True) is False
    assert list(site_packages.iterdir()) == []


def test_one_warning_names_the_install_script(
    site_packages: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _interpreter(tmp_path, monkeypatch, venv=False, conda=False)

    with caplog.at_level(logging.WARNING, logger=sqlparse_config.__name__):
        sqlparse_config.ensure_pth_installed()
        sqlparse_config.ensure_pth_installed()

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "scripts/install_sqlparse_fix.py" in warnings[0].getMessage()


def test_the_process_is_still_configured_outside_an_isolated_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _interpreter(tmp_path, monkeypatch, venv=False, conda=False)

    assert sqlparse_config.configure_sqlparse() is True
    assert sqlparse_config.is_configured()


@pytest.mark.parametrize("venv, conda", [(True, False), (False, True)])
def test_the_pth_is_installed_in_a_virtualenv_or_conda_env(
    site_packages: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    venv: bool,
    conda: bool,
) -> None:
    _interpreter(tmp_path, monkeypatch, venv=venv, conda=conda)

    assert sqlparse_config.ensure_pth_installed(silent=True) is True
    assert (site_packages / "sqlparse_config.pth").is_file()
    assert (site_packages / "_sqlparse_config.py").is_file()


def _install_script() -> ModuleType:
    path = ROOT / "scripts" / "install_sqlparse_fix.py"
    spec = importlib.util.spec_from_file_location("install_sqlparse_fix", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_install_script_works_outside_an_isolated_environment(
    site_packages: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _interpreter(tmp_path, monkeypatch, venv=False, conda=False)

    assert _install_script().install_pth_fix() is True
    assert (site_packages / "sqlparse_config.pth").is_file()


def test_ci_installs_the_fix_with_the_script() -> None:
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    assert 'python -c "import planalign_orchestrator"' not in workflow
    assert workflow.count("python scripts/install_sqlparse_fix.py") >= 3
