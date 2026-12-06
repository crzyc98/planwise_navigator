"""Studio census history sets for parameter fitting (#588, US1)."""

from __future__ import annotations

import hashlib
import os
import shutil
import time
from pathlib import Path

import pytest

from tests.fixtures.param_fit import StubCommands, history_files, make_harness

pytestmark = [pytest.mark.fast]


@pytest.fixture(scope="module")
def three_years(tmp_path_factory) -> list[Path]:
    return history_files(tmp_path_factory.mktemp("history") / "census", years=3)


@pytest.fixture
def harness(tmp_path):
    return make_harness(tmp_path, StubCommands(fixture_pack=tmp_path / "unused"))


def test_upload_previews_every_snapshot(harness, three_years):
    response = harness.upload(three_years)

    assert response.status_code == 201, response.text
    body = response.json()
    years = [snapshot["year"] for snapshot in body["snapshots"]]
    assert years == [2022, 2023, 2024]
    first = body["snapshots"][0]
    assert first["sha256"] == hashlib.sha256(three_years[0].read_bytes()).hexdigest()
    assert first["row_count"] > 0
    assert first["as_of_date"] == "2022-12-31"
    assert len(body["source_digest"]) == 64


def test_upload_previews_both_backtest_splits(harness, three_years):
    body = harness.upload(three_years).json()
    splits = {item["holdout_years"]: item for item in body["splits"]}

    one = splits[1]["split"]
    assert one["fit_years"] == [2022, 2023]
    assert one["holdout_years"] == [2024]
    assert one["boundary_year"] == 2023
    assert one["simulation_effective_date"] == "2024-12-31"
    assert splits[2]["split"] is None
    assert "leaves 1 year to fit" in splits[2]["error"]
    assert "--holdout" not in splits[2]["error"]
    assert "Choose a 1-year holdout" in splits[2]["error"]


def test_year_gap_is_rejected_and_nothing_is_kept(harness, three_years, tmp_path):
    response = harness.upload([three_years[0], three_years[2]])

    assert response.status_code == 422
    assert "consecutive" in response.json()["detail"]
    assert harness.client.get(harness.url("/fit-history")).json() == []


def test_single_snapshot_is_rejected(harness, three_years):
    response = harness.upload(three_years[:1])

    assert response.status_code == 422
    assert "at least 2" in response.json()["detail"]


def test_duplicate_year_is_rejected(harness, three_years, tmp_path):
    copy = tmp_path / "census_2022_copy.csv"
    shutil.copy(three_years[0], copy)
    response = harness.upload([three_years[0], copy, three_years[1]])

    assert response.status_code == 422


def test_non_census_extension_is_rejected(harness, tmp_path):
    bogus = tmp_path / "census_2022.txt"
    bogus.write_text("nope")
    response = harness.upload([bogus, bogus])

    assert response.status_code == 422
    assert "not a .parquet or .csv" in response.json()["detail"]


def test_errors_never_echo_server_paths(harness, tmp_path):
    broken = tmp_path / "census_2022.csv"
    broken.write_text("employee_id\nE1\n")
    other = tmp_path / "census_2023.csv"
    other.write_text("employee_id\nE1\n")

    response = harness.upload([broken, other])

    assert response.status_code == 422
    assert str(tmp_path) not in response.json()["detail"]


def test_list_get_and_delete(harness, three_years):
    created = harness.upload(three_years).json()
    history_id = created["history_id"]

    listed = harness.client.get(harness.url("/fit-history")).json()
    fetched = harness.client.get(harness.url(f"/fit-history/{history_id}")).json()
    deleted = harness.client.delete(harness.url(f"/fit-history/{history_id}"))

    assert [item["history_id"] for item in listed] == [history_id]
    assert fetched["source_digest"] == created["source_digest"]
    assert deleted.status_code == 204
    missing = harness.client.get(harness.url(f"/fit-history/{history_id}"))
    assert missing.status_code == 404


def test_get_rehashes_the_stored_files(harness, three_years):
    created = harness.upload(three_years).json()
    history_id = created["history_id"]
    stored = harness.storage.workspaces_root / harness.workspace_id / "fit_history"
    target = next((stored / history_id / "files").glob("*2024*"))
    target.write_text(target.read_text() + target.read_text().splitlines()[1] + "\n")

    fetched = harness.client.get(harness.url(f"/fit-history/{history_id}")).json()

    assert fetched["source_digest"] != created["source_digest"]


