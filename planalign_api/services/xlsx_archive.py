"""Measure what an uploaded .xlsx workbook really unpacks to, before parsing it.

The central directory's sizes are only declarations, so each part is read
from its local header and inflated in small steps, counting the bytes it
really produces. Memory use stays at a few chunks however large a part is.
"""

from __future__ import annotations

import struct
import zipfile
import zlib
from typing import BinaryIO

from .upload_shape import UploadShapeError

CHUNK_BYTES = 64 * 1024
_LOCAL_HEADER = struct.Struct("<4s2B4HL2L2H")
_LOCAL_SIGNATURE = b"PK\x03\x04"
_ENCRYPTED = 0x1
_UTF8_NAME = 0x800
_SUPPORTED_METHODS = (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
_INVALID = "The file is not a valid .xlsx workbook."


def check_xlsx_archive(
    handle: BinaryIO, *, max_unpacked_bytes: int, max_members: int
) -> None:
    """Raise UploadShapeError unless every part unpacks to its declared size
    and the parts together stay within ``max_unpacked_bytes``."""
    try:
        with zipfile.ZipFile(handle) as archive:
            members = archive.infolist()
        _check_directory(members, max_unpacked_bytes, max_members)
        archive_size = handle.seek(0, 2)
        for member in members:
            _check_member(handle, member, archive_size)
    except UploadShapeError:
        raise
    except (zipfile.BadZipFile, ValueError, EOFError, struct.error) as exc:
        raise UploadShapeError(_INVALID) from exc


def _check_directory(
    members: list[zipfile.ZipInfo], max_unpacked_bytes: int, max_members: int
) -> None:
    if len(members) > max_members:
        raise UploadShapeError(
            f"The workbook has more than {max_members} internal parts."
        )
    if len({member.filename for member in members}) != len(members):
        raise UploadShapeError(_INVALID)
    for member in members:
        if member.flag_bits & _ENCRYPTED:
            raise UploadShapeError("Password-protected workbooks are not supported.")
        if member.compress_type not in _SUPPORTED_METHODS:
            raise UploadShapeError(
                "The workbook uses a compression method .xlsx files do not use."
            )
    if sum(member.file_size for member in members) > max_unpacked_bytes:
        raise UploadShapeError(
            "The workbook is larger than "
            f"{max_unpacked_bytes // (1024 * 1024)} MiB once unpacked."
        )


def _check_member(handle: BinaryIO, member: zipfile.ZipInfo, archive_size: int) -> None:
    """Check one part's local header, then measure its data."""
    handle.seek(member.header_offset)
    fields = _LOCAL_HEADER.unpack(handle.read(_LOCAL_HEADER.size))
    signature, flags, method = fields[0], fields[3], fields[4]
    name_length, extra_length = fields[10], fields[11]
    name = handle.read(name_length)
    encoding = "utf-8" if flags & _UTF8_NAME else "cp437"
    if (
        signature != _LOCAL_SIGNATURE
        or flags & _ENCRYPTED
        or method != member.compress_type
        or name.decode(encoding) != member.orig_filename
    ):
        raise UploadShapeError(_INVALID)
    data_start = handle.seek(extra_length, 1)
    if data_start + member.compress_size > archive_size:
        raise UploadShapeError(_INVALID)
    if method == zipfile.ZIP_STORED:
        unpacked = member.compress_size
    else:
        unpacked = _inflated_size(handle, member.compress_size, member.file_size)
    if unpacked != member.file_size:
        raise UploadShapeError(_INVALID)


def _inflated_size(handle: BinaryIO, compressed: int, declared: int) -> int:
    """Inflate ``compressed`` bytes in bounded steps; stop past ``declared``."""
    inflater = zlib.decompressobj(-zlib.MAX_WBITS)
    produced = 0
    remaining = compressed
    while remaining and not inflater.eof:
        data = handle.read(min(CHUNK_BYTES, remaining))
        if not data:
            raise UploadShapeError(_INVALID)
        remaining -= len(data)
        produced += _inflate_chunk(inflater, data, declared - produced)
    if not inflater.eof or remaining or inflater.unused_data:
        raise UploadShapeError(_INVALID)
    return produced


def _inflate_chunk(inflater: zlib._Decompress, data: bytes, allowed: int) -> int:
    """Feed one chunk, never holding more than CHUNK_BYTES of output."""
    produced = 0
    while True:
        output = inflater.decompress(data, CHUNK_BYTES)
        produced += len(output)
        if produced > allowed:
            raise UploadShapeError(_INVALID)
        data = inflater.unconsumed_tail
        if inflater.eof or (not data and len(output) < CHUNK_BYTES):
            return produced
