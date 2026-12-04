"""Start job processes in their own process group and stop the whole group.

A job's leader (the ``planalign`` CLI) can exit, or be stopped, while a
descendant such as a dbt subprocess keeps running and holding the database.
Jobs therefore start in a new session on POSIX, and stopping one signals the
entire group and waits until no member is left. Windows has no process groups
to signal, so stopping a job there walks the leader's descendants instead
(:func:`stop_tree`). ``CREATE_NEW_PROCESS_GROUP`` keeps console signals away
from the API.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import subprocess
import time
from typing import Any

import psutil

logger = logging.getLogger(__name__)
CANCEL_GRACE_SECONDS = 5.0
IS_POSIX = os.name == "posix"
_POLL_SECONDS = 0.05


def new_session_kwargs() -> dict[str, Any]:
    """``Popen``/``create_subprocess_exec`` keywords for a separate process group."""
    if IS_POSIX:
        return {"start_new_session": True}
    return {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}


def group_alive(pgid: int) -> bool:
    """Whether any process is left in the group.

    macOS answers EPERM rather than ESRCH while a member is still exiting if
    another process is reading the process table at that moment, so EPERM
    means "not gone yet": poll again.
    """
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def signal_group(pgid: int, sig: int) -> None:
    """Send ``sig`` to the group; a group that is already gone is fine."""
    try:
        os.killpg(pgid, sig)
    except ProcessLookupError:
        logger.debug("Process group %s already exited", pgid)


def wait_for_group_exit(pgid: int, grace: float = CANCEL_GRACE_SECONDS) -> None:
    """Block until every process in the group is gone (POSIX; no-op elsewhere).

    Members still running after ``grace`` seconds are sent SIGKILL, each time
    right after the group was seen alive: a group id is not given to another
    process while members remain, so only a group that empties in the moment
    between that check and the signal leaves a window. A group that still has
    members a further ``grace`` seconds later (an exited process nobody has
    reaped, which SIGKILL cannot remove) is logged and left, so a caller is
    never blocked forever.
    """
    if not IS_POSIX:
        return
    kill_at = time.monotonic() + grace
    give_up_at = kill_at + max(grace, 1.0)
    while group_alive(pgid):
        now = time.monotonic()
        if now >= give_up_at:
            logger.warning("Process group %s did not exit after SIGKILL", pgid)
            return
        if now >= kill_at:
            _signal_exiting_group(pgid, signal.SIGKILL)
        time.sleep(_POLL_SECONDS)


def _signal_exiting_group(pgid: int, sig: int) -> None:
    """Signal the group; ESRCH (gone) and EPERM (members exiting) are expected.

    macOS answers EPERM when the only members left have exited but are not
    yet reaped, so EPERM means "poll again", as in :func:`group_alive`.
    """
    try:
        os.killpg(pgid, sig)
    except ProcessLookupError:
        logger.debug("Process group %s already exited", pgid)
    except PermissionError:
        logger.debug("Process group %s is still exiting", pgid)


def terminate_group(
    process: subprocess.Popen[Any], grace: float = CANCEL_GRACE_SECONDS
) -> None:
    """SIGTERM the process's group, SIGKILL it after ``grace``, and reap it.

    The group is signalled only while its id still belongs to this job: while
    the leader is unreaped (its pid is held), or while the group is seen alive
    (a group id is not reused while members remain). A leader that is already
    reaped and whose group is empty gets nothing. Members that outlive the
    leader get ``grace`` more seconds, then SIGKILL (see
    :func:`wait_for_group_exit`). Always returns with the leader reaped.
    """
    if not IS_POSIX:
        _terminate_leader(process, grace)
        return
    _signal_job_group(process, signal.SIGTERM)
    if not _wait_for_leader(process, grace):
        _signal_job_group(process, signal.SIGKILL)
    process.wait()
    wait_for_group_exit(process.pid, grace)


def _signal_job_group(process: subprocess.Popen[Any], sig: int) -> None:
    if process.returncode is None or group_alive(process.pid):
        _signal_exiting_group(process.pid, sig)


def _wait_for_leader(process: subprocess.Popen[Any], grace: float) -> bool:
    """Reap the leader if it exits within ``grace`` seconds; True if it did."""
    deadline = time.monotonic() + grace
    while process.poll() is None:
        if time.monotonic() >= deadline:
            return False
        time.sleep(_POLL_SECONDS)
    return True


def _terminate_leader(process: subprocess.Popen[Any], grace: float) -> None:
    """Stop the leader and its descendants, then reap the leader (Windows)."""
    if not stop_tree(process.pid, grace):
        logger.warning("Job process %s left processes running", process.pid)
    process.wait()


def stop_tree(pid: int, grace: float = CANCEL_GRACE_SECONDS) -> bool:
    """Stop ``pid`` and every process below it; True once none are left.

    For Windows, where there is no process group to signal: the descendants
    are listed before anything is stopped, so a child is still found after its
    parent has gone. Each is asked to terminate, and survivors are killed after
    ``grace`` seconds.
    """
    try:
        leader = psutil.Process(pid)
        members = [leader, *leader.children(recursive=True)]
    except psutil.NoSuchProcess:
        return True
    _, alive = psutil.wait_procs(_send(members, "terminate"), timeout=grace)
    _, alive = psutil.wait_procs(_send(alive, "kill"), timeout=grace)
    return not alive


def _send(processes: list[psutil.Process], action: str) -> list[psutil.Process]:
    """Call ``terminate`` or ``kill`` on each process; return the ones reached."""
    reached: list[psutil.Process] = []
    for process in processes:
        try:
            getattr(process, action)()
        except psutil.NoSuchProcess:
            continue
        except psutil.AccessDenied:
            logger.warning("Could not %s process %s", action, process.pid)
        reached.append(process)
    return reached


async def stop_group_async(pgid: int, grace: float = CANCEL_GRACE_SECONDS) -> bool:
    """SIGTERM a POSIX group, SIGKILL it after ``grace``; True once it is gone."""
    signal_group(pgid, signal.SIGTERM)
    if await wait_group_async(pgid, grace):
        return True
    signal_group(pgid, signal.SIGKILL)
    return await wait_group_async(pgid, grace)


async def wait_group_async(pgid: int, timeout: float) -> bool:
    """Wait up to ``timeout`` seconds for the group to empty; True if it did."""
    deadline = time.monotonic() + timeout
    while group_alive(pgid):
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(_POLL_SECONDS)
    return True
