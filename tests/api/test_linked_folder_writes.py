"""Cost ranges, suggestions, calibration, uploads, roll-forward and new
scenarios handle a linked workspace folder without working through it."""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import duckdb
import pytest

from planalign_api.models.census_rollforward import RollForwardJob
from planalign_api.models.imports import DetectedColumn
from planalign_api.models.scenario import ScenarioCreate
from planalign_api.models.workspace import WorkspaceCreate
from planalign_api.routers.imports import get_suggestions
from planalign_api.services import census_rollforward_jobs
from planalign_api.services.calibration_jobs import JobRunner, JobStore as CalStore
from planalign_api.services.calibration_process import ProcessRegistry
from planalign_api.services.ensemble_jobs.service import EnsembleJobService
from planalign_api.services.file_service import FileService
from planalign_api.services.import_service import ImportService
from planalign_api.services.path_guard import ProtectedPathError
from planalign_api.services.upload_stream import UPLOAD_TEMP_PREFIX
from planalign_api.storage.workspace_storage import WorkspaceStorage

pytestmark = pytest.mark.fast


def _link(link: Path, target: Path) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        link.symlink_to(target, target_is_directory=True)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlinks unavailable here: {exc}")


def _workspace(
    tmp_path: Path, config: dict[str, object] | None = None
) -> tuple[WorkspaceStorage, str, Path]:
    storage = WorkspaceStorage(tmp_path / "workspaces")
    workspace = storage.create_workspace(WorkspaceCreate(name="W"), config or {})
    return storage, workspace.id, storage.workspaces_root / workspace.id


def test_cost_ranges_with_a_linked_ensembles_folder_find_no_ensembles(
    tmp_path: Path,
) -> None:
    storage, ws, root = _workspace(tmp_path)
    scenario = storage.create_scenario(ws, ScenarioCreate(name="Base"))
    assert scenario is not None
    (tmp_path / "outside").mkdir()
    _link(root / "ensembles", tmp_path / "outside")

    ranges = EnsembleJobService(storage).cost_ranges(ws, [scenario.id], scenario.id)

    assert ranges.model_dump()  # answered, as for a workspace with no ensembles


def test_suggestions_with_a_linked_templates_folder_use_no_templates(
    tmp_path: Path,
) -> None:
    root = tmp_path / "workspaces"
    (root / "ws1").mkdir(parents=True)
    service = ImportService(root)
    session = service.create_session(
        workspace_id="ws1",
        original_filename="census.csv",
        source_format="csv",
        detected_columns=[DetectedColumn(name="A", inferred_type="string")],
        row_count=1,
        preview_rows=[{"A": "val"}],
    )
    source = root / "ws1" / "imports" / session.import_id / "source.parquet"
    with duckdb.connect() as connection:
        connection.execute(f"COPY (SELECT 'val' AS A) TO '{source}' (FORMAT PARQUET)")
    (tmp_path / "outside").mkdir()
    _link(root / "ws1" / "templates" / "imports", tmp_path / "outside")

    response = get_suggestions("ws1", session.import_id, service)

    assert [s.input_column for s in response.suggestions] == ["A"]


def test_calibration_job_folder_replaced_by_a_link_is_skipped(tmp_path: Path) -> None:
    store = CalStore(tmp_path / "workspaces")
    job = store.create("run")
    job_dir = store.job_dir(job.run_id)
    (job_dir / "process.json").write_text('{"pid": 12345}')
    outside = tmp_path / "outside"
    job_dir.rename(outside)
    _link(job_dir, outside)

    assert store.recorded_process(job.run_id) is None
    JobRunner(store, ProcessRegistry())._finish(job)

    assert (outside / "process.json").is_file()


def test_upload_folder_refuses_a_linked_data_folder(tmp_path: Path) -> None:
    root = tmp_path / "workspaces"
    (root / "ws1").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    stale = outside / f"{UPLOAD_TEMP_PREFIX}old.csv"
    stale.write_text("x")
    old = time.time() - 7 * 86400
    os.utime(stale, (old, old))
    _link(root / "ws1" / "data", outside)

    with pytest.raises(ProtectedPathError):
        FileService(root).upload_directory("ws1")
    assert stale.is_file()


def test_roll_forward_refuses_a_linked_work_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage, ws, root = _workspace(
        tmp_path, {"setup": {"census_parquet_path": "data/census.parquet"}}
    )
    (root / "data").mkdir(exist_ok=True)
    (root / "data" / "census.parquet").write_bytes(b"PAR1")
    job = RollForwardJob(
        id=uuid.uuid4().hex,
        workspace_id=ws,
        bridge_year=2025,
        status="queued",
        submitted_at=datetime.now(timezone.utc),
    )
    outside = tmp_path / "outside"
    (outside / job.id).mkdir(parents=True)
    (outside / job.id / "keep.txt").write_text("keep")
    _link(root / "census_rollforward", outside)

    async def no_cli(*_: object) -> None:
        raise RuntimeError("the CLI is not run in this test")

    monkeypatch.setattr(census_rollforward_jobs, "run_cli", no_cli)
    with pytest.raises(ProtectedPathError):
        asyncio.run(census_rollforward_jobs._roll_forward(storage, job))
    assert (outside / job.id / "keep.txt").is_file()


def test_new_scenario_refuses_a_linked_scenarios_folder(tmp_path: Path) -> None:
    storage, ws, root = _workspace(tmp_path)
    (root / "scenarios").rmdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    _link(root / "scenarios", outside)

    with pytest.raises(ProtectedPathError):
        storage.create_scenario(ws, ScenarioCreate(name="Base"))
    assert list(outside.iterdir()) == []
