"""`planalign studio --production` and the development-mode warning (#1350)."""

from __future__ import annotations

import os
import re
import subprocess
import webbrowser
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from typer.testing import CliRunner

from planalign_api.studio_static import STUDIO_BUILD_COMMAND
from planalign_cli.commands import studio

pytestmark = pytest.mark.fast

_STUDIO_DIR = "PLANALIGN_API_STUDIO_DIR"


def _write_build(dist: Path, mtime: float = 2_000) -> Path:
    dist.mkdir(parents=True)
    (dist / "index.html").write_text("<!doctype html>")
    os.utime(dist / "index.html", (mtime, mtime))
    return dist


def _write_source(path: Path, mtime: float) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("export {}")
    os.utime(path, (mtime, mtime))


class _FakeProcess:
    """Running at the first check after start, stopped at the next."""

    pid = 4242

    def __init__(self) -> None:
        self._polls = 0

    def poll(self) -> int | None:
        self._polls += 1
        return None if self._polls == 1 else 0


@dataclass
class Launch:
    """What launch_studio started, in a throwaway project folder."""

    root: Path
    calls: list[dict[str, Any]] = field(default_factory=list)
    opened: list[str] = field(default_factory=list)

    @property
    def api(self) -> dict[str, Any]:
        return self.calls[0]


