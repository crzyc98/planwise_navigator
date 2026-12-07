"""Durable calibration jobs and child-process supervision."""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Literal
from uuid import uuid4

from planalign_orchestrator.calibration_worker import WorkerRequest, atomic_write_json

from ..config import get_settings
from ..errors import sanitize_job_error
from ..models.calibration import CalibrationJob
from .calibration_temp import remove_calibration_scratch
from .path_guard import ProtectedPathError, require_unlinked_folder
from .child_env import build_child_env
from .process_groups import new_session_kwargs
from .calibration_process import (
    ProcessRegistry,
    _terminate,
    terminate_orphan,
    terminate_orphans_by_command,
    wait_for_group_exit,
)
from .simulation.run_slots import queue_capacity_exceeded, simulation_slot_sync

logger = logging.getLogger(__name__)
PROJECT_ROOT = Path(__file__).resolve().parents[2]
_MAX_FINISHED_JOBS = 20
TERMINAL = {"completed", "failed", "cancelled"}
CommandFactory = Callable[[Path], list[str]]
_store_lock = threading.RLock()
registry = ProcessRegistry()


@dataclass
class _DatabaseLock:
    """One database's lock and how many jobs hold or wait for it."""

    lock: threading.Lock = field(default_factory=threading.Lock)
    users: int = 0


_db_locks: dict[str, _DatabaseLock] = {}


class CalibrationQueueFullError(Exception):
    """Raised when the calibration queue is already at capacity."""


