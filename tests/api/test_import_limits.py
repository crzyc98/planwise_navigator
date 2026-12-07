"""Data import bounds the work per request and keeps cell contents out of errors."""

from __future__ import annotations

import functools
import io
import json
import struct
import tracemalloc
import zipfile
from pathlib import Path

import pandas as pd
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

import planalign_api.config as api_config
from planalign_api.main import create_app
from planalign_api.models.imports import (
    FieldMapping,
    MappingSaveRequest,
    Transformation,
)
from planalign_api.services.mapping_engine import (
    MappingEngine,
    MappingError,
    validate_expression,
)

pytestmark = pytest.mark.fast

MARKER = "SECRET-123-45-6789"
HEADER = "EMP_ID,BIRTH,HIRE,PAY,ACTIVE,FIRST,LAST\n"
ROWS = [
    "E1,1980-01-01,2015-03-01,50000,true,Ann,Lee\n",
    "E2,1985-02-02,2016-04-01,60000,false,Bob,Kim\n",
]


def _calc(expr: str) -> FieldMapping:
    return FieldMapping(
        input_column="A",
        output_column="out",
        output_type="string",
        transformations=[
            Transformation(
                transform_type="calculated_field", params={"expression": expr}
            )
        ],
    )


def _eval(expr: str, df: pd.DataFrame) -> list[object]:
    return list(MappingEngine().apply(df, [_calc(expr)])["out"])


@pytest.fixture()
def frame() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "A": [1.0, 2.0],
            "B": [3.0, 5.0],
            "S": ["x", "y"],
            "salary": [1000.0, 2000.0],
            "first": ["Ann", "Bob"],
            "last": ["Lee", "Kim"],
        }
    )


# ---------------------------------------------------------------------------
# Calculated-field expressions
# ---------------------------------------------------------------------------


def test_long_flat_sum_is_a_clean_value_error(frame: pd.DataFrame) -> None:
    with pytest.raises(MappingError):
        _eval("+".join(["A"] * 1100), frame)


def test_node_count_limit_without_length_limit(frame: pd.DataFrame) -> None:
    with pytest.raises(MappingError, match="too complex"):
        validate_expression("+".join(["A"] * 40), {"A"})


def test_deep_nesting_is_rejected() -> None:
    with pytest.raises(MappingError, match="too complex"):
        validate_expression("-" * 20 + "1", set())


@pytest.mark.parametrize(
    "expr",
    ["'a' * 5", "S * 3", "S - S", "-S", "S / 2", "S + 1"],
)
def test_text_operands_are_rejected(frame: pd.DataFrame, expr: str) -> None:
    with pytest.raises(MappingError):
        _eval(expr, frame)


def test_text_concatenation_is_capped(frame: pd.DataFrame) -> None:
    big = pd.DataFrame({"A": ["x" * 3000], "B": ["y" * 3000]})
    with pytest.raises(MappingError, match="longer than 4096"):
        _eval("A + B", big)


@pytest.mark.parametrize("expr", ["1000000000 * 10000000", "1e16", "1e400 - 1"])
def test_huge_numbers_are_rejected(frame: pd.DataFrame, expr: str) -> None:
    with pytest.raises(MappingError):
        _eval(expr, frame)


def test_unexpected_evaluation_error_is_generic(frame: pd.DataFrame) -> None:
    mixed = pd.DataFrame({"A": ["x", 1], "B": ["y", "z"]})
    with pytest.raises(MappingError, match="could not be evaluated"):
        _eval("A + B", mixed)


def test_normal_expressions_still_work(frame: pd.DataFrame) -> None:
    assert _eval("salary * 1.03", frame) == [1030.0, 2060.0]
    assert _eval("first + ' ' + last", frame) == ["Ann Lee", "Bob Kim"]
    assert _eval("(A + B) / 2", frame) == [2.0, 3.5]


# ---------------------------------------------------------------------------
# Request model bounds
# ---------------------------------------------------------------------------


def test_request_models_bound_list_and_params_sizes() -> None:
    with pytest.raises(ValidationError):
        Transformation(transform_type="null_replace", params={"value": "x" * 5000})
    with pytest.raises(ValidationError):
        FieldMapping(
            input_column="A",
            output_column="out",
            output_type="string",
            transformations=[Transformation(transform_type="rename")] * 17,
        )
    mapping = FieldMapping(input_column="A", output_column="out", output_type="string")
    with pytest.raises(ValidationError):
        MappingSaveRequest(field_mappings=[mapping] * 501)


# ---------------------------------------------------------------------------
# Coercion messages
# ---------------------------------------------------------------------------


