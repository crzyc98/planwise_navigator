"""Job records and workspace files that arrive by import or sync are not trusted.

Stores only act on records stored under their own folder, cleanup only
removes scratch the API created, orphan termination matches exactly, and an
imported workspace carries results but no runtime state.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import psutil
import py7zr
import pytest

from planalign_api.models.ensemble_job import (
    EnsembleEstimate,
    EnsembleJob,
    EnsembleOutput,
    EnsembleProgress,
)
from planalign_api.models.export import ConflictResolution, ImportStatus
from planalign_api.models.param_fit import JobInputs, ParamFitJob, ParamFitRequest
from planalign_api.models.workspace import WorkspaceCreate
from planalign_api.services import calibration_process, calibration_temp
from planalign_api.services.calibration_jobs import JobRunner, JobStore as CalStore
from planalign_api.services.calibration_process import ProcessRegistry
from planalign_api.services.ensemble_jobs.cost_ranges import load_seed_costs
from planalign_api.services.ensemble_jobs.store import EnsembleJobStore
from planalign_api.services.export_service import MANIFEST_VERSION, ExportService
from planalign_api.services.param_fit import runner as fit_runner
from planalign_api.services.param_fit.history import HistoryStore
from planalign_api.services.param_fit.jobs import JobStore as FitStore
from planalign_api.services.path_guard import PathGuardError, ProtectedPathError
from planalign_api.storage.workspace_storage import WorkspaceStorage
from planalign_orchestrator.calibration_worker import atomic_write_json

pytestmark = [pytest.mark.fast]

WS = "ws-1"
NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _fit(job_id: str, workspace_id: str = WS, status: str = "completed"):
    return ParamFitJob(
        job_id=job_id,
        workspace_id=workspace_id,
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


def _ensemble(job_id: str, workspace_id: str = WS, status: str = "completed"):
    estimate = EnsembleEstimate(
        seed_count=2,
        seeds=[1, 2],
        start_year=2026,
        end_year=2027,
        run_count=2,
        seconds_per_run=1.0,
        estimated_seconds=2.0,
        time_basis="default",
        estimated_disk_mib=1.0,
    )
    return EnsembleJob(
        job_id=job_id,
        workspace_id=workspace_id,
        scenario_id="s",
        scenario_name="Baseline",
        status=status,  # type: ignore[arg-type]
        seed_count=2,
        seeds=[1, 2],
        start_year=2026,
        end_year=2027,
        estimate=estimate,
        created_at=NOW,
        progress=EnsembleProgress(seeds_total=2),
    )


def _plant(job_dir: Path, record: ParamFitJob | EnsembleJob) -> None:
    """Write ``record`` into ``job_dir`` as an archive or sync pull would."""
    job_dir.mkdir(parents=True, exist_ok=True)
    (job_dir / "job.json").write_text(record.model_dump_json(), encoding="utf-8")


# -- stores ------------------------------------------------------------------


@pytest.mark.parametrize("bad", ["/abs", "..", "a/b", "../x", "", ".hidden"])
def test_stores_refuse_path_like_ids(tmp_path: Path, bad: str) -> None:
    with pytest.raises(PathGuardError):
        FitStore(tmp_path).job_dir(WS, bad)
    with pytest.raises(PathGuardError):
        FitStore(tmp_path).job_dir(bad, "fit_a")
    with pytest.raises(PathGuardError):
        EnsembleJobStore(tmp_path).job_dir(WS, bad)
    with pytest.raises(PathGuardError):
        EnsembleJobStore(tmp_path).jobs_root(bad)


@pytest.mark.parametrize("stored_id", ["fit_other", "/tmp/victim", "../../victim"])
def test_fit_store_ignores_a_record_for_another_job(
    tmp_path: Path, stored_id: str
) -> None:
    store = FitStore(tmp_path)
    _plant(store.jobs_root(WS) / "fit_a", _fit(stored_id))

    assert store.load(WS, "fit_a") is None
    assert store.list_jobs(WS) == []


def test_fit_store_reads_a_record_from_another_workspace_as_its_own(
    tmp_path: Path,
) -> None:
    """Workspaces imported by earlier releases kept the source workspace id."""
    store = FitStore(tmp_path)
    _plant(store.jobs_root(WS) / "fit_a", _fit("fit_a", workspace_id="ws-2"))

    job = store.load(WS, "fit_a")

    assert job is not None and job.workspace_id == WS
    assert [job.job_id for job in store.list_jobs(WS)] == ["fit_a"]


@pytest.mark.parametrize("entry", ["_stray", "x" * 129, "fit-a.json"])
def test_fit_store_lists_past_odd_entries(tmp_path: Path, entry: str) -> None:
    store = FitStore(tmp_path)
    store.save(_fit("fit_a"))
    (store.jobs_root(WS) / entry).mkdir()

    assert [job.job_id for job in store.list_jobs(WS)] == ["fit_a"]


@pytest.mark.parametrize("record", ['{"pid": true}', '{"pid": -1}', "[1]", "{"])
def test_fit_store_ignores_a_malformed_process_record(
    tmp_path: Path, record: str
) -> None:
    store = FitStore(tmp_path)
    store.save(_fit("fit_a"))
    (store.job_dir(WS, "fit_a") / "process.json").write_text(record)

    assert store.recorded_process(WS, "fit_a") is None


def test_prune_never_deletes_outside_the_jobs_root(tmp_path: Path) -> None:
    store = FitStore(tmp_path / "workspaces")
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "keep.txt").write_text("x")
    for name in ("fit_a", "fit_b"):
        _plant(store.jobs_root(WS) / name, _fit(str(victim)))
    store.save(_fit("fit_c"))

    assert store.prune_finished(WS, 0) == ["fit_c"]
    assert (victim / "keep.txt").exists()


def test_ensemble_store_ignores_a_record_for_another_job(tmp_path: Path) -> None:
    store = EnsembleJobStore(tmp_path)
    _plant(store.jobs_root(WS) / "ens_0123456789ab", _ensemble("ens_ba9876543210"))

    assert store.load(WS, "ens_0123456789ab") is None
    assert store.list_jobs(WS) == []


def test_ensemble_store_reads_its_own_folder_not_the_stored_paths(
    tmp_path: Path,
) -> None:
    store = EnsembleJobStore(tmp_path / "workspaces")
    output = EnsembleOutput(
        database_path=str(tmp_path / "elsewhere.duckdb"),
        ensemble_id="e",
        ensemble_scenario_id="s",
    )
    with_db, without_db = "ens_0123456789ab", "ens_ba9876543210"
    for job_id in (with_db, without_db):
        record = _ensemble(job_id, workspace_id="ws-2")
        _plant(store.job_dir(WS, job_id), record.model_copy(update={"output": output}))
    (store.job_dir(WS, with_db) / "ensemble.duckdb").write_bytes(b"db")

    kept = store.load(WS, with_db)
    empty = store.load(WS, without_db)

    assert kept is not None and kept.workspace_id == WS and kept.output is not None
    own = store.job_dir(WS, with_db).resolve() / "ensemble.duckdb"
    assert Path(kept.output.database_path) == own
    assert empty is not None and empty.output is None


def test_cost_ranges_never_open_a_database_outside_the_workspace(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "elsewhere" / "ensemble.duckdb"
    outside.parent.mkdir()
    outside.write_bytes(b"not read")
    job = _ensemble("ens_0123456789ab").model_copy(
        update={
            "output": EnsembleOutput(
                database_path=str(outside), ensemble_id="e", ensemble_scenario_id="s"
            )
        }
    )
    roots = [EnsembleJobStore(tmp_path / "workspaces").jobs_root(WS)]

    assert load_seed_costs(job, allowed_roots=roots) is None


# -- calibration cleanup -----------------------------------------------------


@pytest.fixture
def temp_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "tmp"
    root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(root))
    return root


def test_calibration_cleanup_skips_paths_outside_temp_scratch(
    tmp_path: Path, temp_root: Path
) -> None:
    precious = tmp_path / "workspaces" / "ws" / "simulation.duckdb"
    precious.parent.mkdir(parents=True)
    precious.write_bytes(b"db")
    lookalike = tmp_path / "planalign_calibration_1_2_x"
    lookalike.mkdir()
    (lookalike / "calibration.duckdb").write_bytes(b"db")

    calibration_temp.remove_calibration_scratch(precious)
    calibration_temp.remove_calibration_scratch(lookalike / "calibration.duckdb")
    calibration_temp.remove_calibration_scratch(temp_root / "other.duckdb")

    assert precious.exists()
    assert (lookalike / "calibration.duckdb").exists()


def test_calibration_cleanup_removes_owned_and_legacy_scratch(
    temp_root: Path,
) -> None:
    owned = calibration_temp.create_calibration_temp_dir()
    (owned / "calibration.duckdb").write_bytes(b"db")
    legacy = temp_root / "planalign_calibration_old.duckdb"
    legacy.write_bytes(b"db")
    Path(f"{legacy}.wal").write_bytes(b"wal")

    calibration_temp.remove_calibration_scratch(owned / "calibration.duckdb")
    calibration_temp.remove_calibration_scratch(legacy)

    assert owned.parent.resolve() == temp_root.resolve()
    assert not owned.exists()
    assert not legacy.exists() and not Path(f"{legacy}.wal").exists()


def test_calibration_recovery_ignores_cleanup_paths_it_did_not_create(
    tmp_path: Path, temp_root: Path
) -> None:
    store = CalStore(tmp_path / "workspaces")
    job = store.create("run")
    precious = tmp_path / "precious.duckdb"
    precious.write_bytes(b"db")
    atomic_write_json(
        store.job_dir(job.run_id) / "cleanup.json",
        {"config": str(tmp_path), "database": str(precious)},
    )

    JobRunner(store, ProcessRegistry()).recover()

    assert store.load(job.run_id).status == "failed"  # type: ignore[union-attr]
    assert precious.exists()


def test_calibration_store_ignores_a_record_for_another_job(tmp_path: Path) -> None:
    store = CalStore(tmp_path)
    job = store.create("run")
    other = store.create("run")
    record = store.job_dir(job.run_id) / "job.json"
    data = json.loads(record.read_text())
    data["run_id"] = other.run_id
    record.write_text(json.dumps(data))

    assert store.load(job.run_id) is None


# -- orphan termination --------------------------------------------------------


def _sleeper(*argv: str, marker: str | None = None) -> subprocess.Popen[bytes]:
    env = {k: v for k, v in os.environ.items() if k != fit_runner.JOB_ENV_MARKER}
    if marker is not None:
        env[fit_runner.JOB_ENV_MARKER] = marker
    process = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)", *argv],
        env=env,
        start_new_session=True,
    )
    # Wait for exec, so the environment read is the child's own.
    deadline = time.monotonic() + 10
    while "-c" not in psutil.Process(process.pid).cmdline():
        assert time.monotonic() < deadline
        time.sleep(0.01)
    return process


@pytest.mark.skipif(os.name != "posix", reason="process groups are POSIX-only")
def test_param_fit_orphan_match_is_exact() -> None:
    by_argv = _sleeper("fit_abc", "/w/param_fits/fit_abc/pack")
    by_longer_marker = _sleeper(marker="fit_abc_2")
    marked = _sleeper(marker="fit_abc")
    try:
        for process in (by_argv, by_longer_marker, marked):
            fit_runner.terminate_orphan(
                process.pid, "fit_abc", Path("/w/param_fits/fit_abc")
            )
        assert marked.wait(timeout=10) is not None
        assert by_argv.poll() is None
        assert by_longer_marker.poll() is None
    finally:
        for process in (by_argv, by_longer_marker, marked):
            if process.poll() is None:
                process.kill()
                process.wait()


def test_param_fit_orphan_ignores_a_process_without_the_marker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    killed: list[int] = []
    monkeypatch.setattr(fit_runner.os, "killpg", lambda pid, sig: killed.append(pid))

    fit_runner.terminate_orphan(os.getpid(), "f", Path("/w/f"))

    assert killed == []
    assert psutil.pid_exists(os.getpid())


# -- import ------------------------------------------------------------------


def _archive(
    tmp_path: Path, files: dict[str, str | None], name: str = "Imported"
) -> Path:
    """A workspace archive; a ``None`` entry becomes a folder of that name."""
    staging = tmp_path / "staging"
    for rel, content in files.items():
        target = staging / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if content is None:
            target.mkdir()
            (target / "placeholder").write_text("x")
        else:
            target.write_text(content, encoding="utf-8")
    ws_json = staging / "workspace.json"
    ws_bytes = ws_json.read_bytes() if ws_json.is_file() else b""
    manifest = {
        "version": MANIFEST_VERSION,
        "export_date": "2025-01-20T10:00:00",
        "app_version": "1.0.0",
        "workspace_id": "old-ws",
        "workspace_name": name,
        "contents": {
            "scenario_count": 1,
            "scenarios": [],
            "file_count": len(files),
            "total_size_bytes": 1,
            "checksum_sha256": hashlib.sha256(ws_bytes).hexdigest(),
        },
    }
    (staging / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    archive_path = tmp_path / f"{name}.7z"
    with py7zr.SevenZipFile(archive_path, "w") as archive:
        for path in sorted(staging.rglob("*")):
            if path.is_file():
                archive.write(path, str(path.relative_to(staging)))
    shutil.rmtree(staging)
    return archive_path


def _scenario(**fields: object) -> str:
    data = {"id": "sc1", "workspace_id": "old-ws", "name": "Base"}
    data.update(fields)
    return json.dumps(data)


def test_import_keeps_results_and_drops_runtime_state(tmp_path: Path) -> None:
    done, running = _fit("fit_done", "old-ws"), _fit("fit_run", "old-ws", "running")
    finished_ensemble = _ensemble("ens_0123456789ab", "old-ws").model_copy(
        update={
            "output": EnsembleOutput(
                database_path="/other/machine/ensemble.duckdb",
                ensemble_id="e",
                ensemble_scenario_id="s",
            )
        }
    )
    archive = _archive(
        tmp_path,
        {
            "workspace.json": json.dumps({"id": "old-ws", "name": "Imported"}),
            "scenarios/sc1/scenario.json": _scenario(
                created_at="2025-01-01T00:00:00",
                last_run_id="../../elsewhere",
                status="running",
            ),
            "scenarios/sc1/runs/r1/simulation.duckdb": "results",
            "param_fits/fit_done/job.json": done.model_dump_json(),
            "param_fits/fit_done/pack/summary.json": "{}",
            "param_fits/fit_done/process.json": json.dumps({"pid": 1}),
            "param_fits/fit_done/work/scratch.txt": "x",
            "param_fits/fit_run/job.json": running.model_dump_json(),
            "param_fits/fit_forged/job.json": _fit(
                "/tmp/x", "old-ws"
            ).model_dump_json(),
            "ensembles/ens_0123456789ab/job.json": finished_ensemble.model_dump_json(),
            "ensembles/ens_0123456789ab/ensemble.duckdb": "aggregate",
            "fit_history/hist_x/meta.json": "{}",
        },
    )
    storage = WorkspaceStorage(tmp_path / "workspaces")

    result = ExportService(storage).import_workspace(archive)

    root = storage._workspace_path(result.workspace_id)
    assert (root / "scenarios/sc1/runs/r1/simulation.duckdb").exists()
    assert (root / "fit_history/hist_x/meta.json").exists()
    assert (root / "param_fits/fit_done/pack/summary.json").exists()
    assert not (root / "param_fits/fit_done/process.json").exists()
    assert not (root / "param_fits/fit_done/work").exists()
    assert not (root / "param_fits/fit_run").exists()
    assert not (root / "param_fits/fit_forged").exists()
    assert any("2 unfinished or unreadable job" in w for w in result.warnings)

    fits = FitStore(storage.workspaces_root).list_jobs(result.workspace_id)
    assert [job.job_id for job in fits] == ["fit_done"]
    ensembles = EnsembleJobStore(storage.workspaces_root)
    (kept,) = ensembles.list_jobs(result.workspace_id)
    assert kept.output is not None
    assert (
        Path(kept.output.database_path)
        == (
            ensembles.job_dir(result.workspace_id, kept.job_id) / "ensemble.duckdb"
        ).resolve()
    )

    (summary,) = storage.list_workspaces()
    assert summary.name == "Imported" and summary.scenario_count == 1
    scenario = storage.get_scenario(result.workspace_id, "sc1")
    assert scenario is not None
    assert scenario.last_run_id is None
    assert scenario.status == "failed"


def test_import_repairs_records_missing_required_fields(tmp_path: Path) -> None:
    archive = _archive(
        tmp_path,
        {
            "workspace.json": json.dumps({"navigation": "bogus"}),
            "scenarios/sc1/scenario.json": json.dumps({"name": ""}),
        },
    )
    storage = WorkspaceStorage(tmp_path / "workspaces")

    result = ExportService(storage).import_workspace(archive)

    assert result.status == ImportStatus.SUCCESS
    (summary,) = storage.list_workspaces()
    assert summary.id == result.workspace_id
    scenario = storage.get_scenario(result.workspace_id, "sc1")
    assert scenario is not None and scenario.name == "sc1"


@pytest.mark.parametrize(
    "files",
    [
        {"workspace.json": "[1, 2]"},
        {"workspace.json": "{}", "scenarios/sc1/scenario.json": "not json"},
        {"workspace.json": "{}", "scenarios/bad name/scenario.json": "{}"},
        {"workspace.json": None},
        {"workspace.json": "{}", "scenarios": "not a folder"},
        {"workspace.json": "{}", "param_fits": "not a folder"},
        {"workspace.json": "{}", "ensembles": "not a folder"},
        {"workspace.json": "{}", "scenarios/sc1/scenario.json": None},
        {"workspace.json": "{}", "base_config.yaml": "- a list\n"},
        {"workspace.json": "{}", "base_config.yaml": "a: [unclosed\n"},
    ],
)
def test_import_rejects_records_it_cannot_repair(
    tmp_path: Path, files: dict[str, str | None]
) -> None:
    storage = WorkspaceStorage(tmp_path / "workspaces")

    with pytest.raises(ValueError, match="Archive contains"):
        ExportService(storage).import_workspace(_archive(tmp_path, files))

    assert list(storage.workspaces_root.iterdir()) == []


# -- listing -----------------------------------------------------------------


@pytest.mark.parametrize(
    "record",
    [
        {"id": "bad", "name": "No dates"},
        {"id": "bad", "name": "Bad date", "created_at": "x", "updated_at": "y"},
        ["not", "an", "object"],
    ],
)
def test_listing_skips_a_malformed_workspace(tmp_path: Path, record: object) -> None:
    storage = WorkspaceStorage(tmp_path)
    good = tmp_path / "good"
    good.mkdir()
    (good / "workspace.json").write_text(
        json.dumps(
            {
                "id": "good",
                "name": "Good",
                "created_at": "2025-01-01T00:00:00",
                "updated_at": "2025-01-01T00:00:00",
            }
        )
    )
    bad = tmp_path / "bad"
    bad.mkdir()
    (bad / "workspace.json").write_text(json.dumps(record))

    assert [summary.id for summary in storage.list_workspaces()] == ["good"]


# -- import: ids, replace, repair ---------------------------------------------


def _uuid_scenario_archive(tmp_path: Path, scenario_id: str, name: str) -> Path:
    return _archive(
        tmp_path,
        {
            "workspace.json": json.dumps({"id": "old-ws", "name": name}),
            f"scenarios/{scenario_id}/scenario.json": json.dumps(
                {
                    "id": scenario_id,
                    "workspace_id": "old-ws",
                    "name": "Base",
                    "created_at": "2025-01-01T00:00:00+00:00",
                }
            ),
        },
        name=name,
    )


def test_imported_scenarios_belong_to_the_new_workspace(tmp_path: Path) -> None:
    scenario_id = str(uuid.uuid4())
    storage = WorkspaceStorage(tmp_path / "workspaces")

    result = ExportService(storage).import_workspace(
        _uuid_scenario_archive(tmp_path, scenario_id, "Imported")
    )

    record = json.loads(
        storage._scenario_json_path(result.workspace_id, scenario_id).read_text()
    )
    assert record["workspace_id"] == result.workspace_id
    scenario = storage.get_scenario(result.workspace_id, scenario_id)
    assert scenario is not None and scenario.workspace_id == result.workspace_id
    assert storage.delete_scenario(result.workspace_id, scenario_id) is True


def test_replace_keeps_the_workspace_when_the_archive_is_bad(tmp_path: Path) -> None:
    storage = WorkspaceStorage(tmp_path / "workspaces")
    existing = storage.create_workspace(WorkspaceCreate(name="Imported"), {})
    bad = _archive(tmp_path, {"workspace.json": "[1]"}, name="Imported")

    with pytest.raises(ValueError, match="Archive contains"):
        ExportService(storage).import_workspace(
            bad, conflict_resolution=ConflictResolution.REPLACE
        )

    assert [item.id for item in storage.list_workspaces()] == [existing.id]


def test_replace_undoes_the_import_when_the_old_workspace_cannot_go(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = WorkspaceStorage(tmp_path / "workspaces")
    existing = storage.create_workspace(WorkspaceCreate(name="Imported"), {})

    def refuse(workspace_id: str) -> bool:
        raise ProtectedPathError("marker identity mismatch")

    monkeypatch.setattr(storage, "delete_workspace", refuse)
    archive = _uuid_scenario_archive(tmp_path, str(uuid.uuid4()), "Imported")

    with pytest.raises(ValueError, match="cannot be replaced safely"):
        ExportService(storage).import_workspace(
            archive, conflict_resolution=ConflictResolution.REPLACE
        )

    assert [item.id for item in storage.list_workspaces()] == [existing.id]


def test_bulk_replace_keeps_the_workspace_when_an_archive_is_bad(
    tmp_path: Path,
) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from planalign_api.routers import workspaces

    storage = WorkspaceStorage(tmp_path / "workspaces")
    existing = storage.create_workspace(WorkspaceCreate(name="Imported"), {})
    bad = _archive(tmp_path, {"workspace.json": "[1]"}, name="Imported")
    app = FastAPI()
    app.include_router(workspaces.router, prefix="/workspaces")
    app.dependency_overrides[workspaces.get_export_service] = lambda: ExportService(
        storage
    )

    response = TestClient(app).post(
        "/workspaces/bulk-import",
        files=[("files", ("Imported.7z", bad.read_bytes(), "application/x-7z"))],
        data={"default_resolution": "replace"},
    )

    assert response.status_code == 200
    assert response.json()["results"][0]["workspace_id"] == ""  # not imported
    assert [item.id for item in storage.list_workspaces()] == [existing.id]


def test_import_normalises_timestamps_and_resets_unreadable_fields(
    tmp_path: Path,
) -> None:
    archive = _archive(
        tmp_path,
        {
            "workspace.json": json.dumps(
                {"created_at": "2025-01-01T00:00:00", "description": 5}
            ),
            "scenarios/sc1/scenario.json": _scenario(
                created_at="2025-01-01T00:00:00",
                last_run_at="2025-02-01T00:00:00",
                description=["x"],
                config_overrides="not a mapping",
                results_summary={"final_headcount": "many"},
            ),
        },
    )
    storage = WorkspaceStorage(tmp_path / "workspaces")
    legacy = tmp_path / "workspaces" / "legacy"
    legacy.mkdir()
    (legacy / "workspace.json").write_text(
        json.dumps(
            {
                "id": "legacy",
                "name": "Legacy",
                "created_at": "2024-01-01T00:00:00",
                "updated_at": "2024-01-01T00:00:00",
            }
        )
    )

    result = ExportService(storage).import_workspace(archive)

    scenario = storage.get_scenario(result.workspace_id, "sc1")
    assert scenario is not None and scenario.last_run_at is not None
    assert scenario.last_run_at.tzinfo is not None
    assert scenario.description is None and scenario.config_overrides == {}
    assert sum("Reset an unreadable" in w for w in result.warnings) == 4
    for sort in ("updated", "last_activity"):
        found, total = storage.search_workspaces(sort=sort)  # type: ignore[arg-type]
        assert total == 2 and found[0].id == result.workspace_id


def test_import_drops_jobs_it_cannot_place_and_outputs_it_lacks(
    tmp_path: Path,
) -> None:
    unsafe = _fit("fit_bad", "old-ws")
    unsafe.inputs.base_scenario_id = "../other"
    no_db = _ensemble("ens_0123456789ab", "old-ws").model_copy(
        update={
            "output": EnsembleOutput(
                database_path="/x/ensemble.duckdb",
                ensemble_id="e",
                ensemble_scenario_id="s",
            )
        }
    )
    archive = _archive(
        tmp_path,
        {
            "workspace.json": "{}",
            "param_fits/fit_bad/job.json": unsafe.model_dump_json(),
            "ensembles/ens_0123456789ab/job.json": no_db.model_dump_json(),
        },
    )
    storage = WorkspaceStorage(tmp_path / "workspaces")

    result = ExportService(storage).import_workspace(archive)

    assert FitStore(storage.workspaces_root).list_jobs(result.workspace_id) == []
    (kept,) = EnsembleJobStore(storage.workspaces_root).list_jobs(result.workspace_id)
    assert kept.output is None


# -- storage: the folder is the truth ----------------------------------------


def _workspace_record(path: Path, record_id: str, name: str) -> None:
    path.mkdir(parents=True)
    (path / "workspace.json").write_text(
        json.dumps(
            {
                "id": record_id,
                "name": name,
                "created_at": "2025-01-01T00:00:00+00:00",
                "updated_at": "2025-01-01T00:00:00+00:00",
            }
        )
    )


def test_a_workspace_record_naming_another_folder_is_ignored(tmp_path: Path) -> None:
    storage = WorkspaceStorage(tmp_path / "workspaces")
    real = storage.create_workspace(WorkspaceCreate(name="Real"), {})
    _workspace_record(storage.workspaces_root / "decoy", real.id, "Decoy")

    assert [item.id for item in storage.list_workspaces()] == [real.id]
    assert storage.get_workspace("decoy") is None

    archive = _uuid_scenario_archive(tmp_path, str(uuid.uuid4()), "Decoy")
    ExportService(storage).import_workspace(
        archive, conflict_resolution=ConflictResolution.REPLACE
    )
    assert storage.get_workspace(real.id) is not None


def test_scenario_ids_come_from_their_folders(tmp_path: Path) -> None:
    storage = WorkspaceStorage(tmp_path / "workspaces")
    workspace = storage.create_workspace(WorkspaceCreate(name="W"), {})
    scenarios = storage._scenarios_path(workspace.id)
    for folder, record_id, owner in (
        ("sc-a", "sc-b", workspace.id),
        ("sc-legacy", "sc-legacy", "imported-from-elsewhere"),
    ):
        (scenarios / folder).mkdir(parents=True)
        (scenarios / folder / "scenario.json").write_text(
            json.dumps(
                {
                    "id": record_id,
                    "workspace_id": owner,
                    "name": folder,
                    "created_at": "2025-01-01T00:00:00+00:00",
                }
            )
        )

    assert [s.id for s in storage.list_scenarios(workspace.id)] == ["sc-legacy"]
    assert storage.get_scenario(workspace.id, "sc-a") is None
    legacy = storage.get_scenario(workspace.id, "sc-legacy")
    assert legacy is not None and legacy.workspace_id == workspace.id

    storage.update_scenario(workspace.id, "sc-legacy", name="Renamed")
    saved = json.loads((scenarios / "sc-legacy" / "scenario.json").read_text())
    assert saved["workspace_id"] == workspace.id


# -- calibration temp and startup robustness ---------------------------------


def test_legacy_cleanup_works_through_a_linked_temp_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    monkeypatch.setattr(tempfile, "tempdir", str(link))
    legacy = link / "planalign_calibration_[ab].duckdb"
    legacy.write_bytes(b"db")
    evidence = real / "planalign_calibration_[ab].wage_evidence.parquet"
    evidence.write_bytes(b"ev")
    lookalike = real / "planalign_calibration_a.wage_evidence.parquet"
    lookalike.write_bytes(b"keep")

    calibration_temp.remove_calibration_scratch(legacy)

    assert not legacy.exists() and not evidence.exists()
    assert lookalike.exists()


@pytest.mark.parametrize("record", ["{", "[1]", '{"pid": "1"}'])
def test_calibration_recovery_survives_malformed_records(
    tmp_path: Path, record: str
) -> None:
    store = CalStore(tmp_path)
    job = store.create("run")
    for name in ("process.json", "cleanup.json"):
        (store.job_dir(job.run_id) / name).write_text(record)

    assert store.recorded_process(job.run_id) is None
    JobRunner(store, ProcessRegistry()).recover()

    assert store.load(job.run_id).status == "failed"  # type: ignore[union-attr]


def test_calibration_orphan_check_survives_access_denied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def denied(pid: int) -> psutil.Process:
        raise psutil.AccessDenied(pid)

    monkeypatch.setattr(calibration_process.psutil, "Process", denied)

    calibration_process.terminate_orphan(4242, tmp_path)


@pytest.mark.parametrize("pid", [0, -1])
def test_param_fit_orphan_ignores_non_positive_pids(
    monkeypatch: pytest.MonkeyPatch, pid: int
) -> None:
    def unexpected(pid: int) -> psutil.Process:
        raise AssertionError("must not look up the process")

    monkeypatch.setattr(fit_runner.psutil, "Process", unexpected)

    fit_runner.terminate_orphan(pid, "fit_a", Path("/w/fit_a"))


def test_history_listing_skips_a_malformed_record(tmp_path: Path) -> None:
    store = HistoryStore(tmp_path)
    broken = store.root(WS) / "hist_broken"
    broken.mkdir(parents=True)
    (broken / "history.json").write_text('{"created_at": 5}')

    assert store.list_sets(WS) == []
    assert store.exists(WS, "hist_broken") is False


# -- third review: replace failures, legacy orphans, archive strays ----------


def test_replace_keeps_the_new_workspace_when_the_old_one_half_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = WorkspaceStorage(tmp_path / "workspaces")
    existing = storage.create_workspace(WorkspaceCreate(name="Imported"), {})

    def locked(workspace_id: str) -> bool:
        raise PermissionError("simulation.duckdb is in use")

    monkeypatch.setattr(storage, "delete_workspace", locked)
    archive = _uuid_scenario_archive(tmp_path, str(uuid.uuid4()), "Imported")

    result = ExportService(storage).import_workspace(
        archive, conflict_resolution=ConflictResolution.REPLACE
    )

    assert result.status == ImportStatus.PARTIAL
    assert any(existing.id in warning for warning in result.warnings)
    assert storage.get_workspace(result.workspace_id) is not None


def _fit_child(
    fake_cli: Path, argv: list[str], marker: str | None
) -> subprocess.Popen[bytes]:
    """``<python> -m planalign_cli.main <argv>``, served by a module that sleeps."""
    env = {k: v for k, v in os.environ.items() if k != fit_runner.JOB_ENV_MARKER}
    if marker is not None:
        env[fit_runner.JOB_ENV_MARKER] = marker
    process = subprocess.Popen(
        [sys.executable, "-m", "planalign_cli.main", *argv],
        cwd=fake_cli,
        env=env,
        start_new_session=True,
    )
    deadline = time.monotonic() + 10
    while "planalign_cli.main" not in psutil.Process(process.pid).cmdline():
        assert time.monotonic() < deadline
        time.sleep(0.01)
    return process


@pytest.fixture
def fake_cli(tmp_path: Path) -> Path:
    """A folder whose ``planalign_cli.main`` only sleeps (``-m`` looks here first)."""
    package = tmp_path / "fake_cli" / "planalign_cli"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("")
    (package / "main.py").write_text("import time\ntime.sleep(60)\n")
    return package.parent


@pytest.mark.skipif(os.name != "posix", reason="process groups are POSIX-only")
def test_param_fit_orphan_from_before_the_marker_matches_its_job_folder(
    tmp_path: Path, fake_cli: Path
) -> None:
    job_dir = tmp_path / "param_fits" / "fit_a"
    job_dir.mkdir(parents=True)
    other_dir = tmp_path / "param_fits" / "fit_b"
    pack = str(job_dir / "pack")
    legacy = _fit_child(fake_cli, ["fit", pack], marker=None)
    backtest = _fit_child(fake_cli, ["backtest", "--workdir", pack], marker=None)
    other_job = _fit_child(fake_cli, ["fit", str(other_dir / "pack")], marker=None)
    not_fit = _fit_child(fake_cli, ["simulate", pack], marker=None)
    mode_is_a_path = _fit_child(fake_cli, [pack, "fit"], marker=None)
    other_marker = _fit_child(fake_cli, ["fit", pack], marker="fit_b")
    killed = (legacy, backtest)
    kept = (other_job, not_fit, mode_is_a_path, other_marker)
    try:
        for process in (*killed, *kept):
            fit_runner.terminate_orphan(process.pid, "fit_a", job_dir)
        assert all(process.wait(timeout=10) is not None for process in killed)
        assert all(process.poll() is None for process in kept)
    finally:
        for process in (*killed, *kept):
            if process.poll() is None:
                process.kill()
                process.wait()


@pytest.mark.skipif(os.name != "posix", reason="process groups are POSIX-only")
def test_param_fit_orphan_never_follows_a_linked_job_folder(
    tmp_path: Path, fake_cli: Path
) -> None:
    real = tmp_path / "elsewhere"
    real.mkdir()
    link = tmp_path / "param_fits" / "fit_a"
    link.parent.mkdir()
    link.symlink_to(real, target_is_directory=True)
    child = _fit_child(fake_cli, ["fit", str(real / "pack")], marker=None)
    try:
        fit_runner.terminate_orphan(child.pid, "fit_a", link)
        with pytest.raises(subprocess.TimeoutExpired):
            child.wait(timeout=1)  # still running: a kill would end it at once
    finally:
        child.kill()
        child.wait()


def test_replace_renames_a_leftover_so_it_cannot_be_picked_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = WorkspaceStorage(tmp_path / "workspaces")
    existing = storage.create_workspace(WorkspaceCreate(name="Imported"), {})

    def locked(workspace_id: str) -> bool:
        raise PermissionError("simulation.duckdb is in use")

    monkeypatch.setattr(storage, "delete_workspace", locked)
    service = ExportService(storage)

    result = service.import_workspace(
        _uuid_scenario_archive(tmp_path, str(uuid.uuid4()), "Imported"),
        conflict_resolution=ConflictResolution.REPLACE,
    )

    leftover = storage.get_workspace(existing.id)
    assert leftover is not None
    assert leftover.name == "Imported (not fully replaced)"
    assert any("not fully replaced" in warning for warning in result.warnings)
    names = sorted(item.name for item in storage.list_workspaces())
    assert names == ["Imported", "Imported (not fully replaced)"]


def test_import_removes_a_job_work_entry_that_is_a_file(tmp_path: Path) -> None:
    archive = _archive(
        tmp_path,
        {
            "workspace.json": "{}",
            "param_fits/fit_done/job.json": _fit(
                "fit_done", "old-ws"
            ).model_dump_json(),
            "param_fits/fit_done/work": "not a folder",
        },
    )
    storage = WorkspaceStorage(tmp_path / "workspaces")

    result = ExportService(storage).import_workspace(archive)

    job_dir = storage._workspace_path(result.workspace_id) / "param_fits/fit_done"
    assert (job_dir / "job.json").exists()
    assert not (job_dir / "work").exists()


def test_import_drops_stray_scenario_folders_and_keeps_scenario_files(
    tmp_path: Path,
) -> None:
    archive = _archive(
        tmp_path,
        {
            "workspace.json": "{}",
            "scenarios/sc1/scenario.json": _scenario(created_at="2025-01-01T00:00:00"),
            "scenarios/sc1/process.json": '{"note": "user file"}',
            "scenarios/.ipynb_checkpoints/x.json": "{}",
            "scenarios/__MACOSX/._sc1": "",
        },
    )
    storage = WorkspaceStorage(tmp_path / "workspaces")

    result = ExportService(storage).import_workspace(archive)

    root = storage._workspace_path(result.workspace_id)
    assert (root / "scenarios/sc1/process.json").exists()
    assert not (root / "scenarios/.ipynb_checkpoints").exists()
    assert not (root / "scenarios/__MACOSX").exists()
    assert sum("Skipped folder scenarios/" in w for w in result.warnings) == 2
