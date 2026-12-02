"""Cheap shape checks that run before an uploaded file is parsed in full."""

from __future__ import annotations

import codecs
import csv
import io
from collections.abc import Iterator
from pathlib import Path

MAX_IMPORT_COLUMNS = 500
# Bytes of a CSV read before pandas parses it. A valid header (at most
# MAX_IMPORT_COLUMNS headers of at most 256 characters each) is well under this.
CSV_PROBE_BYTES = 1024 * 1024
# Records inside the probe whose width is checked.
CSV_PROBE_RECORDS = 50
_UTF8_CHUNK_BYTES = 1024 * 1024


class UploadShapeError(ValueError):
    """An upload is over a size or shape limit; the message is safe to show."""


def too_many_columns_error() -> UploadShapeError:
    """The error for a file over the column limit, shared by every upload path."""
    return UploadShapeError(f"The file has more than {MAX_IMPORT_COLUMNS} columns.")


def check_csv_width(source: bytes | Path) -> None:
    """Reject a CSV pandas would read as too wide, reading only its start.

    Reads the first ``CSV_PROBE_BYTES`` with the dialect pandas gets in the
    import path (comma, double-quote quoting, UTF-8 BOM stripped only when
    pandas will decode the file as UTF-8) and checks the first
    ``CSV_PROBE_RECORDS`` records. A header that does not end inside the
    probe, a record over the column limit, a first data row wider than the
    header, or any CSV read error is rejected.
    """
    probe, complete = _read_probe(source)
    if probe.startswith(codecs.BOM_UTF8) and _is_utf8(source):
        probe = probe[len(codecs.BOM_UTF8) :]
    # Latin-1 maps bytes 1:1, so quotes, commas and newlines keep their places.
    lines = io.StringIO(probe.decode("latin-1"), newline="").readlines()
    records = _probe_records(lines, complete)
    if any(len(fields) > MAX_IMPORT_COLUMNS for fields, _ in records):
        raise too_many_columns_error()
    if not records or not records[0][1]:
        if complete:
            return
        raise UploadShapeError(
            "The header row is too long: it must end within the first "
            f"{CSV_PROBE_BYTES // (1024 * 1024)} MiB of the file."
        )
    if len(records) > 1:
        _check_first_row(records[0][0], records[1][0])


def _read_probe(source: bytes | Path) -> tuple[bytes, bool]:
    """Return the first probe bytes and whether they are the whole file."""
    if isinstance(source, Path):
        with source.open("rb") as handle:
            data = handle.read(CSV_PROBE_BYTES + 1)
    else:
        data = source[: CSV_PROBE_BYTES + 1]
    return data[:CSV_PROBE_BYTES], len(data) <= CSV_PROBE_BYTES


def _is_utf8(source: bytes | Path) -> bool:
    """Whether the whole file decodes as UTF-8, read in bounded chunks."""
    decoder = codecs.getincrementaldecoder("utf-8")()
    try:
        for chunk in _chunks(source):
            decoder.decode(chunk)
        decoder.decode(b"", final=True)
    except UnicodeDecodeError:
        return False
    return True


def _chunks(source: bytes | Path) -> Iterator[bytes]:
    if isinstance(source, Path):
        with source.open("rb") as handle:
            while chunk := handle.read(_UTF8_CHUNK_BYTES):
                yield chunk
        return
    for start in range(0, len(source), _UTF8_CHUNK_BYTES):
        yield source[start : start + _UTF8_CHUNK_BYTES]


def _probe_records(lines: list[str], complete: bool) -> list[tuple[list[str], bool]]:
    """Return the first non-blank records and whether each ended in the probe.

    Blank and whitespace-only lines are skipped, as pandas does. A record
    reaching the end of a partial probe may be cut short, so it has not ended.
    """
    consumed = 0

    def _feed() -> Iterator[str]:
        nonlocal consumed
        for line in lines:
            consumed += 1
            yield line

    records: list[tuple[list[str], bool]] = []
    try:
        for record in csv.reader(_feed()):
            if len(record) > 1 or (record and record[0].strip()):
                records.append((record, complete or consumed < len(lines)))
            if len(records) >= CSV_PROBE_RECORDS:
                break
    except csv.Error as exc:
        raise UploadShapeError(
            "The start of the file could not be read as CSV: a field is longer "
            f"than {csv.field_size_limit():,} characters or quoting is broken."
        ) from exc
    return records


def _check_first_row(header: list[str], row: list[str]) -> None:
    """Reject a first data row with values past the header's last column.

    pandas keeps that row's width as the expected width and, with
    ``index_col=False``, silently drops the extra values. Empty trailing
    fields (a trailing delimiter) are fine.
    """
    if any(value.strip() for value in row[len(header) :]):
        raise UploadShapeError(
            "The first data row has more values than the header row has columns."
        )