def test_coercion_error_names_rows_not_values() -> None:
    df = pd.DataFrame({"HIRE": ["2020-01-01", MARKER, "2020-02-02", MARKER]})
    mapping = FieldMapping(
        input_column="HIRE", output_column="employee_hire_date", output_type="date"
    )
    with pytest.raises(MappingError) as exc_info:
        MappingEngine().apply(df, [mapping])
    message = str(exc_info.value)
    assert "rows 2, 4" in message
    assert MARKER not in message


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.delenv("PLANALIGN_API_TOKEN", raising=False)
    settings = api_config.APISettings(
        workspaces_root=tmp_path / "workspaces",
        import_xlsx_max_unpacked_bytes=64 * 1024,
    )
    monkeypatch.setattr(api_config, "settings", settings)
    return TestClient(create_app(), raise_server_exceptions=False)


@pytest.fixture()
def workspace_id(client: TestClient) -> str:
    resp = client.post("/api/workspaces", json={"name": "limits"})
    assert resp.status_code == 201
    return resp.json()["id"]


def _upload(
    client: TestClient, workspace_id: str, name: str, content: bytes
) -> dict[str, object]:
    resp = client.post(
        f"/api/workspaces/{workspace_id}/imports/upload",
        files={"file": (name, content)},
    )
    return {"status": resp.status_code, "body": resp.json()}


def _csv_import(client: TestClient, workspace_id: str, rows: list[str]) -> str:
    result = _upload(client, workspace_id, "c.csv", (HEADER + "".join(rows)).encode())
    assert result["status"] == 201
    body = result["body"]
    assert isinstance(body, dict)
    return str(body["import_id"])


def _mapping_payload(hire_transforms: list[dict[str, object]]) -> dict[str, object]:
    fields = [
        ("EMP_ID", "employee_id", "string", []),
        ("BIRTH", "employee_birth_date", "date", []),
        ("HIRE", "employee_hire_date", "date", hire_transforms),
        ("PAY", "employee_gross_compensation", "decimal", []),
        ("ACTIVE", "active", "boolean", []),
    ]
    return {
        "field_mappings": [
            {
                "input_column": src,
                "output_column": out,
                "output_type": kind,
                "transformations": transforms,
            }
            for src, out, kind, transforms in fields
        ]
    }


def _save(client: TestClient, workspace_id: str, import_id: str, payload: object):
    return client.put(
        f"/api/workspaces/{workspace_id}/imports/{import_id}/mapping", json=payload
    )


def _xlsx_bytes(df: pd.DataFrame) -> bytes:
    buffer = io.BytesIO()
    df.to_excel(buffer, index=False)
    return buffer.getvalue()


def test_upload_rejects_too_many_columns(client: TestClient, workspace_id: str):
    df = pd.DataFrame([[1] * 501], columns=[f"c{i}" for i in range(501)])
    result = _upload(client, workspace_id, "wide.csv", df.to_csv(index=False).encode())
    assert result["status"] == 422
    assert "500 columns" in str(result["body"])


def test_xlsx_with_too_many_columns_is_rejected(
    client: TestClient, workspace_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        api_config.settings, "import_xlsx_max_unpacked_bytes", 512 * 1024 * 1024
    )
    df = pd.DataFrame([[1] * 501], columns=[f"c{i}" for i in range(501)])
    result = _upload(client, workspace_id, "wide.xlsx", _xlsx_bytes(df))
    assert result["status"] == 422
    assert "500 columns" in str(result["body"])


def test_upload_rejects_long_header(client: TestClient, workspace_id: str) -> None:
    content = ("A," + "h" * 257 + "\n1,2\n").encode()
    result = _upload(client, workspace_id, "long.csv", content)
    assert result["status"] == 422
    assert "256 characters" in str(result["body"])


def test_xlsx_over_unpacked_limit_is_rejected(
    client: TestClient, workspace_id: str
) -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("xl/padding.xml", "0" * (128 * 1024))
    result = _upload(client, workspace_id, "big.xlsx", buffer.getvalue())
    assert result["status"] == 422
    assert "once unpacked" in str(result["body"])


