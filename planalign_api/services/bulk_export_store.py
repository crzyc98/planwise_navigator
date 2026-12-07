"""Thread-safe state for bulk workspace exports and their archives.

Each bulk export writes archives into one private temporary directory. The
archives stay downloadable, as often as needed, until BULK_EXPORT_MAX_AGE_SECONDS
after the export finished, until DELETE removes them, or until newer finished
exports push the export past BULK_EXPORT_MAX_RETAINED or past the byte cap the
caller passes to ``finish`` (the newest finished export is always kept). Pending
and running exports are never removed, and ``start`` refuses a new export
while the given number are already running. Every change happens under one
lock.

Every store's directories are listed in one process-wide registry, so the
cleanup of leftover directories (from a crash or an earlier run) never
removes a directory any store is still using.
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
import time
from typing import BinaryIO

from ..models.export import BulkExportStatus, BulkOperationStatus, ExportResult

logger = logging.getLogger(__name__)

BULK_EXPORT_DIR_PREFIX = "planalign_bulk_export_"
BULK_EXPORT_MAX_AGE_SECONDS = 3600
BULK_EXPORT_MAX_RETAINED = 10
BULK_EXPORT_PRUNE_INTERVAL_SECONDS = 60.0

_RUNNING = (BulkOperationStatus.PENDING, BulkOperationStatus.IN_PROGRESS)

_live_dirs: set[Path] = set()
_live_dirs_lock = threading.Lock()


def _new_export_dir() -> Path:
    export_dir = Path(tempfile.mkdtemp(prefix=BULK_EXPORT_DIR_PREFIX))
    with _live_dirs_lock:
        _live_dirs.add(export_dir)
    return export_dir


def _remove_export_dir(export_dir: Path) -> None:
    shutil.rmtree(export_dir, ignore_errors=True)
    with _live_dirs_lock:
        _live_dirs.discard(export_dir)


class BulkExportBusyError(Exception):
    """Too many bulk exports are running to start another."""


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
    archive_bytes: int = 0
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

    def start(
        self, operation_id: str, total: int, max_running: int | None = None
    ) -> BulkExportStatus:
        """Register a pending export, unless ``max_running`` are already running."""
        status = BulkExportStatus(
            operation_id=operation_id,
            status=BulkOperationStatus.PENDING,
            total=total,
            completed=0,
            results=[],
        )
        with self._lock:
            running = sum(export.running for export in self._exports.values())
            if max_running is not None and running >= max_running:
                raise BulkExportBusyError(
                    "Too many bulk exports are running. Wait for one to finish "
                    "before starting another."
                )
            self._exports[operation_id] = _BulkExport(status, next(self._seq))
            return status.model_copy(deep=True)

    def begin(self, operation_id: str) -> Path:
        """Give an export a private directory, then mark it running."""
        with self._lock:
            export = self._exports.get(operation_id)
            if export is None:
                raise ValueError(f"Operation not found: {operation_id}")
            export.export_dir = _new_export_dir()
            export.status.status = BulkOperationStatus.IN_PROGRESS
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
        size = 0
        if archive is not None:
            try:
                size = archive.stat().st_size
            except OSError:
                logger.warning("Bulk export archive is missing: %s", archive)
                archive = None
        with self._lock:
            export = self._exports.get(operation_id)
            if export is None:
                return
            export.status.results.append(result)
            export.status.completed += 1
            if archive is not None:
                export.archives[result.workspace_id] = archive
                export.archive_bytes += size

    def finish(
        self,
        operation_id: str,
        succeeded: bool,
        max_retained_bytes: int | None = None,
    ) -> BulkExportStatus | None:
        """Mark an export finished, start its expiry clock and prune.

        Older finished exports are removed until the archives kept fit in
        ``max_retained_bytes``; this export is kept even if it alone does not.

        Returns None when the export was removed meanwhile (e.g. shutdown).
        """
        with self._lock:
            export = self._exports.get(operation_id)
            if export is None:
                return None
            export.status.current_workspace = None
            export.status.status = (
                BulkOperationStatus.COMPLETED
                if succeeded
                else BulkOperationStatus.FAILED
            )
            export.finished_at = self._clock()
            if not export.archives and export.export_dir is not None:
                _remove_export_dir(export.export_dir)
                export.export_dir = None
            status = export.status.model_copy(deep=True)
        self.prune(max_retained_bytes=max_retained_bytes)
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

    def prune(
        self,
        max_age_seconds: float = BULK_EXPORT_MAX_AGE_SECONDS,
        max_retained_bytes: int | None = None,
    ) -> None:
        """Remove expired exports and any beyond the retention caps."""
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
            oversize = self._over_bytes_locked(
                with_archives[len(excess) :], max_retained_bytes
            )
            for operation_id in [*expired, *excess, *oversize]:
                self._remove_locked(operation_id)
        remove_orphan_export_dirs(max_age_seconds)

    def _over_bytes_locked(
        self, retained: list[str], max_bytes: int | None
    ) -> list[str]:
        """Oldest exports to drop so the rest fit in ``max_bytes``; keeps the newest."""
        if max_bytes is None:
            return []
        total = sum(self._exports[op_id].archive_bytes for op_id in retained)
        dropped: list[str] = []
        for operation_id in retained[:-1]:
            if total <= max_bytes:
                break
            total -= self._exports[operation_id].archive_bytes
            dropped.append(operation_id)
        return dropped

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
            _remove_export_dir(export.export_dir)


def remove_orphan_export_dirs(
    max_age_seconds: float = BULK_EXPORT_MAX_AGE_SECONDS,
) -> None:
    """Remove old export directories no live store uses (e.g. from a crash).

    Needs no store, so it also runs at startup and when no export was made.
    """
    cutoff = time.time() - max_age_seconds
    with _live_dirs_lock:
        live = set(_live_dirs)
    for candidate in Path(tempfile.gettempdir()).glob(f"{BULK_EXPORT_DIR_PREFIX}*"):
        if candidate in live or candidate.is_symlink() or not candidate.is_dir():
            continue
        try:
            stale = candidate.stat().st_mtime < cutoff
        except FileNotFoundError:
            continue
        if stale:
            shutil.rmtree(candidate, ignore_errors=True)