class JobStore:
    """Records under an injectable workspace root; no in-memory result cache."""

    def __init__(self, workspaces_root: Path) -> None:
        self._base = Path(workspaces_root).resolve()
        self.root = self._base / "calibration_jobs"

    def job_dir(self, run_id: str) -> Path:
        """Raises ProtectedPathError when the job or jobs folder is a symlink."""
        if not run_id or not run_id.replace("_", "").isalnum():
            raise ValueError("Invalid calibration job id")
        return require_unlinked_folder(self._base, self.root / run_id)

    def save(self, job: CalibrationJob) -> None:
        with _store_lock:
            directory = self.job_dir(job.run_id)
            directory.mkdir(parents=True, exist_ok=True)
            atomic_write_json(directory / "job.json", job.model_dump(mode="json"))

    def load(self, run_id: str) -> CalibrationJob | None:
        try:
            path = self.job_dir(run_id) / "job.json"
            job = CalibrationJob.model_validate_json(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except ProtectedPathError:
            logger.warning("Skipped linked calibration job folder %s", run_id)
            return None
        except (OSError, ValueError):
            logger.warning("Unreadable calibration record %s", run_id, exc_info=True)
            return None
        if job.run_id != run_id:
            logger.warning("Ignoring calibration record for another job: %s", run_id)
            return None
        return job

    def list_jobs(self) -> list[CalibrationJob]:
        if self.root.is_symlink():
            logger.warning("Skipped linked calibration jobs folder")
            return []
        return [
            job
            for path in self.root.glob("*/job.json")
            if (job := self.load(path.parent.name)) is not None
        ]

    def create(self, kind: Literal["run", "optimize"]) -> CalibrationJob:
        prefix = "cal" if kind == "run" else "autocal"
        job = CalibrationJob(
            run_id=f"{prefix}_{uuid4().hex[:12]}",
            kind=kind,
            status="queued",
            created_at=datetime.now(),
        )
        self.save(job)
        return job

    def update(self, run_id: str, **updates: object) -> CalibrationJob:
        with _store_lock:
            job = self.load(run_id)
            if job is None:
                raise LookupError(run_id)
            payload = job.model_dump()
            payload.update(updates)
            updated = CalibrationJob.model_validate(payload)
            self.save(updated)
            return updated

    def record_process(self, run_id: str, pid: int) -> None:
        atomic_write_json(self.job_dir(run_id) / "process.json", {"pid": pid})

    def recorded_process(self, run_id: str) -> int | None:
        try:
            path = self.job_dir(run_id) / "process.json"
        except ProtectedPathError:
            logger.warning("Skipped linked calibration job folder %s", run_id)
            return None
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            logger.warning("Ignoring unreadable calibration process record %s", path)
            return None
        pid = record.get("pid") if isinstance(record, dict) else None
        return (
            pid
            if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0
            else None
        )

    def clear_process(self, run_id: str) -> None:
        try:
            (self.job_dir(run_id) / "process.json").unlink(missing_ok=True)
        except ProtectedPathError:
            logger.warning("Skipped linked calibration job folder %s", run_id)

    def prune_finished(self, protect: set[str]) -> None:
        with _store_lock:
            finished = sorted(
                (job for job in self.list_jobs() if job.status in TERMINAL),
                key=lambda job: job.created_at,
                reverse=True,
            )
            for job in finished[_MAX_FINISHED_JOBS:]:
                if job.run_id not in protect:
                    # list_jobs only returns jobs whose folders passed job_dir.
                    shutil.rmtree(self.job_dir(job.run_id))


def build_worker_command(directory: Path) -> list[str]:
    return [
        sys.executable,
        "-m",
        "planalign_orchestrator.calibration_worker",
        str(directory),
    ]


def get_job_store() -> JobStore:
    return JobStore(get_settings().workspaces_root)


def get_job_runner() -> JobRunner:
    return JobRunner(get_job_store(), registry, build_worker_command)


@contextmanager
def _database_lock(database_path: str | None) -> Iterator[threading.Lock | None]:
    """The lock shared by every job using one database, while this job needs it.

    The entry is dropped when its last user is done, so the registry holds
    only databases that a job is using or waiting for.
    """
    if database_path is None:
        yield None
        return
    key = str(Path(database_path).resolve())
    with _store_lock:
        entry = _db_locks.get(key)
        if entry is None:
            entry = _db_locks[key] = _DatabaseLock()
        entry.users += 1
    try:
        yield entry.lock
    finally:
        with _store_lock:
            entry.users -= 1
            if entry.users == 0 and _db_locks.get(key) is entry:
                del _db_locks[key]


def _cleanup(directory: Path) -> None:
    path = directory / "cleanup.json"
    try:
        metadata = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return
    except (OSError, ValueError):
        logger.warning("Ignoring unreadable calibration cleanup record: %s", path)
        return
    if not isinstance(metadata, dict):
        logger.warning("Ignoring malformed calibration cleanup record: %s", path)
        return
    # remove_calibration_scratch only removes this module's own temp scratch.
    _remove_temporary(metadata.get("config"), metadata.get("database"))


def _remove_temporary(config: object, database: object) -> None:
    for key, value in (("config", config), ("database", database)):
        if not isinstance(value, (str, Path)):
            continue
        try:
            remove_calibration_scratch(value)
        except OSError:
            logger.warning("Could not remove calibration %s", key, exc_info=True)


class JobRunner:
    def __init__(
        self,
        store: JobStore,
        processes: ProcessRegistry,
        command_factory: CommandFactory = build_worker_command,
    ) -> None:
        self.store = store
        self.registry = processes
        self.command_factory = command_factory

    def start(
        self,
        job: CalibrationJob,
        request: WorkerRequest,
        database_path: str | None,
        workspace_config: Path | None,
        calibration_database: Path | None = None,
    ) -> None:
        directory = self.store.job_dir(job.run_id)
        if not self.registry.try_claim(
            job.run_id, lambda queued: not queue_capacity_exceeded(queued)
        ):
            _remove_temporary(workspace_config, calibration_database)
            shutil.rmtree(directory, ignore_errors=True)
            raise CalibrationQueueFullError(
                "Too many calibration jobs are already queued. Wait for one "
                "to finish or cancel a queued job before starting another."
            )
        try:
            atomic_write_json(
                directory / "cleanup.json",
                {
                    "config": str(workspace_config) if workspace_config else None,
                    "database": (
                        str(calibration_database) if calibration_database else None
                    ),
                },
            )
            atomic_write_json(
                directory / "request.json", request.model_dump(mode="json")
            )
            threading.Thread(
                target=self._run,
                args=(job, database_path),
                name=f"calibration-{job.run_id}",
                daemon=True,
            ).start()
        except Exception:
            _remove_temporary(workspace_config, calibration_database)
            try:
                self._fail(job)
            finally:
                self._finish(job)

    def _run(self, job: CalibrationJob, database_path: str | None) -> None:
        with _database_lock(database_path) as lock:
            self._run_locked(job, lock)

    def _run_locked(self, job: CalibrationJob, lock: threading.Lock | None) -> None:
        acquired = False
        try:
            acquired = self._acquire(job.run_id, lock)
            code = self._run_in_slot(job)
            self._finalize(job, code)
        except Exception:
            self._fail(job)
        finally:
            try:
                self._finish(job)
            finally:
                if acquired and lock is not None:
                    lock.release()

    def _run_in_slot(self, job: CalibrationJob) -> int | None:
        if self.registry.was_cancelled(job.run_id):
            return None
        with simulation_slot_sync(
            is_cancelled=lambda: self.registry.was_cancelled(job.run_id)
        ) as has_slot:
            if not has_slot or not self.registry.begin(job.run_id):
                return None
            return self._execute(job)

    def _acquire(self, run_id: str, lock: threading.Lock | None) -> bool:
        if lock is None:
            return False
        while not self.registry.was_cancelled(run_id):
            if lock.acquire(timeout=0.05):
                return True
        return False

    def _execute(self, job: CalibrationJob) -> int:
        directory = self.store.job_dir(job.run_id)
        self.store.update(job.run_id, status="running")
        with (directory / "worker.log").open("w", encoding="utf-8") as log:
            process = subprocess.Popen(
                self.command_factory(directory),
                cwd=PROJECT_ROOT,
                env=build_child_env(),
                **new_session_kwargs(),
                stdout=log,
                stderr=subprocess.STDOUT,
                text=True,
            )
            self.registry.attach(job.run_id, process)
            try:
                self.store.record_process(job.run_id, process.pid)
            except Exception:
                _terminate(process)
                raise
            code = process.wait()
            wait_for_group_exit(process.pid)
            return code

    def _finalize(self, job: CalibrationJob, code: int | None) -> None:
        if self.registry.begin_finalize(job.run_id):
            self._terminal(job, status="cancelled")
            return
        directory = self.store.job_dir(job.run_id)
        if code == 0:
            result = json.loads((directory / "result.json").read_text(encoding="utf-8"))
            field = "results" if job.kind == "run" else "outcome"
            self._terminal(job, status="completed", **{field: result})
        else:
            error = json.loads((directory / "error.json").read_text(encoding="utf-8"))
            if error["error_status"] not in (409, 500):
                raise ValueError("Invalid worker error status")
            self._terminal(
                job,
                status="failed",
                error=error["error"],
                error_status=error["error_status"],
            )

    def _terminal(self, job: CalibrationJob, **updates: object) -> None:
        _cleanup(self.store.job_dir(job.run_id))
        self.store.update(job.run_id, completed_at=datetime.now(), **updates)

    def _fail(self, job: CalibrationJob) -> None:
        message = sanitize_job_error(logger, job.run_id, event="Calibration job failed")
        if self.registry.begin_finalize(job.run_id):
            self._terminal(job, status="cancelled")
        else:
            self._terminal(job, status="failed", error=message, error_status=500)

    def _finish(self, job: CalibrationJob) -> None:
        try:
            self.store.clear_process(job.run_id)
        finally:
            self.registry.release(job.run_id)
        self.store.prune_finished(self.registry.owned())

    def cancel(self, run_id: str) -> None:
        done = self.registry.cancel(run_id)
        if done is not None:
            done.wait()

    def recover(self) -> None:
        for job in self.store.list_jobs():
            if job.status in TERMINAL or self.registry.owns(job.run_id):
                continue
            pid = self.store.recorded_process(job.run_id)
            if pid is not None:
                terminate_orphan(pid, self.store.job_dir(job.run_id))
            else:
                terminate_orphans_by_command(self.store.job_dir(job.run_id))
            self._terminal(
                job,
                status="failed",
                error="API restarted during calibration",
                error_status=500,
            )
            self.store.clear_process(job.run_id)
        self.store.prune_finished(self.registry.owned())