def _archive(*parts: tuple[str, bytes, int]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, content, method in parts:
            archive.writestr(name, content, compress_type=method)
    return buffer.getvalue()


def _central_entry(data: bytes, name: str) -> int:
    entry = data.index(b"PK\x01\x02")
    while data[entry + 46 : entry + 46 + len(name)] != name.encode():
        entry = data.index(b"PK\x01\x02", entry + 4)
    return entry


def _declare_size(data: bytes, name: str, size: int) -> bytes:
    """Rewrite one part's declared unpacked size in the central directory."""
    patched = bytearray(data)
    struct.pack_into("<I", patched, _central_entry(data, name) + 24, size)
    return bytes(patched)


def _checked_peak(data: bytes) -> tuple[Exception | None, int]:
    """Run the archive check on ``data``; return its error and peak memory."""
    from planalign_api.routers.imports import _check_xlsx_archive

    tracemalloc.start()
    try:
        _check_xlsx_archive(data)
        error: Exception | None = None
    except Exception as exc:  # noqa: BLE001 - returned to the caller to assert on
        error = exc
    finally:
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
    return error, peak


ZEROS = b"0" * (8 * 1024 * 1024)
LOW_PEAK_BYTES = 4 * 1024 * 1024


@functools.cache
def _rejected_archives() -> dict[str, bytes]:
    deflated = _archive(("[Content_Types].xml", ZEROS, zipfile.ZIP_DEFLATED))
    renamed = bytearray(_archive(("xl/a.xml", b"<a/>", zipfile.ZIP_DEFLATED)))
    renamed[30] = ord("b")  # first byte of the local header's name
    with pytest.warns(UserWarning, match="Duplicate name"):
        duplicated = _archive(
            ("xl/a.xml", b"<a/>", zipfile.ZIP_DEFLATED),
            ("xl/a.xml", b"<b/>", zipfile.ZIP_DEFLATED),
        )
    return {
        "understated deflate": _declare_size(deflated, "[Content_Types].xml", 64),
        "bzip2": _declare_size(
            _archive(("[Content_Types].xml", ZEROS, zipfile.ZIP_BZIP2)),
            "[Content_Types].xml",
            64,
        ),
        "lzma": _declare_size(
            _archive(("[Content_Types].xml", ZEROS, zipfile.ZIP_LZMA)),
            "[Content_Types].xml",
            64,
        ),
        "local name differs": bytes(renamed),
        "duplicate names": duplicated,
    }


@pytest.mark.parametrize(
    "case",
    [
        "understated deflate",
        "bzip2",
        "lzma",
        "local name differs",
        "duplicate names",
    ],
)
def test_xlsx_archive_is_refused_with_low_memory(
    client: TestClient, workspace_id: str, case: str
) -> None:
    from planalign_api.services.upload_shape import UploadShapeError

    data = _rejected_archives()[case]
    error, peak = _checked_peak(data)

    assert isinstance(error, UploadShapeError)
    assert peak < LOW_PEAK_BYTES
    assert _upload(client, workspace_id, "case.xlsx", data)["status"] == 422


def test_xlsx_archive_check_streams_a_large_honest_part() -> None:
    from planalign_api.services.xlsx_archive import check_xlsx_archive

    data = _archive(("xl/big.xml", ZEROS, zipfile.ZIP_DEFLATED))
    tracemalloc.start()
    try:
        check_xlsx_archive(
            io.BytesIO(data), max_unpacked_bytes=len(ZEROS), max_members=10
        )
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < LOW_PEAK_BYTES


def _written_unseekable(force_zip64: bool) -> bytes:
    """An archive written to a stream that cannot seek, so it uses data
    descriptors (sizes only in the central directory)."""

    class Unseekable(io.RawIOBase):
        def __init__(self) -> None:
            self.data = bytearray()

        def writable(self) -> bool:
            return True

        def write(self, chunk) -> int:  # type: ignore[no-untyped-def]
            self.data += chunk
            return len(chunk)

    sink = Unseekable()
    with zipfile.ZipFile(sink, "w", zipfile.ZIP_DEFLATED) as archive:
        with archive.open("xl/a.xml", "w", force_zip64=force_zip64) as part:
            part.write(b"<a/>" * 1000)
        archive.writestr("xl/b.xml", b"<b/>")
    return bytes(sink.data)


@pytest.mark.parametrize("force_zip64", [False, True])
def test_xlsx_archive_with_data_descriptors_is_accepted(force_zip64: bool) -> None:
    from planalign_api.services.xlsx_archive import check_xlsx_archive

    data = _written_unseekable(force_zip64)
    assert zipfile.ZipFile(io.BytesIO(data)).infolist()[0].flag_bits & 0x8
    check_xlsx_archive(io.BytesIO(data), max_unpacked_bytes=1 << 20, max_members=10)


def test_xlsx_archive_with_extra_compressed_data_is_refused() -> None:
    from planalign_api.services.upload_shape import UploadShapeError
    from planalign_api.services.xlsx_archive import check_xlsx_archive

    data = bytearray(_archive(("xl/a.xml", b"<a/>" * 100, zipfile.ZIP_DEFLATED)))
    entry = _central_entry(bytes(data), "xl/a.xml")
    real = struct.unpack_from("<I", data, entry + 20)[0]
    struct.pack_into("<I", data, entry + 20, real + 1)  # claims one byte more
    with pytest.raises(UploadShapeError):
        check_xlsx_archive(
            io.BytesIO(bytes(data)), max_unpacked_bytes=1 << 20, max_members=10
        )


def test_small_xlsx_still_uploads(client: TestClient, workspace_id: str) -> None:
    df = pd.DataFrame({"ID": ["E1"], "NAME": ["Ann"]})
    result = _upload(client, workspace_id, "ok.xlsx", _xlsx_bytes(df))
    assert result["status"] == 201


@pytest.mark.parametrize(
    "transforms",
    [
        [{"transform_type": "calculated_field", "params": {"expression": "'a' * 5"}}],
        [{"transform_type": "calculated_field", "params": {"expression": "NOPE"}}],
        [{"transform_type": "date_parse", "params": {"format": "%Y-%j"}}],
        [{"transform_type": "null_replace", "params": {"value": "x" * 300}}],
        [{"transform_type": "null_replace", "params": {"value": [1, 2]}}],
    ],
)
def test_save_mapping_rejects_bad_transformations(
    client: TestClient, workspace_id: str, transforms: list[dict[str, object]]
) -> None:
    import_id = _csv_import(client, workspace_id, ROWS)
    resp = _save(client, workspace_id, import_id, _mapping_payload(transforms))
    errors = resp.json()["validation_errors"]
    assert [e["field"] for e in errors] == ["transformations"]
    mapping_path = Path(
        api_config.settings.workspaces_root,
        workspace_id,
        "imports",
        import_id,
        "mapping.json",
    )
    assert not mapping_path.exists()


def test_save_mapping_rejects_oversize_transformation_list(
    client: TestClient, workspace_id: str
) -> None:
    import_id = _csv_import(client, workspace_id, ROWS)
    payload = _mapping_payload([{"transform_type": "rename", "params": {}}] * 17)
    resp = _save(client, workspace_id, import_id, payload)
    assert resp.status_code == 422


def test_save_mapping_accepts_valid_transformations(
    client: TestClient, workspace_id: str
) -> None:
    import_id = _csv_import(client, workspace_id, ROWS)
    payload = _mapping_payload(
        [{"transform_type": "date_parse", "params": {"format": "%Y-%m-%d"}}]
    )
    resp = _save(client, workspace_id, import_id, payload)
    assert resp.status_code == 200
    assert resp.json()["validation_errors"] == []


def _write_template(
    workspace_id: str, mappings: list[dict[str, object]], template_id: str
) -> None:
    path = Path(
        api_config.settings.workspaces_root, workspace_id, "templates", "imports"
    )
    path.mkdir(parents=True, exist_ok=True)
    record = {
        "template_id": template_id,
        "workspace_id": workspace_id,
        "name": "t",
        "field_mappings": mappings,
    }
    (path / f"{template_id}.json").write_text(json.dumps(record))


def test_apply_template_with_bad_expression_is_422_and_not_saved(
    client: TestClient, workspace_id: str
) -> None:
    import_id = _csv_import(client, workspace_id, ROWS)
    payload = _mapping_payload(
        [{"transform_type": "calculated_field", "params": {"expression": "'a' * 5"}}]
    )
    _write_template(workspace_id, payload["field_mappings"], "tpl1")  # type: ignore[arg-type]
    resp = client.post(
        f"/api/workspaces/{workspace_id}/imports/{import_id}/apply-template",
        json={"template_id": "tpl1"},
    )
    assert resp.status_code == 422
    assert resp.json()["detail"][0]["field"] == "transformations"
    mapping_path = Path(
        api_config.settings.workspaces_root,
        workspace_id,
        "imports",
        import_id,
        "mapping.json",
    )
    assert not mapping_path.exists()


def test_apply_missing_template_hides_exception_text(
    client: TestClient, workspace_id: str
) -> None:
    import_id = _csv_import(client, workspace_id, ROWS)
    resp = client.post(
        f"/api/workspaces/{workspace_id}/imports/{import_id}/apply-template",
        json={"template_id": "missing"},
    )
    assert resp.status_code == 404
    assert resp.json()["detail"] == "Template not found"


def _all_text_under(path: Path) -> str:
    return "".join(p.read_text(errors="ignore") for p in path.rglob("*") if p.is_file())


def test_failed_generate_keeps_cell_values_out_of_state(
    client: TestClient, workspace_id: str
) -> None:
    rows = [ROWS[0], f"E2,1985-02-02,{MARKER},60000,false,Bob,Kim\n"]
    import_id = _csv_import(client, workspace_id, rows)
    assert (
        _save(client, workspace_id, import_id, _mapping_payload([])).status_code == 200
    )

    preview = client.get(
        f"/api/workspaces/{workspace_id}/imports/{import_id}/mapped-preview"
    )
    resp = client.post(
        f"/api/workspaces/{workspace_id}/imports/{import_id}/generate",
        json={"census_as_of_date": "2025-12-31"},
    )

    assert resp.status_code == 422
    assert "(row 2)" in resp.json()["detail"]
    assert MARKER not in resp.text
    # Preview rows show the file by design; the messages must not repeat it.
    body = preview.json()
    messages = [w["message"] for w in body["transformation_warnings"]]
    messages.append(body["data_quality_skipped_reason"] or "")
    assert any("(row 2)" in m for m in messages)
    assert all(MARKER not in m for m in messages)
    ws = Path(api_config.settings.workspaces_root, workspace_id)
    metadata = json.loads((ws / "imports" / import_id / "metadata.json").read_text())
    assert metadata["status"] == "failed"
    assert "(row 2)" in metadata["error_message"]
    assert MARKER not in metadata["error_message"]
    assert MARKER not in _all_text_under(ws / "data" / "imports")


def test_unexpected_generate_failure_persists_a_generic_message(
    client: TestClient, workspace_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import_id = _csv_import(client, workspace_id, ROWS)
    assert (
        _save(client, workspace_id, import_id, _mapping_payload([])).status_code == 200
    )

    def _boom(*args: object, **kwargs: object) -> pd.DataFrame:
        raise RuntimeError("boom /srv/secret/path")

    monkeypatch.setattr(MappingEngine, "apply", _boom)
    resp = client.post(
        f"/api/workspaces/{workspace_id}/imports/{import_id}/generate",
        json={"census_as_of_date": "2025-12-31"},
    )

    assert resp.status_code == 422
    assert "/srv/secret" not in resp.text
    ws = Path(api_config.settings.workspaces_root, workspace_id)
    metadata = json.loads((ws / "imports" / import_id / "metadata.json").read_text())
    assert metadata["error_message"].startswith("Import failed (error_id: ")
    assert "/srv/secret" not in _all_text_under(ws)


def test_mapped_preview_with_bad_expression_is_422(
    client: TestClient, workspace_id: str
) -> None:
    import_id = _csv_import(client, workspace_id, ROWS)
    # Bypass save-time validation to cover mappings stored before it existed.
    mapping = FieldMapping(
        input_column="FIRST",
        output_column="first_name",
        output_type="string",
        transformations=[
            Transformation(
                transform_type="calculated_field",
                params={"expression": "FIRST * 3"},
            )
        ],
    )
    path = Path(api_config.settings.workspaces_root, workspace_id, "imports", import_id)
    (path / "mapping.json").write_text(json.dumps([mapping.model_dump(mode="json")]))

    preview = client.get(
        f"/api/workspaces/{workspace_id}/imports/{import_id}/mapped-preview"
    )
    flagged = client.get(
        f"/api/workspaces/{workspace_id}/imports/{import_id}/flagged-rows"
    )

    assert preview.status_code == 422
    assert "only on numbers" in preview.json()["detail"]
    assert flagged.status_code == 409


# ---------------------------------------------------------------------------
# Wide CSVs are rejected before a full parse, on both upload paths (#1353)
# ---------------------------------------------------------------------------

BOM = b"\xef\xbb\xbf"


def _wide_csv(columns: int, *, preamble: bytes = b"", first: str = "c0") -> bytes:
    header = ",".join([first] + [f"c{i}" for i in range(1, columns)])
    row = ",".join("1" for _ in range(columns))
    return preamble + (header + "\n" + row + "\n").encode()


def _quoted_comma_csv(columns: int) -> bytes:
    header = ",".join(f'"h,{i}"' for i in range(columns))
    return BOM + (header + "\n" + ",".join("1" for _ in range(columns)) + "\n").encode()


def _long_unicode_csv(rows: int, first: str | None = None) -> bytes:
    """A valid file over 1 MiB with 500 columns, most with long non-ASCII headers."""
    names = [f'"{"ü" * 250}{i:03d}"' for i in range(500)]
    values = ["12345"] * 500
    if first is not None:
        names[0], values[0] = first, "E1"
    header, row = ",".join(names), ",".join(values)
    return (header + "\n" + "\n".join([row] * rows) + "\n").encode()


OVERSIZED_FIRST_FIELD = _wide_csv(5_000, first="x" * 200_000)
BOM_MULTILINE_BYPASS = BOM + _wide_csv(5_000, first='"a\nb"')
PREAMBLE_THEN_WIDE = _wide_csv(2_000, preamble=b"Census export\n")
WIDE_FIRST_DATA_ROW = b"A,B\n1,2,3,4\n5,6,7,8\n"


@pytest.mark.parametrize(
    "content",
    [
        b"A,B\n1,2\n",
        BOM + b"A,B\n1,2\n",
        b'"last, first","id"\n"Lee, Ann",1\n',
        b'"two\nline header",B\r\n1,2\r\n',
        b"\n\n   \nA,B\n1,2\n",
        "Café,Naïve,…\n1,2,3\n".encode(),
        "Café,B\n1,2\n".encode("latin-1"),
        "a,b\n1,2\n".encode("utf-16"),
        b"A,B\n1,2,\n3,4,\n",
        _wide_csv(500),
        _quoted_comma_csv(500),
        _long_unicode_csv(400),
        b"A,B\n" + b"1,2\n" * 400_000,
        b"",
    ],
)
def test_width_check_accepts_normal_files(content: bytes) -> None:
    from planalign_api.services.upload_shape import check_csv_width

    check_csv_width(content, strip_bom=True)


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (_wide_csv(501), "500 columns"),
        (b"A,B\n" + b",".join(b"1" for _ in range(5_000)) + b"\n", "500 columns"),
        (BOM_MULTILINE_BYPASS, "500 columns"),
        (PREAMBLE_THEN_WIDE, "500 columns"),
        (OVERSIZED_FIRST_FIELD, "could not be read as CSV"),
        (b"x" * 200_000 + b"\n1\n", "could not be read as CSV"),
        (WIDE_FIRST_DATA_ROW, "more values than the header"),
        (b"," * (4 * 1024 * 1024) + b"\n1\n", "500 columns"),
        (b"a" * 100_000 + b"," + b"b" * 2_000_000 + b"\n", "could not be read"),
        (b"\n" * (2 * 1024 * 1024) + b"A,B\n", "header row is too long"),
    ],
)
def test_width_check_rejects(content: bytes, message: str) -> None:
    from planalign_api.services.upload_shape import UploadShapeError, check_csv_width

    with pytest.raises(UploadShapeError, match=message):
        check_csv_width(content, strip_bom=True)


