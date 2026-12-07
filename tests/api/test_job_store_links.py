"""Job stores and imported files are never cleaned up through a linked folder."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from planalign_api.models.ensemble_job import (
    EnsembleEstimate,
    EnsembleJob,
    EnsembleProgress,
)
from planalign_api.models.imports import ParquetFile
from planalign_api.models.param_fit import JobInputs, ParamFitJob, ParamFitRequest
from planalign_api.models.workspace import WorkspaceCreate
from planalign_api.services.calibration_jobs import JobRunner, JobStore as CalStore
from planalign_api.services.calibration_process import ProcessRegistry
from planalign_api.services.ensemble_jobs.service import fail_interrupted_ensembles
from planalign_api.services.ensemble_jobs.store import EnsembleJobStore
from planalign_api.services.import_service import (
    ImportService,
    resolve_workspace_parquet_path,
)
from planalign_api.services.param_fit.history import RECORD_FILENAME, HistoryStore
from planalign_api.services.param_fit.jobs import JobStore as FitStore
from planalign_api.services.param_fit.service import ParamFitService
from planalign_api.services.path_guard import ProtectedPathError
from planalign_api.storage.workspace_storage import WorkspaceStorage

pytestmark = pytest.mark.fast

WS = "ws1"
NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)
FIT_ID = "fit_0123456789ab"
ENS_ID = "ens_0123456789ab"


def _link(link: Path, target: Path) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        link.symlink_to(target, target_is_directory=True)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlinks unavailable here: {exc}")


def _place(workspace: Path, outside: Path, relative: str, linked: str) -> Path:
    """Put ``relative`` under ``outside`` and link it in at the ``linked`` level.

    ``linked`` is how many leading parts of ``relative`` the link stands for.
    Returns the real folder for ``relative``.
    """
    parts = Path(relative).parts
    depth = {"root": 1, "job": len(parts)}[linked]
    real = outside.joinpath(*parts)
    real.mkdir(parents=True, exist_ok=True)
    _link(workspace.joinpath(*parts[:depth]), outside.joinpath(*parts[:depth]))
    return real


def _fit(status: str) -> ParamFitJob:
    return ParamFitJob(
        job_id=FIT_ID,
        workspace_id=WS,
        mode="fit",
        status=status,  # type: ignore[arg-type]
        created_at=NOW,
        request=ParamFitRequest(history_id="hist_x", base_scenario_id="s"),
        inputs=JobInputs(
            history_id="hist_x",
            source_digest="d",
            snapshots=[],
            base_scenario_id="s",
            base_scenario_name="Baseline",
            base_scenario_fingerprint="f",
        ),
    )


def _ensemble(workspace_id: str, status: str) -> EnsembleJob:
    return EnsembleJob(
        job_id=ENS_ID,
        workspace_id=workspace_id,
        scenario_id="s",
        scenario_name="Baseline",
        status=status,  # type: ignore[arg-type]
        seed_count=2,
        seeds=[1, 2],
        start_year=2026,
        end_year=2027,
        estimate=EnsembleEstimate(
            seed_count=2,
            seeds=[1, 2],
            start_year=2026,
            end_year=2027,
            run_count=2,
            seconds_per_run=1.0,
            estimated_seconds=2.0,
            time_basis="default",
            estimated_disk_mib=1.0,
        ),
        created_at=NOW,
        progress=EnsembleProgress(seeds_total=2),
    )


def _job_folder(job_dir: Path, record: str, *children: str) -> None:
    (job_dir / "job.json").write_text(record, encoding="utf-8")
    for child in children:
        (job_dir / child).mkdir()
        (job_dir / child / "keep.txt").write_text("keep")


# -- parameter fits ------------------------------------------------------------


@pytest.mark.parametrize("linked", ["root", "job"])
def test_fit_jobs_are_not_cleaned_through_a_linked_folder(
    tmp_path: Path, linked: str
) -> None:
    root, outside = tmp_path / "workspaces", tmp_path / "outside"
    (root / WS).mkdir(parents=True)
    job_dir = _place(root / WS, outside, f"param_fits/{FIT_ID}", linked)
    _job_folder(job_dir, _fit("completed").model_dump_json(), "pack", "work", "inputs")
    (job_dir / "process.json").write_text('{"pid": 1}')
    store = FitStore(root)

    store.remove_artifacts(WS, FIT_ID)
    store.remove_scratch(WS, FIT_ID)
    store.remove_work(WS, FIT_ID)
    store.clear_process(WS, FIT_ID)
    assert store.prune_finished(WS, max_jobs=0) == []
    assert store.list_jobs(WS) == []
    assert store.load(WS, FIT_ID) is None

    for name in ("pack", "work", "inputs"):
        assert (job_dir / name / "keep.txt").is_file()
    assert (job_dir / "process.json").is_file()


@pytest.mark.parametrize("linked", ["root", "job"])
def test_reading_fit_jobs_does_not_reconcile_a_linked_job(
    tmp_path: Path, linked: str
) -> None:
    storage = WorkspaceStorage(tmp_path / "workspaces")
    workspace = storage.create_workspace(WorkspaceCreate(name="W"), {})
    root = storage.workspaces_root / workspace.id
    job_dir = _place(root, tmp_path / "outside", f"param_fits/{FIT_ID}", linked)
    _job_folder(job_dir, _fit("running").model_dump_json(), "pack", "work")

    assert ParamFitService(storage).list_jobs(workspace.id) == []

    assert json.loads((job_dir / "job.json").read_text())["status"] == "running"
    assert (job_dir / "work" / "keep.txt").is_file()


@pytest.mark.parametrize("linked", ["root", "job"])
def test_fit_history_is_not_deleted_through_a_linked_folder(
    tmp_path: Path, linked: str
) -> None:
    root, outside = tmp_path / "workspaces", tmp_path / "outside"
    (root / WS).mkdir(parents=True)
    set_dir = _place(root / WS, outside, "fit_history/hist_0123456789ab", linked)
    record = set_dir / RECORD_FILENAME
    record.write_text(json.dumps({"created_at": NOW.isoformat()}))
    store = HistoryStore(root)

    assert store.delete(WS, "hist_0123456789ab") is False
    assert store.list_sets(WS) == []
    assert record.is_file()


# -- ensembles -----------------------------------------------------------------


@pytest.mark.parametrize("linked", ["root", "job"])
def test_ensemble_work_is_not_removed_through_a_linked_folder(
    tmp_path: Path, linked: str
) -> None:
    storage = WorkspaceStorage(tmp_path / "workspaces")
    workspace = storage.create_workspace(WorkspaceCreate(name="W"), {})
    root = storage.workspaces_root / workspace.id
    job_dir = _place(root, tmp_path / "outside", f"ensembles/{ENS_ID}", linked)
    record = _ensemble(workspace.id, "running").model_dump_json()
    _job_folder(job_dir, record, "work")
    store = EnsembleJobStore(storage.workspaces_root)

    store.remove_work(workspace.id, ENS_ID)
    store.remove_job(workspace.id, ENS_ID)
    assert fail_interrupted_ensembles(storage) == 0
    assert store.list_jobs(workspace.id) == []

    assert (job_dir / "work" / "keep.txt").is_file()
    assert json.loads((job_dir / "job.json").read_text())["status"] == "running"


# -- calibration ---------------------------------------------------------------


def _calibration_job(job_dir: Path, run_id: str, status: str) -> None:
    job_dir.mkdir(parents=True)
    record = {
        "run_id": run_id,
        "kind": "run",
        "status": status,
        "created_at": NOW.replace(tzinfo=None).isoformat(),
    }
    (job_dir / "job.json").write_text(json.dumps(record))


@pytest.mark.parametrize("linked", ["root", "job"])
def test_calibration_jobs_are_not_pruned_or_recovered_through_a_link(
    tmp_path: Path, linked: str
) -> None:
    root, outside = tmp_path / "workspaces", tmp_path / "outside"
    root.mkdir()
    jobs = outside / "calibration_jobs"
    for index in range(25):
        _calibration_job(jobs / f"cal_{index:012d}", f"cal_{index:012d}", "completed")
    _calibration_job(jobs / "cal_running00000", "cal_running00000", "running")
    if linked == "root":
        _link(root / "calibration_jobs", jobs)
    else:
        (root / "calibration_jobs").mkdir()
        for job_dir in jobs.iterdir():
            _link(root / "calibration_jobs" / job_dir.name, job_dir)
    store = CalStore(root)

    assert store.list_jobs() == []
    store.prune_finished(set())
    JobRunner(store, ProcessRegistry()).recover()

    assert len(list(jobs.iterdir())) == 26
    running = json.loads((jobs / "cal_running00000" / "job.json").read_text())
    assert running["status"] == "running"


# -- imported files ------------------------------------------------------------


def _parquet_record(workspace: Path, path: Path) -> ParquetFile:
    return ParquetFile(
        workspace_id=workspace.name,
        import_id="imp1",
        filename=path.name,
        storage_path=str(path),
        original_filename="census.csv",
    )


def test_imported_file_is_not_deleted_through_a_linked_data_folder(
    tmp_path: Path,
) -> None:
    root, outside = tmp_path / "workspaces", tmp_path / "outside"
    workspace = root / WS
    workspace.mkdir(parents=True)
    imports = outside / "data" / "imports"
    imports.mkdir(parents=True)
    census = imports / "census.parquet"
    census.write_bytes(b"PAR1")
    record = _parquet_record(workspace, workspace / "data/imports/census.parquet")
    (imports / "index.json").write_text(
        json.dumps([json.loads(record.model_dump_json())])
    )
    _link(workspace / "data", outside / "data")

    assert resolve_workspace_parquet_path(workspace, record, must_exist=False) is None
    with pytest.raises(ProtectedPathError):
        ImportService(root).delete_parquet_file(WS, record.file_id)
    assert census.is_file()


def test_import_session_is_not_read_or_cleaned_through_a_linked_folder(
    tmp_path: Path,
) -> None:
    root, outside = tmp_path / "workspaces", tmp_path / "outside"
    (root / WS).mkdir(parents=True)
    session = outside / "imports" / "imp1"
    session.mkdir(parents=True)
    (session / "source.parquet").write_bytes(b"PAR1")
    _link(root / WS / "imports", outside / "imports")

    with pytest.raises(ProtectedPathError):
        ImportService(root).generate_parquet("imp1", WS)
    assert (session / "source.parquet").is_file()
