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


class UploadShapeError(ValueError):
    """An upload is over a size or shape limit; the message is safe to show."""


def too_many_columns_error() -> UploadShapeError:
    """The error for a file over the column limit, shared by every upload path."""
    return UploadShapeError(f"The file has more than {MAX_IMPORT_COLUMNS} columns.")


def check_csv_width(source: bytes | Path, *, strip_bom: bool) -> None:
    """Reject a CSV whose first rows pandas would read as too wide.

    Reads only the first ``CSV_PROBE_BYTES`` with the dialect pandas gets in
    the import path (comma, double-quote quoting) and checks the first
    ``CSV_PROBE_RECORDS`` records. Call it once per parse attempt:
    ``strip_bom=True`` before the UTF-8 read, ``False`` before the latin-1
    fallback, which keeps a UTF-8 BOM as text. Rejects a record over the
    column limit, a header or first data row that does not end inside the
    probe, a value past the header's last column, or any CSV read error.

    This stops cheap extreme files early; it does not bound the memory of
    every parse, and rows further down are bounded only by the upload size.
    """
    probe, complete = _read_probe(source)
    if strip_bom:
        probe = probe.removeprefix(codecs.BOM_UTF8)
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
    if len(records) > 1 and not records[1][1]:
        raise UploadShapeError(
            "A row near the top of the file is too long: the header and first "
            f"data row must end within the first {CSV_PROBE_BYTES // (1024 * 1024)} "
            "MiB of the file."
        )
    _check_extra_values(records[0][0], [fields for fields, _ in records[1:]])


def _read_probe(source: bytes | Path) -> tuple[bytes, bool]:
    """Return the first probe bytes and whether they are the whole file."""
    if isinstance(source, Path):
        with source.open("rb") as handle:
            data = handle.read(CSV_PROBE_BYTES + 1)
    else:
        data = source[: CSV_PROBE_BYTES + 1]
    return data[:CSV_PROBE_BYTES], len(data) <= CSV_PROBE_BYTES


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


def _check_extra_values(header: list[str], rows: list[list[str]]) -> None:
    """Reject a probed row with a value past the header's last column.

    With ``index_col=False`` pandas would drop such values without an error.
    Empty trailing fields (a trailing delimiter) are fine.
    """
    width = len(header)
    if any(value.strip() for row in rows for value in row[width:]):
        raise UploadShapeError(
            "A row near the top of the file has more values than the header "
            "row has columns."
        )