def test_width_check_reads_only_the_probe_from_a_path(tmp_path: Path) -> None:
    from planalign_api.services.upload_shape import UploadShapeError, check_csv_width

    path = tmp_path / "wide.csv"
    path.write_bytes(b"," * (8 * 1024 * 1024))
    with pytest.raises(UploadShapeError, match="500 columns"):
        check_csv_width(path, strip_bom=True)


def _no_pandas(monkeypatch: pytest.MonkeyPatch) -> None:
    import planalign_api.routers.imports as imports_router

    def _no_parse(*args: object, **kwargs: object) -> object:
        raise AssertionError("pandas must not parse this file")

    monkeypatch.setattr(imports_router.pd, "read_csv", _no_parse)


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (_wide_csv(5_000), "500 columns"),
        (OVERSIZED_FIRST_FIELD, "could not be read as CSV"),
        (BOM_MULTILINE_BYPASS, "500 columns"),
        (PREAMBLE_THEN_WIDE, "500 columns"),
        (WIDE_FIRST_DATA_ROW, "more values than the header"),
    ],
)
def test_import_rejects_wide_csv_before_pandas_parses_it(
    client: TestClient,
    workspace_id: str,
    monkeypatch: pytest.MonkeyPatch,
    content: bytes,
    message: str,
) -> None:
    _no_pandas(monkeypatch)
    result = _upload(client, workspace_id, "wide.csv", content)
    assert result["status"] == 422
    assert message in str(result["body"])


