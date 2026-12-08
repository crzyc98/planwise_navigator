"""Run fit/backtest jobs as cancellable CLI subprocesses (#588).

A backtest runs full orchestrator simulations in-process, so a thread cannot
be interrupted mid-run; a child process can. Each job therefore runs
``python -m planalign_cli.main fit|backtest …`` in its own process group, and
a daemon thread streams its stdout, turning ``PLANALIGN_FIT_PROGRESS|`` records
(contracts/progress-protocol.md) into job progress. The CLI stays the single
engine; Studio is just another caller of it.
"""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys
import threading
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

import psutil

from planalign_fit.pack import MANIFEST_FILENAME
from planalign_fit.progress import ENV_FLAG, parse_progress_line

from ...errors import sanitize_job_error
from ..client_paths import redact_server_paths
from ...models.param_fit import JobError, JobProgress, ParamFitJob
from ..child_env import build_child_env
from ..process_groups import (
    new_session_kwargs,
    stop_tree,
    terminate_group,
    wait_for_group_exit,
)
from ..simulation.run_slots import simulation_slot_sync
from .jobs import LOG_FILENAME, JobStore

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[3]
CANCEL_GRACE_SECONDS = 5.0
LOG_TAIL_LINES = 400
IS_POSIX = os.name == "posix"
# Short: orphan cleanup runs under the job store lock.
ORPHAN_GRACE_SECONDS = 1.0

# CLI exit codes (planalign_cli/commands/fit.py, backtest.py) -> job error.
_FIT_EXITS = {
    2: ("invalid_input", 422),
    3: ("invalid_history", 422),
    4: ("output_conflict", 409),
}
_BACKTEST_EXITS = {
    2: ("invalid_input", 422),
    3: ("invalid_history", 422),
    4: ("simulation_failure", 500),
}


@dataclass(frozen=True)
class JobPaths:
    history_files: Path
    base_config: Path
    seeds_dir: Path
    pack_dir: Path
    work_dir: Path


CommandFactory = Callable[[ParamFitJob, JobPaths], list[str]]


