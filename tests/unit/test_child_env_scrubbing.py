"""Child processes never get the Studio API's credentials (#1359)."""

from __future__ import annotations

import ast
import os
import queue
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from planalign_cli.commands import studio
from planalign_orchestrator import excel_exporter, model_dependency_analyzer
from planalign_orchestrator import network_utils, run_pool

pytestmark = pytest.mark.fast

TOKEN = "PLANALIGN_API_TOKEN"
SECRET = "PLANALIGN_API_SESSION_SECRET"


@pytest.fixture(autouse=True)
def credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(TOKEN, "t" * 40)
    monkeypatch.setenv(SECRET, "s" * 40)


def _assert_scrubbed(env: dict[str, str]) -> None:
    assert TOKEN not in env
    assert SECRET not in env
    assert "PATH" in env


def test_frontend_env_has_no_api_credentials() -> None:
    _assert_scrubbed(studio._frontend_env("127.0.0.1", 8000, "localhost"))


@pytest.mark.parametrize(
    "host",
    [
        "127.0.0.1",
        "::1",
        "0.0.0.0",
        "localhost",
        "studio-1.example.com",
        "studio_1.example.com.",
    ],
)
def test_bind_host_accepts_addresses_and_host_names(host: str) -> None:
    assert studio._resolve_bind_host(host) == host


@pytest.mark.parametrize(("host", "bound"), [("[::1]", "::1"), ("[::]", "::")])
def test_bracketed_ipv6_host_is_bound_without_brackets(host: str, bound: str) -> None:
    assert studio._resolve_bind_host(host) == bound


def test_blank_flag_falls_through_to_the_variable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PLANALIGN_API_HOST", "0.0.0.0")

    assert studio._resolve_bind_host(" ") == "0.0.0.0"


@pytest.mark.parametrize(
    "host",
    [
        "127.0.0.1 & calc",
        "host;rm",
        "a b",
        "-leading.example",
        "x" * 254,
        "a..b",
        "::1%&calc",
        "fe80::1%eth0",
        "[127.0.0.1]",
        "[localhost]",
        "[::1%&calc]",
    ],
)
def test_bind_host_refuses_anything_else(host: str) -> None:
    with pytest.raises(SystemExit):
        studio._resolve_bind_host(host)


def test_windows_listener_matches_the_whole_port() -> None:
    listening = "  TCP    0.0.0.0:8000    0.0.0.0:0    LISTENING    4321"

    assert studio._windows_listener_pid(listening, 8000) == 4321
    assert studio._windows_listener_pid(listening, 800) is None
    assert (
        studio._windows_listener_pid(listening.replace("8000", "80001"), 8000) is None
    )
    # The remote address holds the port, the local one does not.
    remote = "  TCP    10.0.0.5:5173    10.0.0.9:8000    ESTABLISHED    99"
    assert studio._windows_listener_pid(remote, 8000) is None
    assert (
        studio._windows_listener_pid(
            "  TCP    [::]:8000    [::]:0    LISTENING    7", 8000
        )
        == 7
    )


def test_proxy_helper_scrubs_inherited_and_given_environments() -> None:
    config = SimpleNamespace(
        proxy=SimpleNamespace(http_proxy=None, https_proxy=None, no_proxy=[]),
        certificates=SimpleNamespace(ca_bundle_path=None),
        timeouts=SimpleNamespace(total_timeout=5),
    )
    done = subprocess.CompletedProcess(args=["x"], returncode=0, stdout="", stderr="")
    with (
        patch.object(network_utils, "load_network_config", return_value=config),
        patch.object(network_utils.subprocess, "run", return_value=done) as run,
    ):
        network_utils.test_subprocess_with_proxy(["x"])
        _assert_scrubbed(run.call_args.kwargs["env"])
        network_utils.test_subprocess_with_proxy(["x"], env=dict(os.environ))
        _assert_scrubbed(run.call_args.kwargs["env"])


def test_dbt_compile_env_is_scrubbed_untracked_and_pinned(tmp_path: Path) -> None:
    (tmp_path / "profiles.yml").write_text("planalign: {}\n")

    env = model_dependency_analyzer._dbt_compile_env(tmp_path)

    _assert_scrubbed(env)
    assert env["DO_NOT_TRACK"] == "1"
    assert env["DBT_PROFILES_DIR"] == str(tmp_path.resolve())
    assert "DBT_PROFILES_DIR" not in {
        key
        for key in model_dependency_analyzer._dbt_compile_env(tmp_path / "none")
        if key not in os.environ
    }


