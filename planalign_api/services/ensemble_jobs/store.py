"""On-disk records for Studio seed-ensemble jobs.

Each job owns ``workspaces/<ws>/ensembles/<job_id>/``::

    job.json         the EnsembleJob record (atomic temp-file + rename writes)
    work/            config, seeds, dbt overlay and per-seed databases;
                     removed when the job ends
    ensemble.duckdb  the aggregate, kept for completed/partial jobs
    job.log          tail of the CLI output, for support
"""

from __future__ import annotations

import logging
import re
import shutil
import threading
from pathlib import Path
from typing import Callable, Optional

from pydantic import ValidationError

from ...models.ensemble_job import EnsembleJob, EnsembleOutput
from ..param_fit.jobs import atomic_write_json
from ..path_guard import (
    PathGuardError,
    ProtectedPathError,
    require_safe_path_component,
    require_unlinked_folder,
)

logger = logging.getLogger(__name__)

JOBS_DIRNAME = "ensembles"
JOB_FILENAME = "job.json"
WORK_DIRNAME = "work"
LOG_FILENAME = "job.log"
ENSEMBLE_DB_FILENAME = "ensemble.duckdb"
JOB_ID_PATTERN = re.compile(r"^ens_[0-9a-f]{12}$")

_write_lock = threading.RLock()


def is_job_id(value: str) -> bool:
    """Job ids are generated tokens; anything else never reaches the disk."""
    return isinstance(value, str) and JOB_ID_PATTERN.fullmatch(value) is not None


class EnsembleJobStore:
    """Read and write ensemble job records under one workspaces root."""

    def __init__(self, workspaces_root: Path):
        self.workspaces_root = Path(workspaces_root)

    def jobs_root(self, workspace_id: str) -> Path:
        """Raises ProtectedPathError when a folder on the way is a symlink."""
        require_safe_path_component(workspace_id, label="workspace_id")
        return require_unlinked_folder(
            self.workspaces_root, self.workspaces_root / workspace_id / JOBS_DIRNAME
        )

    def job_dir(self, workspace_id: str, job_id: str) -> Path:
        """``job_id`` must be one generated token, never a path.

        Raises ProtectedPathError when a folder on the way is a symlink.
        """
        if not is_job_id(job_id):
            raise PathGuardError("job_id is not a valid identifier")
        return require_unlinked_folder(
            self.workspaces_root, self.jobs_root(workspace_id) / job_id
        )

    def checked_job_dir(self, workspace_id: str, job_id: str) -> Optional[Path]:
        """``job_dir``, or None (logged) when a folder on the way is a symlink."""
        try:
            return self.job_dir(workspace_id, job_id)
        except ProtectedPathError:
            logger.warning("Skipped linked ensemble job folder %s", job_id)
            return None

    def work_dir(self, workspace_id: str, job_id: str) -> Path:
        """Raises ProtectedPathError when a folder on the way is a symlink."""
        return require_unlinked_folder(
            self.workspaces_root, self.job_dir(workspace_id, job_id) / WORK_DIRNAME
        )

    def save(self, job: EnsembleJob) -> None:
        directory = self.job_dir(job.workspace_id, job.job_id)
        directory.mkdir(parents=True, exist_ok=True)
        with _write_lock:
            atomic_write_json(directory / JOB_FILENAME, job.model_dump(mode="json"))

    def load(self, workspace_id: str, job_id: str) -> Optional[EnsembleJob]:
        if not is_job_id(job_id):
            return None
        job_dir = self.checked_job_dir(workspace_id, job_id)
        if job_dir is None:
            return None
        path = job_dir / JOB_FILENAME
        if not path.is_file():
            return None
        try:
            job = EnsembleJob.model_validate_json(path.read_text(encoding="utf-8"))
        except (OSError, ValidationError, ValueError):
            logger.warning("Unreadable ensemble job record: %s", path)
            return None
        if job.job_id != job_id:
            logger.warning("Ignoring ensemble job record for another job: %s", path)
            return None
        # The folder is the truth: workspaces imported by earlier releases kept
        # the source workspace's id and database path in their job records.
        return job.model_copy(
            update={
                "workspace_id": workspace_id,
                "output": self._own_output(job, path.parent),
            }
        )

    @staticmethod
    def _own_output(job: EnsembleJob, job_dir: Path) -> Optional[EnsembleOutput]:
        """The job's output read from its own folder, or None without one there."""
        if job.output is None:
            return None
        own = job_dir / ENSEMBLE_DB_FILENAME
        if own.is_symlink() or not own.is_file():
            return None
        return job.output.model_copy(
            update={"database_path": str(job_dir.resolve() / ENSEMBLE_DB_FILENAME)}
        )

    def list_jobs(self, workspace_id: str) -> list[EnsembleJob]:
        try:
            root = self.jobs_root(workspace_id)
        except ProtectedPathError:
            logger.warning("Skipped linked ensemble folder in %s", workspace_id)
            return []
        if not root.is_dir():
            return []
        jobs = [self.load(workspace_id, entry.name) for entry in root.iterdir()]
        found = [job for job in jobs if job is not None]
        return sorted(found, key=lambda job: job.created_at, reverse=True)

    def update(
        self, workspace_id: str, job_id: str, mutate: Callable[[EnsembleJob], None]
    ) -> Optional[EnsembleJob]:
        """Read-modify-write one record under the store lock."""
        with _write_lock:
            job = self.load(workspace_id, job_id)
            if job is None:
                return None
            mutate(job)
            self.save(job)
            return job

    def remove_work(self, workspace_id: str, job_id: str) -> None:
        self._remove(workspace_id, job_id, WORK_DIRNAME)

    def remove_job(self, workspace_id: str, job_id: str) -> None:
        """Delete the job's whole folder, record included."""
        self._remove(workspace_id, job_id)

    def _remove(self, workspace_id: str, job_id: str, *names: str) -> None:
        """Delete ``names`` in the job's folder, or the folder itself.

        Nothing is removed when a folder on the way is a symlink, and a link
        among ``names`` is left in place rather than followed.
        """
        job_dir = self.checked_job_dir(workspace_id, job_id)
        if job_dir is None:
            return
        for path in [job_dir / name for name in names] or [job_dir]:
            shutil.rmtree(path, ignore_errors=True)