class ProcessRegistry:
    """Which jobs this API process owns, and the child process behind each."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._owned: set[str] = set()
        self._started: set[str] = set()
        self._processes: dict[str, subprocess.Popen[str]] = {}
        self._cancelled: set[str] = set()
        self._finalizing: set[str] = set()
        self._done: dict[str, threading.Event] = {}
        self._capped: set[str] = set()

    def claim(self, job_id: str) -> None:
        with self._lock:
            self._owned.add(job_id)
            self._done[job_id] = threading.Event()

    def try_claim(self, job_id: str, can_queue: Callable[[int], bool]) -> bool:
        """Claim ``job_id`` if ``can_queue`` permits another waiting job."""
        with self._lock:
            queued = len(self._owned - self._started - self._cancelled)
            if not can_queue(queued):
                return False
            self._owned.add(job_id)
            self._done[job_id] = threading.Event()
            return True

    def try_start_capped(self, job_id: str, limit: int) -> bool:
        """Claim ``job_id`` as running unless ``limit`` capped jobs still are.

        For jobs that never wait for a simulation slot: they start at once or
        are refused. A cancelled job counts until its process has stopped.
        """
        with self._lock:
            if len(self._capped) >= limit:
                return False
            self._owned.add(job_id)
            self._started.add(job_id)
            self._capped.add(job_id)
            self._done[job_id] = threading.Event()
            return True

    def begin(self, job_id: str) -> bool:
        """Mark the job running once it holds a slot; False if cancelled first."""
        with self._lock:
            if job_id in self._cancelled:
                return False
            self._started.add(job_id)
            return True

    def owns(self, job_id: str) -> bool:
        with self._lock:
            return job_id in self._owned

    def owned(self) -> set[str]:
        with self._lock:
            return set(self._owned)

    def attach(self, job_id: str, process: subprocess.Popen[str]) -> None:
        with self._lock:
            self._processes[job_id] = process
        if self.was_cancelled(job_id):
            _terminate(process)

    def was_cancelled(self, job_id: str) -> bool:
        with self._lock:
            return job_id in self._cancelled

    def begin_finalize(self, job_id: str) -> bool:
        """Commit to an outcome; True if the job was cancelled first.

        After this, a cancel request can no longer change the outcome, so a
        job never reports "cancelled" to one caller and finishes anyway.
        """
        with self._lock:
            self._finalizing.add(job_id)
            return job_id in self._cancelled

    def cancel(self, job_id: str) -> Optional[threading.Event]:
        """Request cancellation; returns an event set once the job has ended."""
        with self._lock:
            if job_id not in self._owned:
                return None
            if job_id in self._finalizing:
                return self._done.get(job_id)  # too late: report the real outcome
            self._cancelled.add(job_id)
            process = self._processes.get(job_id)
            done = self._done.get(job_id)
        if process is not None:
            _terminate(process)
        return done

    def release(self, job_id: str) -> None:
        with self._lock:
            self._owned.discard(job_id)
            self._started.discard(job_id)
            self._processes.pop(job_id, None)
            self._cancelled.discard(job_id)
            self._finalizing.discard(job_id)
            self._capped.discard(job_id)
            done = self._done.pop(job_id, None)
        if done is not None:
            done.set()


default_registry = ProcessRegistry()


def build_cli_command(job: ParamFitJob, paths: JobPaths) -> list[str]:
    """The ``planalign fit|backtest`` invocation for one job."""
    base = [sys.executable, "-m", "planalign_cli.main", job.mode]
    common = [str(paths.history_files), *_common_args(job, paths)]
    if job.mode == "fit":
        return [*base, *common]
    request = job.request
    thresholds = request.thresholds
    return [
        *base,
        *common,
        "--holdout",
        str(request.holdout_years),
        "--seed-list",
        ",".join(str(seed) for seed in request.seeds),
        "--workdir",
        str(paths.work_dir),
        *_threshold_args("headcount", thresholds.headcount),
        *_threshold_args("compensation", thresholds.compensation),
        *_threshold_args("flows", thresholds.flows),
        *_threshold_args("plan", thresholds.plan),
    ]


def _common_args(job: ParamFitJob, paths: JobPaths) -> list[str]:
    """Inputs, output, and fit knobs shared by ``fit`` and ``backtest``."""
    options = job.request.fit_options
    return [
        "--config",
        str(paths.base_config),
        "--seeds-dir",
        str(paths.seeds_dir),
        "--output",
        str(paths.pack_dir),
        "--credibility-k",
        repr(options.credibility_k),
        "--min-exposure",
        repr(options.min_exposure),
        "--level-coverage-threshold",
        repr(options.level_coverage_threshold),
        "--separation-exposure-gate",
        repr(options.separation_exposure_gate),
        # One token, so a note is never read as an option.
        f"--notes={job.request.notes}",
    ]


def _threshold_args(family: str, pair) -> list[str]:
    return [f"--threshold-{family}", f"{pair.warn!r},{pair.fail!r}"]


JOB_ENV_MARKER = "PLANALIGN_PARAM_FIT_JOB"


def build_env(work_dir: Path, job_id: str) -> dict[str, str]:
    env = build_child_env()
    env.pop("PLANALIGN_STRUCTURED_TELEMETRY", None)
    # The backtest invokes dbt; find it beside this interpreter even when the
    # API was started without an activated virtualenv.
    interpreter_bin = str(Path(sys.executable).parent)
    env["PATH"] = os.pathsep.join(filter(None, [interpreter_bin, env.get("PATH")]))
    env.update(
        {
            ENV_FLAG: "1",
            "PYTHONPATH": str(PROJECT_ROOT),
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUNBUFFERED": "1",
            # Anything that falls back to get_database_path() lands in the
            # job's scratch, never the shared dev database.
            "DATABASE_PATH": str(work_dir / "guard.duckdb"),
            "PLANALIGN_ENTRY_POINT": "studio_param_fit",
            # Lets a restarted API recognise exactly this job's process.
            JOB_ENV_MARKER: job_id,
            "TERM": "dumb",
            "NO_COLOR": "1",
            # Wide enough that Rich never wraps a one-line error message.
            "COLUMNS": "4000",
        }
    )
    return env


class JobRunner:
    """Launch one job's subprocess on a worker thread and record its outcome."""

    def __init__(
        self,
        store: JobStore,
        registry: ProcessRegistry,
        command_factory: CommandFactory = build_cli_command,
        on_finished: Optional[Callable[[str], None]] = None,
    ):
        self.store = store
        self.registry = registry
        self.command_factory = command_factory
        self.on_finished = on_finished

    def start(self, job: ParamFitJob, paths: JobPaths) -> None:
        """Run ``job`` on a worker thread; the caller has already claimed it."""
        threading.Thread(
            target=self._run,
            args=(job, paths),
            name=f"param-fit-{job.job_id}",
            daemon=True,
        ).start()

    def _run(self, job: ParamFitJob, paths: JobPaths) -> None:
        tail: deque[str] = deque(maxlen=LOG_TAIL_LINES)
        failure: dict[str, object] = {}
        return_code: Optional[int] = None
        try:
            return_code = self._run_in_slot(job, paths, tail, failure)
            # Before the terminal status, so a finished job always has its log.
            self._write_log(job, tail)
            self._finalize(job, paths, return_code, tail, failure)
        except Exception:  # noqa: BLE001 -- surfaced on the job record
            message = sanitize_job_error(
                logger, job.job_id, event="Parameter fit job failed"
            )
            self._write_log_quietly(job, tail)
            self._fail(job, JobError(kind="unexpected", message=message, status=500))
        finally:
            self.store.clear_process(job.workspace_id, job.job_id)
            self.registry.release(job.job_id)
            if self.on_finished is not None:
                self.on_finished(job.workspace_id)

    def _run_in_slot(
        self,
        job: ParamFitJob,
        paths: JobPaths,
        tail: deque[str],
        failure: dict[str, object],
    ) -> Optional[int]:
        if self.registry.was_cancelled(job.job_id):
            return None
        if job.mode != "backtest":
            # A fit runs no simulation, so it never waits for a slot.
            return self._execute(job, paths, tail, failure)
        with simulation_slot_sync(
            is_cancelled=lambda: self.registry.was_cancelled(job.job_id)
        ) as has_slot:
            if not has_slot or not self.registry.begin(job.job_id):
                return None
            return self._execute(job, paths, tail, failure)

    def _execute(
        self,
        job: ParamFitJob,
        paths: JobPaths,
        tail: deque[str],
        failure: dict[str, object],
    ) -> int:
        paths.work_dir.mkdir(parents=True, exist_ok=True)
        self.store.update(job.workspace_id, job.job_id, _mark_running)
        process = subprocess.Popen(
            self.command_factory(job, paths),
            cwd=str(PROJECT_ROOT),
            env=build_env(paths.work_dir, job.job_id),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            **new_session_kwargs(),
        )
        self.registry.attach(job.job_id, process)
        self.store.record_process(job.workspace_id, job.job_id, process.pid)
        assert process.stdout is not None  # PIPE was requested above
        for line in process.stdout:
            record = parse_progress_line(line)
            if record is None:
                if line.strip():
                    tail.append(line.rstrip())
                continue
            self._apply_record(job, record, failure)
        code = process.wait()
        # Descendants can outlive the CLI; _finalize deletes the work dir.
        wait_for_group_exit(process.pid, CANCEL_GRACE_SECONDS)
        return code

    def _apply_record(
        self, job: ParamFitJob, record: dict, failure: dict[str, object]
    ) -> None:
        event = record.get("event")
        if event == "simulation_failed":
            failure.update(record)
            return
        progress = _progress_from(record)
        if progress is None:
            return

        def _set(target: ParamFitJob) -> None:
            target.progress = progress

        self.store.update(job.workspace_id, job.job_id, _set)

    def _finalize(
        self,
        job: ParamFitJob,
        paths: JobPaths,
        return_code: Optional[int],
        tail: deque[str],
        failure: dict[str, object],
    ) -> None:
        if self.registry.begin_finalize(job.job_id):
            self.store.remove_artifacts(job.workspace_id, job.job_id)
            self._set_terminal(job, "cancelled")
            return
        has_pack = (paths.pack_dir / MANIFEST_FILENAME).is_file()
        if return_code == 0 and has_pack:
            self.store.remove_work(job.workspace_id, job.job_id)
            self._set_terminal(job, "completed")
            return
        self.store.remove_artifacts(job.workspace_id, job.job_id)
        self._fail(job, _classify_failure(job, return_code, tail, failure, paths))

    def _set_terminal(self, job: ParamFitJob, status: str) -> None:
        def _mark(target: ParamFitJob) -> None:
            target.status = status  # type: ignore[assignment]
            target.completed_at = datetime.now(timezone.utc)

        self.store.update(job.workspace_id, job.job_id, _mark)

    def _fail(self, job: ParamFitJob, error: JobError) -> None:
        def _mark(target: ParamFitJob) -> None:
            target.status = "failed"
            target.error = error
            target.completed_at = datetime.now(timezone.utc)

        self.store.update(job.workspace_id, job.job_id, _mark)

    def _write_log_quietly(self, job: ParamFitJob, tail: deque[str]) -> None:
        """Write the log on the failure path, where it must not stop the job failing."""
        try:
            self._write_log(job, tail)
        except OSError:
            logger.exception("Could not write the log for job %s", job.job_id)

    def _write_log(self, job: ParamFitJob, tail: deque[str]) -> None:
        directory = self.store.checked_job_dir(job.workspace_id, job.job_id)
        if directory is not None and directory.is_dir():
            (directory / LOG_FILENAME).write_text("\n".join(tail) + "\n", "utf-8")


