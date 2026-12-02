"""Cheap shape checks that run before an uploaded CSV is parsed in full."""

from __future__ import annotations

import csv
import io
from collections.abc import Iterator
from pathlib import Path

MAX_IMPORT_COLUMNS = 500
# Bytes of the file read to find the header row. A valid header (at most
# MAX_IMPORT_COLUMNS headers of at most 256 characters each) is well under this.
CSV_HEADER_PROBE_BYTES = 1024 * 1024
# Delimiters DuckDB's CSV sniffer may choose.
SNIFFED_CSV_DELIMITERS = ",;\t|"


class UploadShapeError(ValueError):
    """An upload is over a size or shape limit; the message is safe to show."""


def check_csv_header_width(source: bytes | Path, delimiters: str = ",") -> None:
    """Reject a CSV whose header row is too wide, reading only its first bytes.

    The header is read with each delimiter in ``delimiters`` and the widest
    reading counts. Files that pass still get the full shape check after
    parsing; this only stops a huge header row from being parsed first.
    """
    probe, complete = _read_probe(source)
    lines = io.StringIO(probe.decode("latin-1"), newline="").readlines()
    headers = [_first_record(lines, delimiter) for delimiter in delimiters]
    if any(len(fields) > MAX_IMPORT_COLUMNS for fields, _ in headers):
        raise UploadShapeError(f"The file has more than {MAX_IMPORT_COLUMNS} columns.")
    if not complete and not all(ended for _, ended in headers):
        raise UploadShapeError(
            "The header row is too long: it must end within the first "
            f"{CSV_HEADER_PROBE_BYTES // (1024 * 1024)} MiB of the file."
        )


def _read_probe(source: bytes | Path) -> tuple[bytes, bool]:
    """Return the first probe bytes and whether they are the whole file."""
    if isinstance(source, Path):
        with source.open("rb") as handle:
            data = handle.read(CSV_HEADER_PROBE_BYTES + 1)
    else:
        data = source[: CSV_HEADER_PROBE_BYTES + 1]
    return data[:CSV_HEADER_PROBE_BYTES], len(data) <= CSV_HEADER_PROBE_BYTES


def _first_record(lines: list[str], delimiter: str) -> tuple[list[str], bool]:
    """Return the first non-blank record and whether it ended inside ``lines``.

    Blank and whitespace-only lines are skipped, as pandas does. A record the
    reader cannot finish (an unreadable field) counts as not ended.
    """
    consumed = 0

    def _feed() -> Iterator[str]:
        nonlocal consumed
        for line in lines:
            consumed += 1
            yield line

    try:
        for record in csv.reader(_feed(), delimiter=delimiter):
            if len(record) > 1 or (record and record[0].strip()):
                return record, consumed < len(lines)
    except csv.Error:
        return [], False
    return [], False
