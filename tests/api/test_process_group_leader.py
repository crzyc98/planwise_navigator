"""Stopping a job's process group around an exited or reaped leader (#1352)."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

import psutil
import pytest

from planalign_api.services import process_groups

pytestmark = [
    pytest.mark.fast,
    pytest.mark.skipif(os.name != "posix", reason="process groups are POSIX-only"),
]

REAL_KILLPG = os.killpg


def _start(code: str) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-c", code],
        stdout=subprocess.PIPE,
        text=True,
        **process_groups.new_session_kwargs(),
    )


def _leader_with_child(child_pid_file: Path, *, leader_exits: bool) -> str:
    """A leader whose child ignores SIGTERM; the leader exits on SIGTERM or now.

    The child writes its own pid only after it ignores SIGTERM, so a test that
    waits for the pid file knows the child will survive SIGTERM.
    """
    child = (
        "import signal, time; from pathlib import Path; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        f"Path({str(child_pid_file)!r}).write_text(str(__import__('os').getpid())); "
        "time.sleep(120)"
    )
    tail = "" if leader_exits else "time.sleep(120)"
    return (
        "import subprocess, sys, time; "
        f"subprocess.Popen([sys.executable, '-c', {child!r}]); {tail}"
    )


def _record_signals(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    sent: list[int] = []

    def recording(pgid: int, sig: int) -> None:
        if sig != 0:
            sent.append(sig)
        REAL_KILLPG(pgid, sig)

    monkeypatch.setattr(process_groups.os, "killpg", recording)
    return sent


def _wait_until(condition: Callable[[], bool], timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "condition never became true"
        time.sleep(0.02)


def _gone(pid: int) -> bool:
    try:
        return psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True


def _child_pid(path: Path) -> int:
    _wait_until(lambda: path.exists() and path.read_text() != "")
    return int(path.read_text())


def _cleanup(process: subprocess.Popen[Any], *pids: int) -> None:
    for pid in pids:
        if not _gone(pid):
            os.kill(pid, signal.SIGKILL)
    if process.returncode is None:
        process.kill()
        process.wait()


def test_a_reaped_leader_with_an_empty_group_gets_no_signal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    process = _start("pass")
    process.wait()
    sent = _record_signals(monkeypatch)

    process_groups.terminate_group(process, grace=0.1)

    assert sent == []


def test_an_exited_unreaped_leader_is_reaped_without_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """macOS answers EPERM to a signal for a group of only exited members."""
    process = _start("pass")
    _wait_until(lambda: _gone(process.pid))

    def darwin_killpg(pgid: int, sig: int) -> None:
        if sig != 0 and _gone(pgid):
            raise PermissionError
        REAL_KILLPG(pgid, sig)

    monkeypatch.setattr(process_groups.os, "killpg", darwin_killpg)

    process_groups.terminate_group(process, grace=0.3)

    assert process.returncode == 0


GRACE = 0.3


def test_a_child_that_outlives_its_leader_is_killed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid_file = tmp_path / "child.pid"
    process = _start(_leader_with_child(pid_file, leader_exits=False))
    child = _child_pid(pid_file)
    sent = _record_signals(monkeypatch)
    try:
        started = time.monotonic()
        process_groups.terminate_group(process, grace=GRACE)

        assert process.returncode is not None
        assert time.monotonic() - started >= GRACE
        assert sent[0] == signal.SIGTERM and signal.SIGKILL in sent
        _wait_until(lambda: _gone(child), timeout=5)
    finally:
        _cleanup(process, child)


def test_a_reaped_leaders_surviving_child_is_killed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid_file = tmp_path / "child.pid"
    process = _start(_leader_with_child(pid_file, leader_exits=True))
    child = _child_pid(pid_file)
    process.wait()
    sent = _record_signals(monkeypatch)
    try:
        started = time.monotonic()
        process_groups.terminate_group(process, grace=GRACE)

        assert time.monotonic() - started >= GRACE
        assert sent[0] == signal.SIGTERM and signal.SIGKILL in sent
        _wait_until(lambda: _gone(child), timeout=5)
    finally:
        _cleanup(process, child)


def test_waiting_stops_once_another_thread_reaps_the_leader() -> None:
    process = _start(
        "import signal, sys, time; "
        "signal.signal(signal.SIGTERM, lambda *_: (time.sleep(0.2), sys.exit(0))); "
        "print('ready', flush=True); time.sleep(120)"
    )
    try:
        assert process.stdout is not None and process.stdout.readline() == "ready\n"
        reaper = threading.Thread(target=process.wait)
        reaper.start()
        started = time.monotonic()

        process_groups.terminate_group(process, grace=10.0)

        assert time.monotonic() - started < 5.0
        reaper.join(timeout=5)
        assert process.returncode == 0
    finally:
        _cleanup(process)


def test_permission_error_while_waiting_means_poll_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alive = iter([True, True, True, False])
    monkeypatch.setattr(process_groups, "group_alive", lambda _pgid: next(alive))

    def denied(_pgid: int, _sig: int) -> None:
        raise PermissionError

    monkeypatch.setattr(process_groups.os, "killpg", denied)

    process_groups.wait_for_group_exit(12345, grace=0.0)
