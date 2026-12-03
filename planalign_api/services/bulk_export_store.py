"""Thread-safe state for bulk workspace exports and their archives.

Each bulk export writes archives into one private temporary directory. The
archives stay downloadable, as often as needed, until BULK_EXPORT_MAX_AGE_SECONDS
after the export finished, until DELETE removes them, or until newer finished
exports push the export past BULK_EXPORT_MAX_RETAINED. Pending and running
exports are never removed. Every change happens under one lock.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
import itertools
import logging
from pathlib import Path
import shutil
import tempfile
import threading
from typing import BinaryIO

from ..models.export import BulkExportStatus, BulkOperationStatus, ExportResult

logger = logging.getLogger(__name__)

BULK_EXPORT_DIR_PREFIX = "planalign_bulk_export_"
BULK_EXPORT_MAX_AGE_SECONDS = 3600
BULK_EXPORT_MAX_RETAINED = 10
BULK_EXPORT_PRUNE_INTERVAL_SECONDS = 60.0

_RUNNING = (BulkOperationStatus.PENDING, BulkOperationStatus.IN_PROGRESS)


class DeleteOutcome(str, Enum):
    """Result of deleting a bulk export."""

    DELETED = "deleted"
    NOT_FOUND = "not_found"
    RUNNING = "running"


@dataclass
class _BulkExport:
    status: BulkExportStatus
    seq: int
    export_dir: Path | None = None
    archives: dict[str, Path] = field(default_factory=dict)
    finished_at: datetime | None = None

    @property
    def running(self) -> bool:
        return self.status.status in _RUNNING


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class BulkExportStore:
    """Bulk-export operations, their archives, and their expiry."""

    def __init__(self, clock: Callable[[], datetime] = _utcnow) -> None:
        self._clock = clock
        self._lock = threading.RLock()
        self._exports: dict[str, _BulkExport] = {}
        self._seq = itertools.count()

    # -- lifecycle ---------------------------------------------------------

    def start(self, operation_id: str, total: int) -> BulkExportStatus:
        """Register a pending export."""
        status = BulkExportStatus(
            operation_id=operation_id,
            status=BulkOperationStatus.PENDING,
            total=total,
            completed=0,
            results=[],
        )
        with self._lock:
            self._exports[operation_id] = _BulkExport(status, next(self._seq))
            return status.model_copy(deep=True)

    def begin(self, operation_id: str) -> Path:
        """Mark an export running and give it a private directory."""
        with self._lock:
            export = self._exports.get(operation_id)
            if export is None:
                raise ValueError(f"Operation not found: {operation_id}")
            export.status.status = BulkOperationStatus.IN_PROGRESS
            export.export_dir = Path(tempfile.mkdtemp(prefix=BULK_EXPORT_DIR_PREFIX))
            return export.export_dir

    def set_current(self, operation_id: str, workspace_name: str | None) -> None:
        """Record which workspace is being exported."""
        with self._lock:
            export = self._exports.get(operation_id)
            if export is not None:
                export.status.current_workspace = workspace_name

    def add_result(
        self, operation_id: str, result: ExportResult, archive: Path | None
    ) -> None:
        """Record one workspace's result and, on success, its archive."""
        with self._lock:
            export = self._exports.get(operation_id)
            if export is None:
                return
            export.status.results.append(result)
            export.status.completed += 1
            if archive is not None:
                export.archives[result.workspace_id] = archive

    def finish(self, operation_id: str, succeeded: bool) -> BulkExportStatus:
        """Mark an export finished, start its expiry clock and prune."""
        with self._lock:
            export = self._exports[operation_id]
            export.status.current_workspace = None
            export.status.status = (
                BulkOperationStatus.COMPLETED
                if succeeded
                else BulkOperationStatus.FAILED
            )
            export.finished_at = self._clock()
            if not export.archives and export.export_dir is not None:
                shutil.rmtree(export.export_dir, ignore_errors=True)
                export.export_dir = None
            status = export.status.model_copy(deep=True)
        self.prune()
        return status

    # -- reads -------------------------------------------------------------

    def status(self, operation_id: str) -> BulkExportStatus | None:
        """A copy of the export's status, or None when unknown or expired."""
        self.prune()
        with self._lock:
            export = self._exports.get(operation_id)
            return export.status.model_copy(deep=True) if export else None

    def open_archive(
        self, operation_id: str, workspace_id: str
    ) -> tuple[BinaryIO, str] | None:
        """Open an archive for reading, or None when it is gone.

        Opened under the lock, so DELETE or pruning cannot remove the file
        between the lookup and the open; an open file stays readable after it
        is removed.
        """
        self.prune()
        with self._lock:
            export = self._exports.get(operation_id)
            archive = export.archives.get(workspace_id) if export else None
            if archive is None:
                return None
            try:
                return archive.open("rb"), archive.name
            except FileNotFoundError:
                return None

    # -- removal -----------------------------------------------------------

    def delete(self, operation_id: str) -> DeleteOutcome:
        """Remove a finished export's archives."""
        with self._lock:
            export = self._exports.get(operation_id)
            if export is None:
                return DeleteOutcome.NOT_FOUND
            if export.running:
                return DeleteOutcome.RUNNING
            self._remove_locked(operation_id)
            return DeleteOutcome.DELETED

    def prune(self, max_age_seconds: float = BULK_EXPORT_MAX_AGE_SECONDS) -> None:
        """Remove expired exports and any beyond the retention cap."""
        cutoff = self._clock() - timedelta(seconds=max_age_seconds)
        with self._lock:
            finished = sorted(
                (
                    (export.finished_at, export.seq, operation_id)
                    for operation_id, export in self._exports.items()
                    if export.finished_at is not None
                ),
            )
            expired = [op_id for done, _, op_id in finished if done < cutoff]
            with_archives = [
                op_id
                for done, _, op_id in finished
                if done >= cutoff and self._exports[op_id].archives
            ]
            excess = with_archives[
                : max(0, len(with_archives) - BULK_EXPORT_MAX_RETAINED)
            ]
            for operation_id in [*expired, *excess]:
                self._remove_locked(operation_id)
            active = {e.export_dir for e in self._exports.values() if e.export_dir}
        _remove_orphan_dirs(active, cutoff)

    def clear(self) -> None:
        """Remove every export and archive (shutdown)."""
        with self._lock:
            for operation_id in list(self._exports):
                self._remove_locked(operation_id)

    def _remove_locked(self, operation_id: str) -> None:
        export = self._exports.pop(operation_id, None)
        if export is None:
            return
        for archive in export.archives.values():
            try:
                archive.unlink(missing_ok=True)
            except OSError:
                logger.warning("Could not remove bulk export archive %s", archive)
        if export.export_dir is not None:
            shutil.rmtree(export.export_dir, ignore_errors=True)


def _remove_orphan_dirs(active: set[Path], cutoff: datetime) -> None:
    """Remove old export directories no store knows about (e.g. pre-restart)."""
    root = Path(tempfile.gettempdir())
    for candidate in root.glob(f"{BULK_EXPORT_DIR_PREFIX}*"):
        if candidate in active or candidate.is_symlink() or not candidate.is_dir():
            continue
        try:
            stale = candidate.stat().st_mtime < cutoff.timestamp()
        except FileNotFoundError:
            continue
        if stale:
            shutil.rmtree(candidate, ignore_errors=True)
