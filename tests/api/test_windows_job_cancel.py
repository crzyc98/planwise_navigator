"""Cancelling a job on Windows stops its child processes too (#1311).

Windows has no process groups, so the cancel paths walk the leader's
descendants with :func:`process_groups.stop_tree`. These tests run on any
platform: ``stop_tree`` itself is exercised on real processes, and the
Windows branches of each cancel path are reached by patching the platform
check.
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

import psutil
import pytest

from planalign_api.services import calibration_process, process_groups
from planalign_api.services.param_fit import runner as fit_runner
from planalign_api.services.simulation import run_execution

pytestmark = [pytest.mark.fast]


def _parent_script(child_pid_file: Path) -> str:
    """A parent that starts a sleeper ignoring SIGTERM and records its PID.

    The PID is written to a temporary name and renamed, so a reader never
    sees a half-written file.
    """
    child = (
        "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "time.sleep(120)"
    )
    return (
        "import subprocess, sys, time; from pathlib import Path; "
        f"c = subprocess.Popen([sys.executable, '-c', {child!r}]); "
        f"t = Path({str(child_pid_file)!r} + '.tmp'); t.write_text(str(c.pid)); "
        f"t.replace({str(child_pid_file)!r}); "
        "time.sleep(120)"
    )


def _wait_until(condition: Callable[[], bool], timeout: float = 60.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "condition never became true"
        time.sleep(0.05)


def _gone(pid: int) -> bool:
    try:
        return psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True


def test_stop_tree_stops_leader_and_grandchild(tmp_path: Path) -> None:
    child_pid_file = tmp_path / "child.pid"
    leader = subprocess.Popen([sys.executable, "-c", _parent_script(child_pid_file)])
    try:
        _wait_until(lambda: child_pid_file.exists() and child_pid_file.read_text())
        child = int(child_pid_file.read_text())

        assert process_groups.stop_tree(leader.pid, grace=0.5)

        leader.wait(timeout=10)
        _wait_until(lambda: _gone(child))
    finally:
        if leader.poll() is None:
            leader.kill()
            leader.wait()


def test_stop_tree_of_a_finished_process_is_done() -> None:
    finished = subprocess.Popen([sys.executable, "-c", "pass"])
    finished.wait()

    assert process_groups.stop_tree(finished.pid, grace=0.1)


class _Stopped:
    """Records the pids :func:`stop_tree` is asked to stop."""

    def __init__(self, result: bool = True) -> None:
        self.pids: list[int] = []
        self.result = result

    def __call__(self, pid: int, grace: float = 0.0) -> bool:
        self.pids.append(pid)
        return self.result


class _Leader:
    """A stand-in ``Popen`` that must not be signalled directly."""

    pid = 4321
    returncode: int | None = None

    def __init__(self) -> None:
        self.waited = False

    def wait(self, timeout: float | None = None) -> int:
        self.waited = True
        self.returncode = 1
        return 1

    def terminate(self) -> None:
        raise AssertionError("Windows cancel must stop the tree, not the leader")

    kill = terminate


def _windows(monkeypatch: pytest.MonkeyPatch, *modules: Any) -> _Stopped:
    stopped = _Stopped()
    for module in modules:
        monkeypatch.setattr(module, "IS_POSIX", False)
        monkeypatch.setattr(module, "stop_tree", stopped)
    return stopped


def test_terminate_group_on_windows_stops_the_tree(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stopped = _windows(monkeypatch, process_groups)
    leader = _Leader()

    process_groups.terminate_group(leader, grace=0.1)  # type: ignore[arg-type]

    assert stopped.pids == [leader.pid]
    assert leader.waited


def test_simulation_cancel_on_windows_stops_the_tree(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stopped = _windows(monkeypatch, run_execution)

    async def reaped(process: _Leader) -> int:
        return process.wait()

    monkeypatch.setattr(run_execution, "wait_subprocess", reaped)
    leader = _Leader()

    assert asyncio.run(run_execution.stop_process_tree(leader, "run-1"))
    assert stopped.pids == [leader.pid]
    assert leader.waited


def test_simulation_cancel_on_windows_reports_survivors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _windows(monkeypatch, run_execution).result = False

    assert not asyncio.run(run_execution.stop_process_tree(_Leader(), "run-1"))


def _orphan(command: list[str], env: dict[str, str] | None = None) -> Any:
    class Orphan:
        def cmdline(self) -> list[str]:
            return command

        def environ(self) -> dict[str, str]:
            return env or {}

        def wait(self, timeout: float) -> None:
            raise AssertionError("stop_tree already waited")

    return Orphan()


def test_calibration_orphan_on_windows_stops_the_tree(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    stopped = _windows(monkeypatch, calibration_process)
    command = [sys.executable, "-m", calibration_process.WORKER_MODULE, str(tmp_path)]
    monkeypatch.setattr(
        calibration_process.psutil, "Process", lambda pid: _orphan(command)
    )

    calibration_process.terminate_orphan(77, tmp_path)

    assert stopped.pids == [77]


def test_param_fit_orphan_on_windows_stops_the_tree(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stopped = _windows(monkeypatch, fit_runner)
    command = ["planalign", "fit"]
    env = {fit_runner.JOB_ENV_MARKER: "job-9"}
    monkeypatch.setattr(fit_runner.psutil, "Process", lambda pid: _orphan(command, env))

    fit_runner.terminate_orphan(88, "job-9", Path("/w/job-9"))

    assert stopped.pids == [88]


def test_orphans_left_running_on_windows_are_reported(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    graces: list[float] = []

    def survivors(pid: int, grace: float = 0.0) -> bool:
        graces.append(grace)
        return False

    for module in (calibration_process, fit_runner):
        monkeypatch.setattr(module, "IS_POSIX", False)
        monkeypatch.setattr(module, "stop_tree", survivors)
    worker = [sys.executable, "-m", calibration_process.WORKER_MODULE, str(tmp_path)]
    monkeypatch.setattr(
        calibration_process.psutil, "Process", lambda pid: _orphan(worker)
    )
    with pytest.raises(psutil.TimeoutExpired):
        calibration_process.terminate_orphan(77, tmp_path)

    fit_env = {fit_runner.JOB_ENV_MARKER: "job-9"}
    monkeypatch.setattr(
        fit_runner.psutil, "Process", lambda pid: _orphan(["planalign"], fit_env)
    )
    fit_runner.terminate_orphan(88, "job-9", Path("/w/job-9"))

    assert graces[1] == fit_runner.ORPHAN_GRACE_SECONDS
    assert "did not exit" in caplog.text


def test_new_session_kwargs_per_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(process_groups, "IS_POSIX", True)
    assert process_groups.new_session_kwargs() == {"start_new_session": True}
    monkeypatch.setattr(process_groups, "IS_POSIX", False)
    monkeypatch.setattr(
        process_groups.subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200, raising=False
    )

    assert process_groups.new_session_kwargs() == {"creationflags": 0x200}