def _mark_running(job: ParamFitJob) -> None:
    job.status = "running"
    job.started_at = datetime.now(timezone.utc)
    job.progress = JobProgress(stage="loading_history", updated_at=_now())


def _progress_from(record: dict) -> Optional[JobProgress]:
    event = record.get("event")
    if event == "stage":
        stage = record.get("stage")
        if stage in ("loading_history", "fitting", "scoring", "writing_pack"):
            return JobProgress(stage=stage, updated_at=_now())
        return None
    if event in ("seed_started", "seed_completed"):
        return JobProgress(
            stage="simulating",
            seed=_as_int(record.get("seed")),
            index=_as_int(record.get("index")),
            total=_as_int(record.get("total")),
            updated_at=_now(),
        )
    return None


def _classify_failure(
    job: ParamFitJob,
    return_code: Optional[int],
    tail: deque[str],
    failure: dict[str, object],
    paths: JobPaths,
) -> JobError:
    exits = _FIT_EXITS if job.mode == "fit" else _BACKTEST_EXITS
    known = exits.get(return_code) if return_code is not None else None
    if known is None:
        logger.warning(
            "Parameter fit job %s exited with %s; last output: %s",
            job.job_id,
            return_code,
            " | ".join(list(tail)[-5:]),
        )
        return JobError(
            kind="unexpected",
            message=(
                f"The {job.mode} job stopped unexpectedly (exit code {return_code}). "
                "See the server log for details."
            ),
            status=500,
        )
    kind, status = known
    raw = str(failure.get("message") or _last_message(tail))
    return JobError(
        kind=kind,  # type: ignore[arg-type]
        message=_redact(raw, paths),
        status=status,
        failed_seed=_as_int(failure.get("seed")),
        failed_year=_as_int(failure.get("year")),
    )


