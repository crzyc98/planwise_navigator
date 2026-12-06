"""Regression tests for bounded multipart upload handling."""

from __future__ import annotations

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import duckdb
import pytest
from fastapi import HTTPException

import planalign_api.routers.imports as imports_router
import planalign_api.routers.workspaces as workspaces_router
from planalign_api.models.export import ImportValidationResponse
from planalign_api.services import upload_stream

pytestmark = pytest.mark.fast


class ChunkedUpload:
    """Minimal upload double that records requested read sizes."""

    def __init__(self, content: bytes):
        self._content = content
        self._position = 0
        self.read_sizes: list[int] = []

    async def read(self, size: int) -> bytes:
        self.read_sizes.append(size)
        chunk = self._content[self._position : self._position + size]
        self._position += len(chunk)
        return chunk


def test_streaming_upload_rejects_before_reading_the_full_body(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(upload_stream, "UPLOAD_CHUNK_BYTES", 2)
    monkeypatch.setattr(upload_stream.tempfile, "tempdir", str(tmp_path))
    file = ChunkedUpload(b"abcd")

    with pytest.raises(HTTPException) as error:
        asyncio.run(
            upload_stream.stream_upload_to_tempfile(
                file,  # type: ignore[arg-type]
                suffix=".7z",
                max_file_bytes=3,
            )
        )

    assert error.value.status_code == 413
    assert file.read_sizes == [2, 2]
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("path", ["/import/validate", "/import"])
def test_archive_endpoints_reject_oversized_uploads_before_processing(
    client_factory, monkeypatch, path: str
) -> None:
    monkeypatch.setattr(workspaces_router, "MAX_IMPORT_SIZE_BYTES", 3)
    client = client_factory(None)

    response = client.post(
        f"/api/workspaces{path}",
        files={"file": ("workspace.7z", b"four", "application/x-7z-compressed")},
    )

    assert response.status_code == 413


def test_validate_archive_removes_temporary_upload_after_success(
    client_factory, monkeypatch, tmp_path
) -> None:
    """Successful validation must not retain the uploaded archive on disk."""
    monkeypatch.setattr(upload_stream.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(
        workspaces_router.ExportService,
        "validate_archive",
        lambda self, archive_path, file_size: ImportValidationResponse(valid=True),
    )
    client = client_factory(None)

    response = client.post(
        "/api/workspaces/import/validate",
        files={"file": ("workspace.7z", b"archive", "application/x-7z-compressed")},
    )

    assert response.status_code == 200
    assert response.json()["valid"] is True
    assert list(tmp_path.glob("*.7z")) == []


def test_bulk_import_reports_uploads_that_exceed_the_request_total(
    client_factory, monkeypatch
) -> None:
    """A file over the request total is reported, not raised past earlier imports."""
    monkeypatch.setattr(workspaces_router, "MAX_IMPORT_SIZE_BYTES", 3)
    monkeypatch.setattr(workspaces_router, "MAX_BULK_IMPORT_SIZE_BYTES", 3)
    client = client_factory(None)

    response = client.post(
        "/api/workspaces/bulk-import",
        files=[
            ("files", ("first.7z", b"ok", "application/x-7z-compressed")),
            ("files", ("second.7z", b"ok", "application/x-7z-compressed")),
        ],
    )

    assert response.status_code == 200
    results = response.json()["results"]
    assert [entry["name"] for entry in results] == ["first.7z", "second.7z"]
    assert results[1]["status"] == "partial"
    assert "Total upload size" in results[1]["warnings"][0]
    assert response.json()["completed"] == 2


def test_census_upload_rejects_oversized_upload_before_parsing(
    client_factory, monkeypatch
) -> None:
    monkeypatch.setattr(imports_router, "MAX_UPLOAD_BYTES", 3)
    client = client_factory(None)
    workspace = client.post("/api/workspaces", json={"name": "Upload test"})
    assert workspace.status_code == 201

    response = client.post(
        f"/api/workspaces/{workspace.json()['id']}/imports/upload",
        files={"file": ("census.csv", b"id\nx\n", "text/csv")},
    )

    assert response.status_code == 413


CENSUS_CSV = (
    b"employee_id,employee_hire_date,employee_gross_compensation,"
    b"employee_birth_date,active\n"
    b"E1,2020-01-15,75000,1985-06-01,true\n"
)


def _census_workspace(client) -> str:
    workspace = client.post("/api/workspaces", json={"name": "Census upload"})
    assert workspace.status_code == 201
    return workspace.json()["id"]


def _data_dir(workspace_id: str):
    import planalign_api.config as api_config

    return Path(api_config.settings.workspaces_root) / workspace_id / "data"


def test_census_file_upload_streams_into_the_workspace(
    client_factory, monkeypatch
) -> None:
    import planalign_api.routers.files as files_router
    from planalign_api.services.file_service import FileService

    client = client_factory(None)
    workspace_id = _census_workspace(client)
    streamed: list[Path] = []
    real_stream = files_router.stream_upload_to_tempfile
    real_save = FileService.save_uploaded_path

    async def stream_spy(*args, **kwargs):
        path, size = await real_stream(*args, **kwargs)
        streamed.append(path)
        return path, size

    def save_spy(self, workspace_id, source, filename, date_formats=None):
        assert source == streamed[0]
        assert source.read_bytes() == CENSUS_CSV
        return real_save(self, workspace_id, source, filename, date_formats)

    monkeypatch.setattr(files_router, "stream_upload_to_tempfile", stream_spy)
    monkeypatch.setattr(FileService, "save_uploaded_path", save_spy)

    response = client.post(
        f"/api/workspaces/{workspace_id}/upload",
        files={"file": ("census.csv", CENSUS_CSV, "text/csv")},
    )

    assert response.status_code == 201, response.text
    assert streamed[0].parent == _data_dir(workspace_id)
    assert streamed[0].name.startswith("_temp_upload")
    assert not streamed[0].exists()


def test_oversized_census_file_stream_leaves_nothing_behind(
    tmp_path, monkeypatch
) -> None:
    import planalign_api.routers.files as files_router

    monkeypatch.setattr(files_router, "MAX_UPLOAD_SIZE", 8)
    monkeypatch.setattr(upload_stream, "UPLOAD_CHUNK_BYTES", 4)
    file = ChunkedUpload(CENSUS_CSV)
    file.filename = "census.csv"  # type: ignore[attr-defined]

    with pytest.raises(HTTPException) as error:
        asyncio.run(files_router._stream_census_upload(file, tmp_path))  # type: ignore[arg-type]

    assert error.value.status_code == 413
    assert error.value.detail == "File exceeds 0MB limit"
    assert list(tmp_path.iterdir()) == []


def test_overlapping_census_uploads_each_read_their_own_file(
    tmp_path, monkeypatch
) -> None:

    from planalign_api.services import file_service as file_service_module
    from planalign_api.services.file_service import FileService

    service = FileService(tmp_path)
    (tmp_path / "ws").mkdir()
    both_written = threading.Barrier(2, timeout=10)
    seen: dict[str, int] = {}
    original = file_service_module._load_census_table

    def load_after_both_are_written(conn, suffix, path):
        both_written.wait()
        columns = original(conn, suffix, path)
        row = conn.execute("SELECT count(*) FROM census").fetchone()
        seen[threading.current_thread().name] = row[0] if row else -1
        return columns

    def upload(rows: int) -> int:
        threading.current_thread().name = f"rows-{rows}"
        body = CENSUS_CSV + b"E2,2021-03-01,80000,1990-02-15,true\n" * (rows - 1)
        service.save_uploaded_file("ws", body, "census.csv")
        return rows

    monkeypatch.setattr(
        file_service_module, "_load_census_table", load_after_both_are_written
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(upload, [1, 3]))

    assert results == [1, 3]
    assert seen == {"rows-1": 1, "rows-3": 3}
    leftovers = [p.name for p in (tmp_path / "ws" / "data").iterdir()]
    assert leftovers == ["census.parquet"]


NO_EMPLOYEE_ID_CSV = b"name,active\nAnn,true\n"


def test_rejected_census_upload_keeps_the_existing_census(tmp_path) -> None:
    from planalign_api.services.file_service import FileService

    service = FileService(tmp_path)
    (tmp_path / "ws").mkdir()
    _, _, saved = service.save_uploaded_file("ws", CENSUS_CSV, "census.csv")
    before = Path(saved).read_bytes()

    with pytest.raises(ValueError, match="Missing required column"):
        service.save_uploaded_file("ws", NO_EMPLOYEE_ID_CSV, "bad.csv")

    assert Path(saved).read_bytes() == before
    assert [p.name for p in (tmp_path / "ws" / "data").iterdir()] == ["census.parquet"]


def test_rejected_upload_cannot_remove_an_overlapping_good_upload(
    tmp_path, monkeypatch
) -> None:

    from planalign_api.services.file_service import FileService

    service = FileService(tmp_path)
    (tmp_path / "ws").mkdir()
    good_saved = threading.Event()
    original = FileService._parse_and_validate_file

    def validate_after_the_good_upload(self, file_path):
        if threading.current_thread().name == "bad":
            assert good_saved.wait(timeout=10)
        return original(self, file_path)

    monkeypatch.setattr(
        FileService, "_parse_and_validate_file", validate_after_the_good_upload
    )

    def upload(name: str, body: bytes) -> str:
        threading.current_thread().name = name
        try:
            service.save_uploaded_file("ws", body, f"{name}.csv")
        except ValueError:
            return "rejected"
        finally:
            if name == "good":
                good_saved.set()
        return "saved"

    with ThreadPoolExecutor(max_workers=2) as pool:
        bad = pool.submit(upload, "bad", NO_EMPLOYEE_ID_CSV)
        good = pool.submit(upload, "good", CENSUS_CSV)
        outcomes = (bad.result(), good.result())

    assert outcomes == ("rejected", "saved")

    census = tmp_path / "ws" / "data" / "census.parquet"
    rows = duckdb.sql(f"SELECT employee_id FROM '{census}'").fetchall()
    assert rows == [("E1",)]


def _workspace_with_upload_leftover(root: Path) -> Path:
    workspace = root / "ws"
    data = workspace / "data"
    data.mkdir(parents=True)
    (workspace / "workspace.json").write_text('{"id": "ws", "name": "WS"}')
    (data / "census.parquet").write_bytes(b"census")
    (data / "_temp_upload1a2b.csv").write_bytes(b"partial upload")
    return workspace


def test_workspace_export_skips_upload_files(tmp_path) -> None:
    import py7zr

    from planalign_api.services.export_service import ExportService
    from planalign_api.storage.workspace_storage import WorkspaceStorage

    workspace = _workspace_with_upload_leftover(tmp_path)
    storage = WorkspaceStorage(tmp_path)
    service = ExportService(storage)
    manifest = service.create_manifest("ws", "WS", workspace)
    archive_path = tmp_path / "out.7z"
    service.create_archive(workspace, manifest, archive_path)

    with py7zr.SevenZipFile(archive_path, "r") as archive:
        names = set(archive.getnames())
    exported = {p.name for p in storage.get_workspace_files_for_export("ws")}

    assert "data/census.parquet" in names
    assert not any("_temp_upload" in name for name in names)
    assert manifest.contents.file_count == 2
    assert exported == {"workspace.json", "census.parquet"}


def test_imported_files_list_leaves_out_upload_files(tmp_path) -> None:
    from planalign_api.services.file_service import FileService

    _workspace_with_upload_leftover(tmp_path)

    names = [f["name"] for f in FileService(tmp_path).list_workspace_files("ws")]

    assert names == ["census.parquet"]


def test_leftover_upload_files_are_removed_before_the_next_upload(
    tmp_path,
) -> None:
    import os
    import time

    from planalign_api.services.file_service import FileService

    data = _workspace_with_upload_leftover(tmp_path) / "data"
    leftover = data / "_temp_upload1a2b.csv"
    two_hours_ago = time.time() - 7200
    os.utime(leftover, (two_hours_ago, two_hours_ago))
    in_progress = data / "_temp_upload9z8y.csv"
    in_progress.write_bytes(b"still uploading")

    assert FileService(tmp_path).upload_directory("ws") == data

    assert not leftover.exists()
    assert in_progress.exists()
    assert (data / "census.parquet").exists()


def test_in_memory_census_over_the_limit_writes_nothing(tmp_path, monkeypatch) -> None:
    from planalign_api.services.file_service import FileService

    monkeypatch.setattr(FileService, "MAX_FILE_SIZE_BYTES", 8)
    service = FileService(tmp_path)

    with pytest.raises(ValueError, match="File exceeds maximum size"):
        service.save_uploaded_file("ws", CENSUS_CSV, "census.csv")

    assert not (tmp_path / "ws" / "data").exists()


def test_in_memory_census_write_error_leaves_no_file(tmp_path) -> None:
    from planalign_api.services.file_service import FileService

    with pytest.raises(TypeError):
        FileService(tmp_path).save_uploaded_file(
            "ws", "not bytes", "census.csv"  # type: ignore[arg-type]
        )

    assert list((tmp_path / "ws" / "data").iterdir()) == []


def test_census_upload_named_only_by_extension_is_refused_first(
    client_factory,
) -> None:
    client = client_factory(None)
    workspace_id = _census_workspace(client)

    response = client.post(
        f"/api/workspaces/{workspace_id}/upload",
        files={"file": (".csv", CENSUS_CSV, "text/csv")},
    )

    assert response.status_code == 400
    assert response.json()["detail"] == (
        "File must be .parquet or .csv, got: no extension"
    )
