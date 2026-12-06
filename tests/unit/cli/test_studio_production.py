"""`planalign studio --production` and the development-mode warning (#1350)."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from typer.testing import CliRunner

from planalign_api.studio_static import STUDIO_BUILD_COMMAND
from planalign_cli.commands import studio

pytestmark = pytest.mark.fast


def _write_build(dist: Path) -> Path:
    dist.mkdir(parents=True)
    (dist / "index.html").write_text("<!doctype html>")
    return dist


class _FakeProcess:
    """Running at the first check after start, stopped at the next."""

    pid = 4242

    def __init__(self) -> None:
        self._polls = 0

    def poll(self) -> int | None:
        self._polls += 1
        return None if self._polls == 1 else 0


@pytest.fixture
def launched(monkeypatch, tmp_path) -> list[dict[str, Any]]:
    """Record every child process launch_studio starts, without starting any."""
    calls: list[dict[str, Any]] = []

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeProcess:
        calls.append({"cmd": cmd, "env": kwargs.get("env", {})})
        return _FakeProcess()

    for name in (
        "PLANALIGN_API_TOKEN",
        "PLANALIGN_API_HOST",
        "PLANALIGN_API_CORS_ORIGINS",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PLANALIGN_API_STUDIO_DIR", str(_write_build(tmp_path / "dist")))
    monkeypatch.setattr(studio, "_processes", [])
    monkeypatch.setattr(studio.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(
        studio.subprocess,
        "run",
        lambda cmd, **kwargs: calls.append({"cmd": cmd, "env": kwargs.get("env")})
        or SimpleNamespace(returncode=0),
    )
    monkeypatch.setattr(studio, "_kill_port", lambda port: True)
    monkeypatch.setattr(studio, "_repair_workspaces_on_startup", lambda: None)
    monkeypatch.setattr(studio.signal, "signal", lambda *args: None)
    monkeypatch.setattr(studio.time, "sleep", lambda seconds: None)
    return calls


def test_production_starts_one_api_process_without_reload_or_npm(launched) -> None:
    with pytest.raises(SystemExit):
        studio.launch_studio(production=True, no_browser=True)

    assert len(launched) == 1
    cmd, env = launched[0]["cmd"], launched[0]["env"]
    assert "--reload" not in cmd
    assert not any("npm" in part for part in cmd)
    assert env["PLANALIGN_API_STUDIO_DIR"] == os.environ["PLANALIGN_API_STUDIO_DIR"]
    assert "PLANALIGN_API_CORS_ORIGINS" not in env


def test_production_api_only_needs_no_build(launched, monkeypatch) -> None:
    monkeypatch.delenv("PLANALIGN_API_STUDIO_DIR")

    with pytest.raises(SystemExit):
        studio.launch_studio(production=True, api_only=True, no_browser=True)

    assert len(launched) == 1
    assert "--reload" not in launched[0]["cmd"]
    assert "PLANALIGN_API_STUDIO_DIR" not in launched[0]["env"]


def test_development_mode_still_reloads_and_starts_vite(launched) -> None:
    with pytest.raises(SystemExit):
        studio.launch_studio(no_browser=True)

    assert "--reload" in launched[0]["cmd"]
    assert any("npm" in part for call in launched[1:] for part in call["cmd"])


def test_production_refuses_frontend_only(capsys) -> None:
    with pytest.raises(SystemExit):
        studio.launch_studio(production=True, frontend_only=True)

    assert "--frontend-only" in capsys.readouterr().out


@pytest.mark.parametrize("reload", [True, False], ids=["reload", "no-reload"])
def test_api_command_reloads_only_when_asked(reload: bool) -> None:
    cmd = studio._api_command("127.0.0.1", 8000, reload=reload)

    assert ("--reload" in cmd) is reload


def test_missing_build_names_the_build_command(capsys, tmp_path) -> None:
    with pytest.raises(SystemExit):
        studio._resolve_studio_build(tmp_path, None)

    assert STUDIO_BUILD_COMMAND in capsys.readouterr().out.replace("\n", "")


def test_stale_build_names_the_build_command(capsys, tmp_path) -> None:
    index = _write_build(tmp_path / "dist") / "index.html"
    (tmp_path / "App.tsx").write_text("export {}")
    os.utime(index, (1_000, 1_000))

    with pytest.raises(SystemExit):
        studio._resolve_studio_build(tmp_path, None)

    out = capsys.readouterr().out.replace("\n", "")
    assert "older than the Studio sources" in out
    assert STUDIO_BUILD_COMMAND in out


def test_current_build_ignores_tests_and_node_modules(tmp_path) -> None:
    (tmp_path / "App.tsx").write_text("export {}")
    os.utime(tmp_path / "App.tsx", (1_000, 1_000))
    dist = _write_build(tmp_path / "dist")
    (tmp_path / "App.test.tsx").write_text("export {}")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "dep.js").write_text("")

    assert studio._resolve_studio_build(tmp_path, None) == dist.resolve()


def test_configured_studio_dir_is_used_as_given(tmp_path) -> None:
    (tmp_path / "App.tsx").write_text("export {}")
    dist = _write_build(tmp_path / "elsewhere")
    os.utime(dist / "index.html", (1_000, 1_000))  # its age is not checked

    assert studio._resolve_studio_build(tmp_path, dist) == dist.resolve()


def test_development_mode_beyond_loopback_warns(capsys) -> None:
    studio._warn_for_dev_servers_beyond_loopback("0.0.0.0", production=False)

    out = capsys.readouterr().out
    assert "Development mode" in out
    assert "--production" in out


@pytest.mark.parametrize(
    ("bind_host", "production"),
    [("127.0.0.1", False), ("::1", False), ("0.0.0.0", True)],
    ids=["loopback-v4", "loopback-v6", "production"],
)
def test_no_development_warning_on_loopback_or_in_production(
    capsys, bind_host, production
) -> None:
    studio._warn_for_dev_servers_beyond_loopback(bind_host, production=production)

    assert capsys.readouterr().out == ""


def test_production_option_reaches_the_launcher(monkeypatch) -> None:
    from planalign_cli import main as cli_main

    received: dict[str, Any] = {}
    monkeypatch.setattr(cli_main, "launch_studio", lambda **kw: received.update(kw))

    result = CliRunner().invoke(cli_main.app, ["studio", "--production"])

    assert result.exit_code == 0, result.output
    assert received["production"] is True


def test_studio_index_has_no_inline_script() -> None:
    # The production policy allows scripts from Studio's own files only.
    import re

    index = Path(__file__).parents[3] / "planalign_studio" / "index.html"
    tags = re.findall(r"<script\b[^>]*>", index.read_text(encoding="utf-8"))

    assert tags
    assert all(" src=" in tag for tag in tags)