def test_import_rejects_a_later_row_wider_than_the_header(
    client: TestClient, workspace_id: str
) -> None:
    # The wide row comes after the probed records, so pandas reports it.
    content = b"A,B\n" + b"1,2\n" * 60 + b"5,6,7\n"
    result = _upload(client, workspace_id, "late.csv", content)
    assert result["status"] == 422
    assert "Could not parse file" in str(result["body"])


def _detected_names(result: dict[str, object]) -> list[str]:
    body = result["body"]
    assert isinstance(body, dict)
    return [column["name"] for column in body["detected_columns"]]


def test_import_keeps_quoted_and_bom_headers(
    client: TestClient, workspace_id: str
) -> None:
    content = BOM + b'"last, first","two\nline",ID\n"Lee, Ann",x,1\n'
    result = _upload(client, workspace_id, "quoted.csv", content)
    assert result["status"] == 201
    assert _detected_names(result) == ["last, first", "two\nline", "ID"]


def test_import_accepts_bom_quoted_comma_500_columns(
    client: TestClient, workspace_id: str
) -> None:
    result = _upload(client, workspace_id, "wide-ok.csv", _quoted_comma_csv(500))
    assert result["status"] == 201
    names = _detected_names(result)
    assert len(names) == 500
    assert names[0] == "h,0"