def test_unknown_workspace_is_404(harness, three_years):
    response = harness.client.post(
        "/api/workspaces/nope/fit-history",
        files=[("files", (p.name, p.read_bytes(), "text/csv")) for p in three_years],
    )
    assert response.status_code == 404


def test_path_like_history_id_is_404(harness):
    response = harness.client.get(harness.url("/fit-history/..%2F..%2Fetc"))
    assert response.status_code == 404


def _history_root(harness) -> Path:
    return harness.storage.workspaces_root / harness.workspace_id / "fit_history"


@pytest.fixture
def upload_tmp(tmp_path, monkeypatch) -> Path:
    from planalign_api.services import upload_stream

    root = tmp_path / "upload_tmp"
    root.mkdir()
    monkeypatch.setattr(upload_stream.tempfile, "tempdir", str(root))
    return root


def test_uploads_stream_to_disk_and_leave_no_temp_files(
    harness, three_years, upload_tmp, monkeypatch
):
    from planalign_api.routers import param_fits
    from planalign_api.services.param_fit import ParamFitService

    streamed: list[Path] = []
    real_stream = param_fits.stream_upload_to_tempfile
    real_create = ParamFitService.create_history

    async def stream_spy(*args, **kwargs):
        path, size = await real_stream(*args, **kwargs)
        streamed.append(path)
        return path, size

    def create_spy(self, workspace_id, files):
        assert [upload.path for upload in files] == streamed
        assert all(upload.path.is_file() for upload in files)
        return real_create(self, workspace_id, files)

    monkeypatch.setattr(param_fits, "stream_upload_to_tempfile", stream_spy)
    monkeypatch.setattr(ParamFitService, "create_history", create_spy)
    root = _history_root(harness)
    root.mkdir(parents=True, exist_ok=True)
    leftover = root / "_temp_upload_old.csv"
    leftover.write_bytes(b"interrupted upload")
    os.utime(leftover, (time.time() - 7200, time.time() - 7200))

    response = harness.upload(three_years)

    assert response.status_code == 201, response.text
    assert [path.parent for path in streamed] == [root] * 3
    assert not any(path.exists() for path in streamed)
    assert not leftover.exists()
    assert list(upload_tmp.iterdir()) == []


class _UnsizedUpload:
    """An upload with no declared size, read in small pieces."""

    def __init__(self, path: Path) -> None:
        self.filename = path.name
        self.size = None
        self._content = path.read_bytes()
        self._position = 0

    async def read(self, size: int = -1) -> bytes:
        chunk = self._content[self._position : self._position + size]
        self._position += len(chunk)
        return chunk


def test_oversize_upload_is_413_while_streaming_and_leaves_no_temp_files(
    harness, three_years, upload_tmp, monkeypatch
):
    import asyncio

    from fastapi import HTTPException

    from planalign_api.routers import param_fits
    from planalign_api.services import upload_stream

    ordered = sorted(three_years, key=lambda p: p.stat().st_size)
    assert ordered[0].stat().st_size < ordered[-1].stat().st_size
    monkeypatch.setattr(param_fits, "MAX_UPLOAD_SIZE", ordered[0].stat().st_size)
    monkeypatch.setattr(upload_stream, "UPLOAD_CHUNK_BYTES", 64)
    streamed: list[Path] = []
    real_stream = param_fits.stream_upload_to_tempfile

    async def stream_spy(*args, **kwargs):
        path, size = await real_stream(*args, **kwargs)
        streamed.append(path)
        return path, size

    monkeypatch.setattr(param_fits, "stream_upload_to_tempfile", stream_spy)
    uploads = [_UnsizedUpload(path) for path in ordered]

    with pytest.raises(HTTPException) as error:
        asyncio.run(
            param_fits.upload_fit_history(
                harness.workspace_id,
                files=uploads,  # type: ignore[arg-type]
                service=harness.service(),
            )
        )

    assert error.value.status_code == 413
    assert "Each file must be at most" in str(error.value.detail)
    assert uploads[-1]._position < ordered[-1].stat().st_size
    assert [path.parent for path in streamed] == [_history_root(harness)]
    assert list(_history_root(harness).glob("_temp_upload*")) == []
    assert list(upload_tmp.iterdir()) == []