def _last_message(tail: deque[str]) -> str:
    for line in reversed(tail):
        if line.strip():
            return line.strip()
    return "The job failed without an error message."


def _redact(message: str, paths: JobPaths) -> str:
    """Replace server paths with neutral labels before they reach a client."""
    replacements = (
        (paths.history_files, "history"),
        (paths.pack_dir, "pack"),
        (paths.work_dir, "work"),
        (paths.base_config, "base_config.yaml"),
        (paths.seeds_dir, "seeds"),
    )
    return redact_server_paths(message, replacements)


def _terminate(process: subprocess.Popen[str]) -> None:
    """Stop the job's process group in the background.

    SIGTERM first; anything in the group still alive after the grace period is
    sent SIGKILL. The worker thread's own wait for the group keeps
    ``_finalize`` from removing the work dir until every member has exited.
    """
    if process.poll() is not None:
        return
    threading.Thread(
        target=terminate_group,
        args=(process, CANCEL_GRACE_SECONDS),
        name=f"param-fit-stop-{process.pid}",
        daemon=True,
    ).start()


def terminate_orphan(pid: int, job_id: str, job_dir: Path) -> None:
    """Stop a job's child left running by a dead API process.

    Only this job's child is touched, so a recycled PID can never take an
    unrelated process down: its environment marker must equal ``job_id``.
    A child started before the marker existed (no marker at all) must be
    this app's ``fit``/``backtest`` command naming a path inside ``job_dir``.
    """
    if pid <= 0:
        return
    try:
        process = psutil.Process(pid)
        if not _is_job_child(process, job_id, job_dir):
            return
        if IS_POSIX:
            os.killpg(pid, signal.SIGKILL)
        elif not stop_tree(pid, ORPHAN_GRACE_SECONDS):
            logger.warning("Orphaned job %s (pid %s) did not exit", job_id, pid)
    except (psutil.Error, ProcessLookupError, PermissionError) as exc:
        logger.debug("Orphaned job %s (pid %s) not stopped: %s", job_id, pid, exc)


def _is_job_child(process: psutil.Process, job_id: str, job_dir: Path) -> bool:
    marker = process.environ().get(JOB_ENV_MARKER)
    if marker is not None:
        return marker == job_id
    return _is_legacy_fit_command(process.cmdline(), job_dir)


def _is_legacy_fit_command(argv: list[str], job_dir: Path) -> bool:
    """``<python> -m planalign_cli.main fit|backtest`` naming ``job_dir``.

    The exact shape ``build_cli_command`` produced before the marker existed.
    A ``job_dir`` that is a link is never followed, so it never matches.
    """
    if argv[1:3] != ["-m", "planalign_cli.main"] or argv[3:4] not in (
        ["fit"],
        ["backtest"],
    ):
        return False
    if job_dir.is_symlink():
        return False
    roots = {str(job_dir), str(job_dir.resolve())}
    return any(
        part == root or part.startswith(root + os.sep)
        for part in argv[4:]
        for root in roots
    )


def _as_int(value: object) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _now() -> datetime:
    return datetime.now(timezone.utc)