def test_import_accepts_large_file_with_long_unicode_headers(
    client: TestClient, workspace_id: str
) -> None:
    result = _upload(client, workspace_id, "big.csv", _long_unicode_csv(400))
    assert result["status"] == 201
    assert len(_detected_names(result)) == 500


@pytest.mark.parametrize(
    "content",
    [
        "a,b\n1,2\n".encode("utf-16"),
        "Café,B\n1,2\n".encode("latin-1"),
        b"A,B\n1,2,\n3,4,\n",
    ],
)
def test_import_other_encodings_parse_as_before(
    client: TestClient, workspace_id: str, content: bytes
) -> None:
    """Same columns as the pre-#1353 parse (UTF-8, then latin-1, no index_col)."""
    try:
        before = pd.read_csv(io.BytesIO(content), dtype=object)
    except UnicodeDecodeError:
        before = pd.read_csv(io.BytesIO(content), dtype=object, encoding="latin-1")
    result = _upload(client, workspace_id, "enc.csv", content)
    assert result["status"] == 201
    assert _detected_names(result) == [str(column) for column in before.columns]


def _census_written(tmp_path: Path) -> bool:
    return any((tmp_path / "workspaces").rglob("census.parquet"))


def _direct_upload(client: TestClient, workspace_id: str, name: str, content: bytes):
    return client.post(
        f"/api/workspaces/{workspace_id}/upload",
        files={"file": (name, content, "application/octet-stream")},
    )


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (_wide_csv(501, first="employee_id"), "more than 500 columns"),
        (_wide_csv(50_000, first="employee_id"), "too wide to read"),
        (_wide_csv(200_000, first="employee_id"), "too wide to read"),
        (PREAMBLE_THEN_WIDE, "500 columns"),
        (_wide_csv(50_000, preamble=b"Census export\n"), "too wide to read"),
        (OVERSIZED_FIRST_FIELD, "500 columns"),
        (BOM_MULTILINE_BYPASS, "500 columns"),
    ],
)
def test_direct_upload_rejects_wide_csv_without_writing_census(
    client: TestClient,
    workspace_id: str,
    tmp_path: Path,
    content: bytes,
    message: str,
) -> None:
    import time

    started = time.perf_counter()
    resp = _direct_upload(client, workspace_id, "wide.csv", content)
    assert resp.status_code == 422
    assert message in resp.json()["detail"]
    assert not _census_written(tmp_path)
    assert time.perf_counter() - started < 10.0


