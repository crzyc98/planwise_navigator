"""Bounded streaming helpers for multipart uploads."""

from __future__ import annotations

import logging
import tempfile
import time
from pathlib import Path

from fastapi import HTTPException, UploadFile, status

logger = logging.getLogger(__name__)

UPLOAD_CHUNK_BYTES = 1024 * 1024
# Census uploads and their converted output use this name prefix inside the
# workspace data folder until they are saved; workspace exports skip them.
UPLOAD_TEMP_PREFIX = "_temp_upload"
# A temporary upload file this old is left over from an interrupted upload.
STALE_UPLOAD_SECONDS = 3600.0


def upload_suffix(filename: str) -> str:
    """An upload's lower-case file type, e.g. ``.csv`` ("" for ``.csv`` alone)."""
    return Path(filename).suffix.lower()


def is_upload_temp_file(path: Path) -> bool:
    """Whether ``path`` is an in-progress or leftover census upload file."""
    return path.name.startswith(UPLOAD_TEMP_PREFIX)


def remove_stale_upload_files(
    directory: Path, max_age_seconds: float = STALE_UPLOAD_SECONDS
) -> None:
    """Remove upload files in ``directory`` older than ``max_age_seconds``.

    Uploads in progress are younger than this, so they are never removed.
    """
    cutoff = time.time() - max_age_seconds
    for path in directory.glob(f"{UPLOAD_TEMP_PREFIX}*"):
        try:
            if path.is_file() and path.stat().st_mtime < cutoff:
                path.unlink(missing_ok=True)
        except FileNotFoundError:
            continue
        except OSError:
            logger.warning("Could not remove leftover upload file %s", path)


async def stream_upload_to_tempfile(
    file: UploadFile,
    *,
    suffix: str,
    max_file_bytes: int,
    request_bytes_so_far: int = 0,
    max_request_bytes: int | None = None,
    directory: Path | None = None,
    prefix: str | None = None,
) -> tuple[Path, int]:
    """Write an upload to disk without retaining the complete body in memory.

    The file gets a unique name in ``directory`` (the system temp directory by
    default). The partially written file is removed if a size limit is
    exceeded or the request is interrupted.
    """
    temp_path: Path | None = None
    file_size = 0
    completed = False

    try:
        with tempfile.NamedTemporaryFile(
            suffix=suffix, prefix=prefix, dir=directory, delete=False
        ) as temp_file:
            temp_path = Path(temp_file.name)
            while chunk := await file.read(UPLOAD_CHUNK_BYTES):
                file_size += len(chunk)
                if file_size > max_file_bytes:
                    raise HTTPException(
                        status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                        detail=_size_limit_detail("File", max_file_bytes),
                    )
                if (
                    max_request_bytes is not None
                    and request_bytes_so_far + file_size > max_request_bytes
                ):
                    raise HTTPException(
                        status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                        detail=_size_limit_detail(
                            "Total upload size", max_request_bytes
                        ),
                    )
                temp_file.write(chunk)

        assert temp_path is not None
        completed = True
        return temp_path, file_size
    finally:
        if not completed and temp_path is not None:
            temp_path.unlink(missing_ok=True)


def _size_limit_detail(scope: str, limit_bytes: int) -> str:
    """Format a consistent upload-size error message."""
    limit_megabytes = limit_bytes // (1024 * 1024)
    return f"{scope} exceeds {limit_megabytes}MB limit"
