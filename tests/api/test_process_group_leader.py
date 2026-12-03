"""Job process groups are signalled only while the leader is unreaped (#1352)."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
from typing import Any

import pytest

from planalign_api.services import process_groups

pytestmark = [
    pytest.mark.fast,
    pytest.mark.skipif(os.name != "posix", reason="process groups are POSIX-only"),
]

IGNORES_SIGTERM = (
    "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
    "print('ready', flush=True); time.sleep(120)"
)


def _record_killpg(
    monkeypatch: pytest.MonkeyPatch, process: subprocess.Popen[Any]
) -> list[tuple[int, Any]]:
    """Record each signal with the leader's returncode at the time it was sent."""
    calls: list[tuple[int, Any]] = []
    real = os.killpg

    def recording(pgid: int, sig: int) -> None:
        if sig != 0:
            calls.append((sig, process.returncode))
        real(pgid, sig)

    monkeypatch.setattr(process_groups.os, "killpg", recording)
    return calls


def test_a_reaped_leader_is_not_signalled(monkeypatch: pytest.MonkeyPatch) -> None:
    process = subprocess.Popen(
        [sys.executable, "-c", "pass"], **process_groups.new_session_kwargs()
    )
    process.wait()
    calls = _record_killpg(monkeypatch, process)

    process_groups.terminate_group(process, grace=0.1)

    assert calls == []


def test_the_group_is_killed_before_the_leader_is_reaped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    process = subprocess.Popen(
        [sys.executable, "-c", IGNORES_SIGTERM],
        stdout=subprocess.PIPE,
        text=True,
        **process_groups.new_session_kwargs(),
    )
    try:
        assert process.stdout is not None and process.stdout.readline() == "ready\n"
        calls = _record_killpg(monkeypatch, process)

        process_groups.terminate_group(process, grace=0.3)

        assert [sig for sig, _ in calls] == [signal.SIGTERM, signal.SIGKILL]
        assert all(returncode is None for _, returncode in calls)
        assert process.returncode == -signal.SIGKILL
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()


def test_permission_error_while_waiting_means_poll_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alive = iter([True, True, True, False])
    monkeypatch.setattr(process_groups, "group_alive", lambda _pgid: next(alive))

    def denied(_pgid: int, _sig: int) -> None:
        raise PermissionError

    monkeypatch.setattr(process_groups.os, "killpg", denied)

    process_groups.wait_for_group_exit(12345, grace=0.0)