def test_direct_upload_checks_columns_after_parsing(
    client: TestClient,
    workspace_id: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import planalign_api.services.file_service as file_service

    monkeypatch.setattr(file_service, "_reject_wide_csv", lambda *args: None)
    resp = _direct_upload(
        client, workspace_id, "wide.csv", _wide_csv(600, first="employee_id")
    )
    assert resp.status_code == 422
    assert "more than 500 columns" in resp.json()["detail"]
    assert not _census_written(tmp_path)


def test_direct_upload_rejects_wide_parquet(
    client: TestClient, workspace_id: str, tmp_path: Path
) -> None:
    import duckdb

    source = tmp_path / "wide-source.parquet"
    columns = ", ".join(["'E1' AS employee_id"] + [f"1 AS c{i}" for i in range(500)])
    with duckdb.connect() as conn:
        conn.execute(f"COPY (SELECT {columns}) TO '{source}' (FORMAT parquet)")
    resp = _direct_upload(client, workspace_id, "wide.parquet", source.read_bytes())
    assert resp.status_code == 422
    assert "more than 500 columns" in resp.json()["detail"]
    assert not _census_written(tmp_path)


@pytest.mark.parametrize(
    "content",
    [
        BOM + b'employee_id,"name, full"\nE1,"Lee, Ann"\nE2,Bob\n',
        b'employee_id,"a|b",c;d,e|f\nE1,x,y,z\nE2,x,y,z\n',
        _long_unicode_csv(400, first="employee_id"),
    ],
)
def test_direct_upload_accepts_normal_csv(
    client: TestClient, workspace_id: str, content: bytes
) -> None:
    resp = _direct_upload(client, workspace_id, "census.csv", content)
    assert resp.status_code == 201, resp.text


# ---------------------------------------------------------------------------
# Round 3 (#1353): rows near the top, BOM per parse attempt, extra values,
# Parquet metadata, sniff errors
# ---------------------------------------------------------------------------

# Header fits; the first data row opens a quoted field that runs past the
# probe and is followed by millions of commas.
# A 500-column header; the first data row's values stay within the header's
# width until the 1 MiB mark, then the row continues with millions of commas.
LONG_FIRST_ROW = (
    ",".join(f"c{i}" for i in range(500)).encode()
    + b"\n"
    + b",".join([b"x" * 2200] * 499)
    + b"," * 3_000_000
    + b"\n"
)
# Read as UTF-8 (BOM stripped) the header is 5,000 columns; read with the BOM
# kept, the quote is literal and the commas fall inside a quoted field. The
# invalid byte comes after the rows pandas reads.
BOM_LATE_INVALID_BYTE = (
    BOM
    + b'"a\n",'
    + ",".join(f"c{i}" for i in range(1, 5_000)).encode()
    + b"\n"
    + b"1\n" * 2_500_000
    + b"\xff\n"
)


def test_width_check_rejects_a_long_row_near_the_top() -> None:
    from planalign_api.services.upload_shape import UploadShapeError, check_csv_width

    with pytest.raises(UploadShapeError, match="row near the top of the file"):
        check_csv_width(LONG_FIRST_ROW, strip_bom=True)


def test_width_check_allows_a_probe_cut_inside_a_later_row() -> None:
    from planalign_api.services.upload_shape import check_csv_width

    # 1 MiB ends inside a row that is neither the header nor the first data row.
    content = b"A,B\n1,2\n" + b"3,4\n" * 262_141 + b'5,"' + b"y" * 4096 + b'"\n'
    assert len(content) > 1024 * 1024 > len(content) - 4100
    check_csv_width(content, strip_bom=True)


def test_width_check_strips_the_bom_only_when_asked() -> None:
    from planalign_api.services.upload_shape import UploadShapeError, check_csv_width

    quoted = _quoted_comma_csv(500)
    check_csv_width(quoted, strip_bom=True)
    with pytest.raises(UploadShapeError, match="500 columns"):
        check_csv_width(quoted, strip_bom=False)


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (LONG_FIRST_ROW, "row near the top of the file"),
        (BOM_LATE_INVALID_BYTE, "500 columns"),
        (b"A,B\n1,2,\n3,4,EXTRA\n", "more values than the header"),
    ],
)
def test_import_rejects_round_three_shapes_before_pandas(
    client: TestClient,
    workspace_id: str,
    monkeypatch: pytest.MonkeyPatch,
    content: bytes,
    message: str,
) -> None:
    _no_pandas(monkeypatch)
    result = _upload(client, workspace_id, "shape.csv", content)
    assert result["status"] == 422
    assert message in str(result["body"])