def test_manifest_compile_uses_the_environments_dbt(tmp_path: Path) -> None:
    analyzer = model_dependency_analyzer.ModelDependencyAnalyzer(tmp_path)
    with (
        patch.object(
            model_dependency_analyzer, "find_dbt_executable", return_value="/venv/dbt"
        ),
        patch.object(model_dependency_analyzer.subprocess, "run") as run,
        pytest.raises(RuntimeError, match="Failed to load dbt manifest"),
    ):
        analyzer._load_dbt_manifest()

    assert run.call_args.args[0] == ["/venv/dbt", "compile", "--threads", "1"]
    _assert_scrubbed(run.call_args.kwargs["env"])


def test_git_metadata_calls_are_scrubbed() -> None:
    done = subprocess.CompletedProcess(
        args=["git"], returncode=0, stdout="x", stderr=""
    )
    with patch.object(excel_exporter.subprocess, "run", return_value=done) as run:
        excel_exporter.ExcelExporter._get_git_metadata(SimpleNamespace())  # type: ignore[arg-type]

    assert run.call_count == 3
    for call in run.call_args_list:
        _assert_scrubbed(call.kwargs["env"])


def test_scenario_worker_drops_credentials_on_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A copy, so the worker's clean-up does not touch this process's variables.
    real = os.environ
    environ = dict(real)
    monkeypatch.setattr(os, "environ", environ)
    monkeypatch.setattr(run_pool.os, "setsid", lambda: None, raising=False)
    monkeypatch.setattr(run_pool.signal, "signal", lambda *args: None)
    umask: list[bool] = []
    monkeypatch.setattr(
        run_pool, "restrict_file_permissions", lambda: umask.append(True)
    )
    jobs: queue.Queue[Any] = queue.Queue()
    jobs.put(None)

    run_pool._worker_loop(jobs, queue.Queue(), lambda job: {})

    assert TOKEN not in environ
    assert SECRET not in environ
    assert TOKEN in real
    assert umask == [True]


def test_blank_host_variable_means_the_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PLANALIGN_API_HOST", "  ")

    assert studio._resolve_bind_host(None) == "127.0.0.1"


_SPAWNERS = {"run", "Popen", "check_output", "check_call", "call"}
_PACKAGES = (
    "planalign_cli",
    "planalign_orchestrator",
    "planalign_core",
    "planalign_api",
)


def _spawns_without_env(path: Path) -> list[str]:
    return [
        f"{path}:{node.lineno}"
        for node in ast.walk(ast.parse(path.read_text()))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in _SPAWNERS
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "subprocess"
        and not any(
            keyword.arg == "env"
            and ast.unparse(keyword.value) not in {"os.environ", "None"}
            for keyword in node.keywords
        )
    ]


def test_every_subprocess_call_names_its_environment() -> None:
    """A call without ``env=`` inherits the API credentials; pass a scrubbed one.

    This catches the usual slip only. It does not see ``asyncio`` subprocesses,
    ``os.system`` or ``from subprocess import run`` (none is used today), or
    an unscrubbed copy such as ``dict(os.environ)``, which the API process
    needs for itself.
    """
    root = Path(__file__).parents[2]
    missing = [
        hit
        for package in _PACKAGES
        for path in sorted((root / package).rglob("*.py"))
        for hit in _spawns_without_env(path)
    ]
    assert missing == []


def test_dbt_profile_path_is_absolute_for_a_relative_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """dbt runs inside the project, so a relative path would point at dbt/dbt."""
    (tmp_path / "dbt").mkdir()
    (tmp_path / "dbt" / "profiles.yml").write_text("planalign: {}\n")
    monkeypatch.chdir(tmp_path)

    env = model_dependency_analyzer._dbt_compile_env(Path("dbt"))

    assert Path(env["DBT_PROFILES_DIR"]).is_absolute()
    assert Path(env["DBT_PROFILES_DIR"]) == (tmp_path / "dbt").resolve()