@pytest.fixture
def launch(monkeypatch, tmp_path) -> Launch:
    """Run launch_studio against a temporary project without starting anything."""
    root = tmp_path / "project"
    (root / "planalign_api").mkdir(parents=True)
    (root / "planalign_studio").mkdir()
    result = Launch(root)

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeProcess:
        result.calls.append({"cmd": cmd, **kwargs})
        return _FakeProcess()

    def fake_run(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        result.calls.append({"cmd": cmd, **kwargs})
        return SimpleNamespace(returncode=0)

    for name in (
        "PLANALIGN_API_TOKEN",
        "PLANALIGN_API_HOST",
        "PLANALIGN_API_CORS_ORIGINS",
        _STUDIO_DIR,
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(studio, "_PROJECT_ROOT", root)
    monkeypatch.setattr(studio, "_processes", [])
    monkeypatch.setattr(studio.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(studio.subprocess, "run", fake_run)
    monkeypatch.setattr(studio, "_kill_port", lambda port: True)
    monkeypatch.setattr(studio, "_repair_workspaces_on_startup", lambda: None)
    monkeypatch.setattr(studio, "_detect_lan_ip", lambda: "192.0.2.10")
    monkeypatch.setattr(studio.signal, "signal", lambda *args: None)
    monkeypatch.setattr(studio.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(webbrowser, "open", result.opened.append)
    return result


def _run(**options: Any) -> None:
    with pytest.raises(SystemExit):
        studio.launch_studio(**options)


def test_production_starts_one_api_process_without_reload_or_npm(launch) -> None:
    dist = _write_build(launch.root / "planalign_studio" / "dist")

    _run(production=True, no_browser=True)

    assert len(launch.calls) == 1
    assert "--reload" not in launch.api["cmd"]
    assert not any("npm" in part for part in launch.api["cmd"])
    assert launch.api["env"][_STUDIO_DIR] == str(dist.resolve())
    assert "PLANALIGN_API_CORS_ORIGINS" not in launch.api["env"]


def test_production_keeps_api_logs_and_development_discards_them(launch) -> None:
    _write_build(launch.root / "planalign_studio" / "dist")
    _run(production=True, no_browser=True)
    _run(no_browser=True)

    production_api, development_api = launch.calls[0], launch.calls[1]
    assert production_api["stdout"] is None and production_api["stderr"] is None
    assert development_api["stdout"] is subprocess.DEVNULL
    assert development_api["stderr"] is subprocess.DEVNULL


@pytest.mark.parametrize("where", ["environment", "dotenv"])
def test_api_only_and_development_never_serve_a_configured_build(
    launch, monkeypatch, where
) -> None:
    # A bad path proves nothing is resolved or served in these modes.
    if where == "environment":
        monkeypatch.setenv(_STUDIO_DIR, "/does/not/exist")
    else:
        (launch.root / ".env").write_text(f"{_STUDIO_DIR}=/does/not/exist\n")

    _run(production=True, api_only=True, no_browser=True)
    _run(no_browser=True)

    # uvicorn, or planalign_api.run on Windows
    api_calls = [
        call
        for call in launch.calls
        if {"uvicorn", "planalign_api.run"} & set(call["cmd"])
    ]
    assert len(api_calls) == 2
    assert all(call["env"][_STUDIO_DIR] == "" for call in api_calls)


def test_production_with_configured_build_needs_no_studio_sources(
    launch, monkeypatch, tmp_path
) -> None:
    (launch.root / "planalign_studio").rmdir()
    dist = _write_build(tmp_path / "shipped-dist")
    monkeypatch.setenv(_STUDIO_DIR, str(dist))

    _run(production=True, no_browser=True)

    assert launch.api["env"][_STUDIO_DIR] == str(dist.resolve())


def test_development_mode_still_reloads_and_starts_vite(launch) -> None:
    _run(no_browser=True)

    assert "--reload" in launch.api["cmd"]
    assert any("npm" in part for call in launch.calls[1:] for part in call["cmd"])


def test_wildcard_production_bind_opens_an_allowed_address(launch, capsys) -> None:
    _write_build(launch.root / "planalign_studio" / "dist")

    _run(production=True, host="0.0.0.0")

    assert launch.opened == ["http://localhost:8000"]
    out = capsys.readouterr().out
    assert "192.0.2.10 is not in PLANALIGN_API_ALLOWED_HOSTS" in out


def test_wildcard_bind_without_localhost_allowed_opens_an_allowed_host(
    launch, monkeypatch
) -> None:
    _write_build(launch.root / "planalign_studio" / "dist")
    monkeypatch.setenv("PLANALIGN_API_ALLOWED_HOSTS", "studio.example.com")

    _run(production=True, host="0.0.0.0")

    assert launch.opened == ["http://studio.example.com:8000"]


def test_fallback_host_brackets_ipv6_and_names_the_api_when_api_only(
    capsys,
) -> None:
    from planalign_api.config import APISettings

    settings = APISettings(host="0.0.0.0", allowed_hosts=["::1"])

    host = studio._reachable_host("192.0.2.10", 8000, settings, serves_studio=False)

    out = capsys.readouterr().out
    assert host == "[::1]"
    assert "the API is shown at [::1]" in out
    assert "Studio is shown" not in out


def test_specific_production_bind_opens_that_address(launch) -> None:
    _write_build(launch.root / "planalign_studio" / "dist")

    _run(production=True, host="192.0.2.10")

    assert launch.opened == ["http://192.0.2.10:8000"]


@pytest.mark.parametrize(
    ("options", "banner"),
    [
        ({"production": True}, "Serving the built Studio"),
        ({"production": True, "api_only": True}, "Serving the API without auto-reload"),
        ({}, "Launching development servers"),
    ],
    ids=["production", "production-api-only", "development"],
)
def test_startup_banner_names_the_mode(launch, capsys, options, banner) -> None:
    _write_build(launch.root / "planalign_studio" / "dist")

    _run(no_browser=True, **options)

    assert banner in capsys.readouterr().out


def test_production_refuses_frontend_only(capsys) -> None:
    with pytest.raises(SystemExit):
        studio.launch_studio(production=True, frontend_only=True)

    assert "--frontend-only" in capsys.readouterr().out


@pytest.mark.parametrize("reload", [True, False], ids=["reload", "no-reload"])
def test_api_command_reloads_only_when_asked(reload: bool) -> None:
    cmd = studio._api_command("127.0.0.1", 8000, reload=reload)

    assert ("--reload" in cmd) is reload


# ==================== Build checks ====================


def test_missing_build_names_the_build_command(capsys, tmp_path) -> None:
    with pytest.raises(SystemExit):
        studio._resolve_studio_build(tmp_path, None)

    assert STUDIO_BUILD_COMMAND in capsys.readouterr().out.replace("\n", "")


def test_stale_build_warns_and_still_serves(capsys, tmp_path) -> None:
    dist = _write_build(tmp_path / "dist", mtime=1_000)
    _write_source(tmp_path / "App.tsx", mtime=2_000)

    assert studio._resolve_studio_build(tmp_path, None) == dist.resolve()

    out = capsys.readouterr().out.replace("\n", "")
    assert "newer than the build" in out
    assert STUDIO_BUILD_COMMAND in out


@pytest.mark.parametrize(
    "newer_file",
    [
        "App.test.tsx",
        "eslint.config.js",
        "vite-env.d.ts",
        "node_modules/dep/index.js",
        ".cache/file.js",
        "scripts/audit.mjs",
    ],
    ids=[
        "test",
        "tool-config",
        "type-declarations",
        "node-modules",
        "dot-dir",
        "scripts",
    ],
)
def test_build_warning_ignores_non_build_files(capsys, tmp_path, newer_file) -> None:
    _write_source(tmp_path / "App.tsx", mtime=1_000)
    _write_build(tmp_path / "dist", mtime=2_000)
    _write_source(tmp_path / newer_file, mtime=3_000)

    studio._resolve_studio_build(tmp_path, None)

    assert capsys.readouterr().out == ""


def test_build_warning_skips_dangling_symlinks(capsys, tmp_path) -> None:
    _write_build(tmp_path / "dist")
    (tmp_path / "Broken.tsx").symlink_to(tmp_path / "missing.tsx")

    studio._resolve_studio_build(tmp_path, None)

    assert capsys.readouterr().out == ""


def test_configured_studio_dir_is_used_as_given(capsys, tmp_path) -> None:
    _write_source(tmp_path / "App.tsx", mtime=3_000)
    dist = _write_build(tmp_path / "elsewhere", mtime=1_000)

    assert studio._resolve_studio_build(tmp_path, dist) == dist.resolve()
    assert capsys.readouterr().out == ""  # its age is not checked


# ==================== Development-mode note ====================


@pytest.mark.parametrize(
    ("api_only", "frontend_only", "servers"),
    [
        (False, False, ["API auto-reload", "the Vite development server"]),
        (True, False, ["API auto-reload"]),
        (False, True, ["the Vite development server"]),
    ],
    ids=["both", "api-only", "frontend-only"],
)
def test_development_note_names_the_servers_started(
    capsys, api_only, frontend_only, servers
) -> None:
    started = studio._development_servers(False, api_only, frontend_only)
    studio._warn_for_dev_servers_beyond_loopback("0.0.0.0", started)

    out = capsys.readouterr().out.replace("\n", " ")
    assert started == servers
    assert "Development mode" in out and "--production" in out
    assert ("Vite" in out) is (not api_only)
    assert ("auto-reload" in out) is (not frontend_only)


@pytest.mark.parametrize(
    ("bind_host", "production"),
    [("127.0.0.1", False), ("::1", False), ("0.0.0.0", True)],
    ids=["loopback-v4", "loopback-v6", "production"],
)
def test_no_development_note_on_loopback_or_in_production(
    capsys, bind_host, production
) -> None:
    servers = studio._development_servers(production, False, False)
    studio._warn_for_dev_servers_beyond_loopback(bind_host, servers)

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
    index = Path(__file__).parents[3] / "planalign_studio" / "index.html"
    tags = re.findall(r"<script\b[^>]*>", index.read_text(encoding="utf-8"))

    assert tags
    assert all(" src=" in tag for tag in tags)