class _RecordingConnection:
    """Delegates to a DuckDB connection and records every statement."""

    def __init__(self, conn: object, statements: list[str]) -> None:
        self._conn = conn
        self._statements = statements

    def execute(self, sql: str, *args: object) -> object:
        self._statements.append(sql)
        return self._conn.execute(sql, *args)  # type: ignore[attr-defined]

    def __getattr__(self, name: str) -> object:
        return getattr(self._conn, name)

    def __enter__(self) -> "_RecordingConnection":
        return self

    def __exit__(self, *exc: object) -> None:
        self._conn.close()  # type: ignore[attr-defined]


def test_wide_parquet_is_rejected_before_the_table_is_built(
    client: TestClient,
    workspace_id: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import duckdb

    import planalign_api.services.file_service as file_service

    source = tmp_path / "wide-source.parquet"
    columns = ", ".join(["'E1' AS employee_id"] + [f"1 AS c{i}" for i in range(500)])
    with duckdb.connect() as conn:
        conn.execute(f"COPY (SELECT {columns}) TO '{source}' (FORMAT parquet)")
    statements: list[str] = []
    real_connect = duckdb.connect
    monkeypatch.setattr(
        file_service.duckdb,
        "connect",
        lambda *a, **kw: _RecordingConnection(real_connect(*a, **kw), statements),
    )
    resp = _direct_upload(client, workspace_id, "wide.parquet", source.read_bytes())
    assert resp.status_code == 422
    assert "more than 500 columns" in resp.json()["detail"]
    assert not any("CREATE TABLE census" in sql for sql in statements)


MISSING_EMPLOYEE_ID = (
    "Failed to parse file: Missing required column(s): employee_id. "
    "Found columns: column0"
)


@pytest.mark.parametrize("content", [b"", BOM, BOM + b"\n"])
def test_direct_upload_of_empty_csv_matches_origin_main(
    client: TestClient, workspace_id: str, content: bytes
) -> None:
    """origin/main answers 422 with this message for all three files."""
    resp = _direct_upload(client, workspace_id, "empty.csv", content)
    assert resp.status_code == 422
    assert resp.json()["detail"] == MISSING_EMPLOYEE_ID


def test_sniff_leaves_the_callers_memory_limit_alone(tmp_path: Path) -> None:
    import duckdb

    from planalign_api.services.file_service import _load_census_table

    path = tmp_path / "ok.csv"
    path.write_bytes(b"employee_id,name\nE1,Ann\n")
    with duckdb.connect(":memory:") as conn:
        conn.execute("SET memory_limit = '1GB'")
        before = conn.execute("SELECT current_setting('memory_limit')").fetchone()
        assert _load_census_table(conn, ".csv", str(path)) == {"employee_id", "name"}
        after = conn.execute("SELECT current_setting('memory_limit')").fetchone()
    assert after == before
