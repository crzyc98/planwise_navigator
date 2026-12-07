"""Bulk-export expiry, locking and DELETE (#1350)."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace

import pytest

import planalign_api.config as api_config
import planalign_api.main as api_main
import planalign_api.routers.workspaces as workspaces_router
from planalign_api.models.export import ExportResult, ExportStatus
from planalign_api.services import bulk_export_store as store_module
from planalign_api.services.bulk_export_store import (
    BULK_EXPORT_DIR_PREFIX,
    BULK_EXPORT_MAX_AGE_SECONDS,
    BulkExportBusyError,
    BulkExportStore,
    DeleteOutcome,
)
from planalign_api.services.export_service import ExportService
from planalign_api.storage.workspace_storage import WorkspaceStorage

pytestmark = [pytest.mark.fast]

_ORIGIN = {"Origin": "http://localhost:5173"}


class _Clock:
    def __init__(self) -> None:
        self.now = datetime.now(timezone.utc)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


@pytest.fixture
def private_tmp(tmp_path: Path, monkeypatch) -> Path:
    root = tmp_path / "tmp_bulk"
    root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(root))
    return root


def _finished_export(
    store: BulkExportStore,
    operation_id: str,
    *,
    with_archive: bool = True,
    max_retained_bytes: int | None = None,
) -> Path:
    store.start(operation_id, 1)
    export_dir = store.begin(operation_id)
    archive = export_dir / f"{operation_id}.7z" if with_archive else None
    if archive is not None:
        archive.write_bytes(b"7z-data")
    status = ExportStatus.SUCCESS if with_archive else ExportStatus.FAILED
    result = ExportResult(workspace_id="ws", workspace_name="WS", status=status)
    store.add_result(operation_id, result, archive)
    store.finish(operation_id, with_archive, max_retained_bytes=max_retained_bytes)
    return export_dir


def test_expiry_starts_when_the_export_finishes(private_tmp) -> None:
    clock = _Clock()
    store = BulkExportStore(clock=clock)
    store.start("op", 1)
    export_dir = store.begin("op")

    clock.advance(BULK_EXPORT_MAX_AGE_SECONDS * 2)  # a long-running export
    store.prune()
    assert store.status("op") is not None
    assert store.delete("op") == DeleteOutcome.RUNNING

    archive = export_dir / "ws.7z"
    archive.write_bytes(b"7z")
    store.add_result(
        "op",
        ExportResult(
            workspace_id="ws", workspace_name="WS", status=ExportStatus.SUCCESS
        ),
        archive,
    )
    store.finish("op", True)
    clock.advance(BULK_EXPORT_MAX_AGE_SECONDS - 1)
    assert store.status("op") is not None

    clock.advance(2)
    assert store.status("op") is None
    assert not export_dir.exists()


def test_pending_exports_are_neither_pruned_nor_deleted(private_tmp) -> None:
    clock = _Clock()
    store = BulkExportStore(clock=clock)
    store.start("pending", 1)

    clock.advance(BULK_EXPORT_MAX_AGE_SECONDS * 2)

    assert store.status("pending") is not None
    assert store.delete("pending") == DeleteOutcome.RUNNING
    assert store.delete("missing") == DeleteOutcome.NOT_FOUND


def test_cap_holds_on_completion_and_ties_go_by_insertion(
    private_tmp, monkeypatch
) -> None:
    monkeypatch.setattr(store_module, "BULK_EXPORT_MAX_RETAINED", 2)
    store = BulkExportStore(clock=_Clock())  # every export finishes "at once"

    dirs = [_finished_export(store, f"op{index}") for index in range(3)]

    assert not dirs[0].exists()
    assert set(store._exports) == {"op1", "op2"}


def test_failed_exports_without_archives_do_not_evict_good_ones(
    private_tmp, monkeypatch
) -> None:
    monkeypatch.setattr(store_module, "BULK_EXPORT_MAX_RETAINED", 2)
    store = BulkExportStore(clock=_Clock())

    good = [_finished_export(store, f"good{index}") for index in range(2)]
    for index in range(5):
        _finished_export(store, f"failed{index}", with_archive=False)

    assert all(directory.exists() for directory in good)
    assert store.status("good0") is not None
    assert store.status("failed4") is not None


def test_start_refuses_past_the_running_cap(private_tmp) -> None:
    store = BulkExportStore()
    store.start("first", 1, max_running=1)

    with pytest.raises(BulkExportBusyError, match="Too many bulk exports"):
        store.start("second", 1, max_running=1)

    store.begin("first")
    store.finish("first", False)
    assert store.start("second", 1, max_running=1).operation_id == "second"


def test_byte_cap_removes_oldest_finished_exports(private_tmp) -> None:
    store = BulkExportStore(clock=_Clock())
    archive_bytes = len(b"7z-data")

    dirs = [
        _finished_export(store, f"op{index}", max_retained_bytes=2 * archive_bytes)
        for index in range(3)
    ]

    assert not dirs[0].exists()
    assert set(store._exports) == {"op1", "op2"}


def test_byte_cap_keeps_the_newest_export_even_when_larger(private_tmp) -> None:
    store = BulkExportStore(clock=_Clock())
    old = _finished_export(store, "old", max_retained_bytes=1)
    new = _finished_export(store, "new", max_retained_bytes=1)

    assert not old.exists()
    assert new.exists()
    assert set(store._exports) == {"new"}


def test_open_archive_survives_delete_and_missing_files_are_none(
    private_tmp,
) -> None:
    store = BulkExportStore()
    export_dir = _finished_export(store, "op")

    opened = store.open_archive("op", "ws")
    assert opened is not None
    handle, filename = opened
    assert store.delete("op") == DeleteOutcome.DELETED
    with handle:
        assert handle.read() == b"7z-data"
    assert filename == "op.7z"
    assert not export_dir.exists()
    assert store.open_archive("op", "ws") is None

    other_dir = _finished_export(store, "gone")
    (other_dir / "gone.7z").unlink()
    assert store.open_archive("gone", "ws") is None


def _old_orphan(root: Path, name: str = "orphan") -> Path:
    orphan = root / f"{BULK_EXPORT_DIR_PREFIX}{name}"
    orphan.mkdir()
    old = orphan.stat().st_mtime - BULK_EXPORT_MAX_AGE_SECONDS - 60
    os.utime(orphan, (old, old))
    return orphan


def test_orphans_are_removed_without_any_export_service(
    private_tmp, monkeypatch
) -> None:
    monkeypatch.setattr(workspaces_router, "_export_services", {})
    orphan = _old_orphan(private_tmp)
    fresh = private_tmp / f"{BULK_EXPORT_DIR_PREFIX}fresh"
    fresh.mkdir()

    workspaces_router.prune_bulk_exports()

    assert not orphan.exists()
    assert fresh.exists()


def test_startup_removes_orphans(client_factory, private_tmp) -> None:
    orphan = _old_orphan(private_tmp)

    with client_factory(None):
        assert not orphan.exists()


def test_orphan_cleanup_never_removes_another_stores_directory(
    private_tmp,
) -> None:
    running = BulkExportStore()
    running.start("op", 1)
    running_dir = running.begin("op")
    old = running_dir.stat().st_mtime - BULK_EXPORT_MAX_AGE_SECONDS - 60
    os.utime(running_dir, (old, old))

    BulkExportStore().prune()
    store_module.remove_orphan_export_dirs()

    assert running_dir.exists()
    running.clear()
    assert running_dir not in store_module._live_dirs


def test_finish_after_clear_returns_none(private_tmp) -> None:
    store = BulkExportStore()
    store.start("op", 1)
    export_dir = store.begin("op")

    store.clear()

    assert store.finish("op", True) is None
    assert not export_dir.exists()


def test_clear_removes_everything(private_tmp) -> None:
    store = BulkExportStore()
    dirs = [_finished_export(store, f"op{index}") for index in range(3)]

    store.clear()

    assert not any(directory.exists() for directory in dirs)
    assert not store._exports


# ==================== Through the API ====================


def _workspace(client, name: str) -> str:
    response = client.post("/api/workspaces", json={"name": name})
    assert response.status_code == 201
    return response.json()["id"]


def test_download_races_delete_without_500(client_factory, private_tmp) -> None:
    client = client_factory(None)
    workspace_id = _workspace(client, "Race")
    started = client.post(
        "/api/workspaces/bulk-export", json={"workspace_ids": [workspace_id]}
    )
    op_id = started.json()["operation_id"]
    url = f"/api/workspaces/bulk-export/{op_id}/download/{workspace_id}"

    def download(_: int) -> int:
        return client.get(url).status_code

    with ThreadPoolExecutor(max_workers=8) as pool:
        downloads = pool.map(download, range(24))
        deleted = client.delete(f"/api/workspaces/bulk-export/{op_id}", headers=_ORIGIN)
        codes = set(downloads)

    assert deleted.status_code == 204
    assert codes <= {200, 404}
    assert client.get(url).status_code == 404


def test_download_headers_name_the_archive(client_factory, private_tmp) -> None:
    client = client_factory(None)
    workspace_id = _workspace(client, "Headers")
    op_id = client.post(
        "/api/workspaces/bulk-export", json={"workspace_ids": [workspace_id]}
    ).json()["operation_id"]

    response = client.get(
        f"/api/workspaces/bulk-export/{op_id}/download/{workspace_id}"
    )

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/x-7z-compressed"
    assert response.headers["content-disposition"].startswith("attachment; filename")
    assert int(response.headers["content-length"]) == len(response.content)


def test_delete_running_export_is_409(client_factory, private_tmp) -> None:
    client = client_factory(None)
    assert client.get("/api/workspaces/bulk-export/none").status_code == 404
    root = api_config.settings.workspaces_root.resolve()
    service = workspaces_router._export_services[root]
    pending = service.start_bulk_export(["ws"])

    response = client.delete(
        f"/api/workspaces/bulk-export/{pending.operation_id}", headers=_ORIGIN
    )

    assert response.status_code == 409
    assert (
        client.delete("/api/workspaces/bulk-export/missing", headers=_ORIGIN)
    ).status_code == 404


def test_bulk_export_past_the_running_cap_is_429(client_factory, private_tmp) -> None:
    client = client_factory(None)
    workspace_id = _workspace(client, "Busy")
    api_config.settings.max_concurrent_bulk_exports = 1
    assert client.get("/api/workspaces/bulk-export/none").status_code == 404
    root = api_config.settings.workspaces_root.resolve()
    service = workspaces_router._export_services[root]
    pending = service.start_bulk_export([workspace_id])

    response = client.post(
        "/api/workspaces/bulk-export", json={"workspace_ids": [workspace_id]}
    )

    assert response.status_code == 429
    assert "Too many bulk exports" in response.json()["detail"]
    service.bulk_exports.begin(pending.operation_id)
    service.bulk_exports.finish(pending.operation_id, False)
    retried = client.post(
        "/api/workspaces/bulk-export", json={"workspace_ids": [workspace_id]}
    )
    assert retried.status_code == 200


def test_periodic_pruning_runs_without_requests(monkeypatch) -> None:
    calls: list[int] = []

    def fake_prune() -> None:
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("pruning keeps going after an error")

    monkeypatch.setattr(workspaces_router, "prune_bulk_exports", fake_prune)

    async def scenario() -> None:
        task = asyncio.create_task(api_main._prune_bulk_exports_periodically(0))
        while len(calls) < 3:
            await asyncio.sleep(0)
        task.cancel()
        await asyncio.wait({task})

    asyncio.run(scenario())

    assert len(calls) >= 3


def test_shutdown_removes_bulk_export_archives(client_factory, private_tmp) -> None:
    client = client_factory(None)
    with client:
        workspace_id = _workspace(client, "Shutdown")
        started = client.post(
            "/api/workspaces/bulk-export", json={"workspace_ids": [workspace_id]}
        )
        assert started.status_code == 200
        assert list(private_tmp.glob(f"{BULK_EXPORT_DIR_PREFIX}*"))

    assert not list(private_tmp.glob(f"{BULK_EXPORT_DIR_PREFIX}*"))


def test_service_prunes_expired_exports(private_tmp, tmp_path) -> None:
    storage = WorkspaceStorage(tmp_path / "workspaces")
    workspace = storage.create_workspace(
        SimpleNamespace(name="Expiry", description="", base_config={}),  # type: ignore[arg-type]
        {},
    )
    clock = _Clock()
    service = ExportService(storage)
    service.bulk_exports = BulkExportStore(clock=clock)
    started = service.start_bulk_export([workspace.id])
    service.execute_bulk_export(started.operation_id, [workspace.id])

    clock.advance(BULK_EXPORT_MAX_AGE_SECONDS + 1)
    service.prune_stale_bulk_exports()

    assert service.get_bulk_export_status(started.operation_id) is None
    assert not list(private_tmp.glob(f"{BULK_EXPORT_DIR_PREFIX}*"))


def _one_slot_service(tmp_path: Path) -> tuple[ExportService, str]:
    storage = WorkspaceStorage(tmp_path / "workspaces")
    workspace = storage.create_workspace(
        SimpleNamespace(name="Slots", description="", base_config={}),  # type: ignore[arg-type]
        {},
    )
    settings = api_config.APISettings(
        workspaces_root=tmp_path / "workspaces", max_concurrent_bulk_exports=1
    )
    return ExportService(storage, settings), workspace.id


def test_failure_before_the_directory_exists_frees_the_slot(
    private_tmp, tmp_path, monkeypatch
) -> None:
    service, workspace_id = _one_slot_service(tmp_path)

    def no_space() -> Path:
        raise OSError("No space left on device")

    monkeypatch.setattr(store_module, "_new_export_dir", no_space)
    started = service.start_bulk_export([workspace_id])
    with pytest.raises(OSError):
        service.execute_bulk_export(started.operation_id, [workspace_id])

    status = service.get_bulk_export_status(started.operation_id)
    assert status is not None and status.status.value == "failed"
    assert service.start_bulk_export([workspace_id]).status.value == "pending"


def test_failure_while_recording_a_result_frees_the_slot(
    private_tmp, tmp_path, monkeypatch
) -> None:
    service, workspace_id = _one_slot_service(tmp_path)

    def broken(*_args: object) -> None:
        raise RuntimeError("recording failed")

    monkeypatch.setattr(service.bulk_exports, "add_result", broken)
    started = service.start_bulk_export([workspace_id])
    with pytest.raises(RuntimeError):
        service.execute_bulk_export(started.operation_id, [workspace_id])

    assert not list(private_tmp.glob(f"{BULK_EXPORT_DIR_PREFIX}*"))
    assert service.start_bulk_export([workspace_id]).status.value == "pending"


def test_missing_archive_is_recorded_without_a_download(private_tmp) -> None:
    store = BulkExportStore()
    store.start("op", 1)
    export_dir = store.begin("op")
    result = ExportResult(
        workspace_id="ws", workspace_name="WS", status=ExportStatus.SUCCESS
    )

    store.add_result("op", result, export_dir / "never-written.7z")

    assert store.open_archive("op", "ws") is None
    assert store._exports["op"].archive_bytes == 0
