"""Tests for `planalign gc` disk reclaim (#660)."""

import json
import os
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from planalign_cli.commands import gc
from planalign_cli.main import app
from planalign_api.services.calibration_temp import (
    calibration_database_prefix,
    find_orphaned_calibration_databases,
)

pytestmark = pytest.mark.fast
runner = CliRunner()

OLD = time.time() - 30 * 86400


@pytest.fixture(autouse=True)
def isolate_calibration_temp(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gc, "find_orphaned_calibration_databases", lambda: [])


def _touch(path: Path, size: int = 16, mtime: float = OLD) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\x00" * size)
    os.utime(path, (mtime, mtime))
    return path


def _make_var_tree(var: Path) -> dict[str, Path]:
    paths = {
        "perf_db": _touch(var / "perf_profile" / "c1" / "db" / "run.duckdb"),
        "perf_wal": _touch(var / "perf_profile" / "c1" / "db" / "run.duckdb.wal"),
        "perf_fresh": _touch(
            var / "perf_profile" / "c2" / "db" / "run.duckdb", mtime=time.time()
        ),
        "campaign": _touch(var / "perf_profile" / "c1" / "campaign.json"),
        "census": _touch(var / "perf_profile" / "census_60k.parquet"),
        "seed_db": _touch(var / "ensembles" / "e1" / "seed_42.duckdb"),
        "seed_artifacts": _touch(
            var / "ensembles" / "e1" / "seed_42_artifacts" / "target" / "x.json"
        ).parent.parent,
        "aggregate": _touch(var / "ensembles" / "e1" / "ensemble.duckdb"),
        "report": _touch(var / "ensembles" / "e1" / "reports" / "summary.csv"),
        "compiled": _touch(
            var / "compiled_execution" / "abc" / "staging" / "f.bin"
        ).parent.parent,
        "backup": _touch(var / "backups" / "simulation.duckdb.pre-refresh"),
    }
    os.utime(paths["seed_artifacts"], (OLD, OLD))
    os.utime(paths["compiled"], (OLD, OLD))
    return paths


def test_find_stale_artifacts_keeps_durable_outputs(tmp_path: Path):
    paths = _make_var_tree(tmp_path)

    found = {item.path for item in gc.find_stale_artifacts(tmp_path, 14)}

    reclaimable = {"perf_db", "perf_wal", "seed_db", "seed_artifacts", "compiled"}
    assert found == {paths[key] for key in reclaimable}


def test_find_stale_artifacts_skips_symlinks_out_of_var(tmp_path: Path):
    var = tmp_path / "var"
    outside = _touch(tmp_path / "precious" / "keep.duckdb")
    link = var / "perf_profile" / "link.duckdb"
    link.parent.mkdir(parents=True)
    link.symlink_to(outside)

    assert gc.find_stale_artifacts(var, 0) == []


def _make_scenario_runs(root: Path, count: int) -> Path:
    runs = root / "ws-1" / "scenarios" / "sc-1" / "runs"
    now = datetime.now()
    for index in range(count):
        run = runs / f"run-{index}"
        run.mkdir(parents=True)
        started = (now - timedelta(days=count - index)).isoformat()
        (run / "run_metadata.json").write_text(json.dumps({"started_at": started}))
    return runs


def test_cli_dry_run_then_delete(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    project = tmp_path / "project"
    paths = _make_var_tree(project / "var")
    workspaces = tmp_path / "workspaces"
    runs = _make_scenario_runs(workspaces, 5)
    monkeypatch.setattr(gc, "PROJECT_ROOT", project)
    args = ["gc", "--workspaces-root", str(workspaces)]

    dry = runner.invoke(app, args)
    assert dry.exit_code == 0, dry.output
    assert "Would remove 2 Studio run(s)" in dry.output
    assert "Would remove 5 var/ artifact(s)" in dry.output
    assert paths["perf_db"].exists()
    assert len(list(runs.iterdir())) == 5

    real = runner.invoke(app, [*args, "--yes"])
    assert real.exit_code == 0, real.output
    assert sorted(p.name for p in runs.iterdir()) == ["run-2", "run-3", "run-4"]
    for key in ("perf_db", "perf_wal", "seed_db", "seed_artifacts", "compiled"):
        assert not paths[key].exists()
    for key in ("perf_fresh", "campaign", "census", "aggregate", "report", "backup"):
        assert paths[key].exists()


def test_config_age_and_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    project = tmp_path / "project"
    (project / "config").mkdir(parents=True)
    (project / "config" / "simulation_config.yaml").write_text(
        "storage:\n  max_runs_per_scenario: 3\n  artifact_max_age_days: 60\n"
    )
    _make_var_tree(project / "var")
    monkeypatch.setattr(gc, "PROJECT_ROOT", project)
    args = ["gc", "--workspaces-root", str(tmp_path / "none")]

    assert "Would remove 0 var/ artifact(s)" in runner.invoke(app, args).output
    overridden = runner.invoke(app, [*args, "--older-than-days", "7"])
    assert "Would remove 5 var/ artifact(s)" in overridden.output


def _make_param_fit_jobs(workspaces: Path) -> dict[str, Path]:
    jobs = workspaces / "ws" / "param_fits"
    paths = {
        "stale_work": _touch(jobs / "fit_old" / "work" / "seed_42.duckdb").parent,
        "fresh_work": _touch(
            jobs / "fit_new" / "work" / "seed_42.duckdb", mtime=time.time()
        ).parent,
        "pack": _touch(jobs / "fit_old" / "pack" / "manifest.json"),
        "record": _touch(jobs / "fit_old" / "job.json"),
    }
    os.utime(paths["stale_work"], (OLD, OLD))
    return paths


def test_param_fit_scratch_is_reclaimed_but_packs_are_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    workspaces = tmp_path / "workspaces"
    paths = _make_param_fit_jobs(workspaces)
    monkeypatch.setattr(gc, "PROJECT_ROOT", tmp_path / "project")
    args = ["gc", "--workspaces-root", str(workspaces)]

    assert {item.path for item in gc.find_stale_param_fit_scratch(workspaces, 14)} == {
        paths["stale_work"]
    }
    dry = runner.invoke(app, args)
    assert "Would remove 1 fit/backtest scratch tree(s)" in dry.output
    assert paths["stale_work"].exists()

    real = runner.invoke(app, [*args, "--yes"])
    assert real.exit_code == 0, real.output
    assert not paths["stale_work"].exists()
    for key in ("fresh_work", "pack", "record"):
        assert paths[key].exists()


def test_param_fit_scratch_of_a_running_job_is_never_reclaimed(tmp_path: Path):
    workspaces = tmp_path / "workspaces"
    work = _touch(workspaces / "ws" / "param_fits" / "fit_live" / "work" / "s.duckdb")
    os.utime(work.parent, (OLD, OLD))
    (work.parent.parent / "job.json").write_text(json.dumps({"status": "running"}))

    assert gc.find_stale_param_fit_scratch(workspaces, 0) == []


def _symlink(link: Path, target: Path) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        link.symlink_to(target, target_is_directory=True)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlinks unavailable here: {exc}")


@pytest.mark.cli
@pytest.mark.parametrize("linked", ["workspace", "param_fits", "job"])
def test_param_fit_scratch_behind_a_linked_folder_is_kept(tmp_path: Path, linked: str):
    workspaces = tmp_path / "workspaces"
    outside = tmp_path / "outside"
    work = _touch(outside / "param_fits" / "fit_old" / "work" / "seed_42.duckdb")
    os.utime(work.parent, (OLD, OLD))
    targets = {
        "workspace": (workspaces / "ws", outside),
        "param_fits": (workspaces / "ws" / "param_fits", outside / "param_fits"),
        "job": (
            workspaces / "ws" / "param_fits" / "fit_old",
            outside / "param_fits" / "fit_old",
        ),
    }
    _symlink(*targets[linked])

    assert gc.find_stale_param_fit_scratch(workspaces, 0) == []


@pytest.mark.cli
@pytest.mark.parametrize("linked", ["workspace", "scenarios", "runs"])
def test_run_pruning_skips_a_linked_folder(tmp_path: Path, linked: str):
    outside = tmp_path / "outside"
    runs = _make_scenario_runs(outside, 5)
    workspaces = tmp_path / "workspaces"
    targets = {
        "workspace": (workspaces / "ws-1", outside / "ws-1"),
        "scenarios": (
            workspaces / "ws-1" / "scenarios",
            outside / "ws-1" / "scenarios",
        ),
        "runs": (workspaces / "ws-1" / "scenarios" / "sc-1", None),
    }
    link, target = targets[linked]
    if target is None:
        (link).mkdir(parents=True)
        (link / "scenario.json").write_text("{}")
        _symlink(link / "runs", runs)
    else:
        _symlink(link, target)

    totals = gc.prune_workspace_runs(workspaces, max_runs=1, dry_run=False)

    assert totals["runs"] == 0
    assert len(list(runs.iterdir())) == 5


def test_calibration_temp_discovery_keeps_live_jobs_and_unrelated_files(
    tmp_path: Path,
) -> None:
    live = _touch(tmp_path / f"{calibration_database_prefix()}live.duckdb")
    live_dir = tmp_path / f"{calibration_database_prefix()}live_dir"
    live_dir.mkdir()
    _touch(live_dir / "calibration.duckdb", mtime=time.time())
    orphan = _touch(tmp_path / "planalign_calibration_999999_0_orphan.duckdb")
    orphan_dir = tmp_path / "planalign_calibration_999999_0_orphan_dir"
    orphan_dir.mkdir()
    _touch(orphan_dir / "calibration.duckdb")
    legacy = _touch(tmp_path / "planalign_calibration_legacy.duckdb")
    legacy_wal = _touch(tmp_path / "planalign_calibration_legacy.duckdb.wal")
    legacy_evidence = _touch(
        tmp_path / "planalign_calibration_legacy.wage_evidence.parquet"
    )
    recent_legacy = _touch(
        tmp_path / "planalign_calibration_recent.duckdb", mtime=time.time()
    )
    unrelated = _touch(tmp_path / "planalign_calibration_notes.txt")
    nested = _touch(tmp_path / "nested/planalign_calibration_nested.duckdb")
    link = tmp_path / "planalign_calibration_link.duckdb"
    link.symlink_to(unrelated)

    assert set(find_orphaned_calibration_databases(tmp_path)) == {
        legacy,
        legacy_wal,
        legacy_evidence,
        orphan,
        orphan_dir,
    }
    assert live.exists() and live_dir.exists() and recent_legacy.exists()
    assert unrelated.exists() and nested.exists() and link.is_symlink()


def test_gc_dry_run_and_delete_orphaned_calibration_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    orphan = _touch(tmp_path / "planalign_calibration_orphan.duckdb")
    monkeypatch.setattr(
        gc,
        "find_orphaned_calibration_databases",
        lambda: find_orphaned_calibration_databases(tmp_path),
    )
    monkeypatch.setattr(gc, "PROJECT_ROOT", tmp_path / "project")
    args = ["gc", "--workspaces-root", str(tmp_path / "empty")]

    dry = runner.invoke(app, args)
    assert dry.exit_code == 0, dry.output
    assert "Would remove 1 orphaned calibration database(s)" in dry.output
    assert orphan.exists()

    real = runner.invoke(app, [*args, "--yes"])
    assert real.exit_code == 0, real.output
    assert "Removed 1 orphaned calibration database(s)" in real.output
    assert not orphan.exists()


@pytest.mark.cli
def test_run_pruning_names_and_skips_a_folder_it_cannot_use(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    workspaces = tmp_path / "workspaces"
    good = _make_scenario_runs(workspaces, 5)
    for name in ("My Scenario", ".tmp"):
        bad = workspaces / "ws-1" / "scenarios" / name / "runs" / "run-0"
        bad.mkdir(parents=True)
        (bad / "run_metadata.json").write_text("{}")
    outside = _make_scenario_runs(tmp_path / "outside", 5)
    _symlink(workspaces / "ws-2", tmp_path / "outside" / "ws-1")

    totals = gc.prune_workspace_runs(workspaces, max_runs=1, dry_run=False)

    assert totals["runs"] == 4
    assert len(list(good.iterdir())) == 1
    assert len(list(outside.iterdir())) == 5
    shown = capsys.readouterr().out
    for name in ("ws-1/scenarios/My Scenario", "ws-1/scenarios/.tmp", "ws-2"):
        assert name in shown


@pytest.mark.cli
def test_run_pruning_carries_on_past_a_damaged_current_result(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    workspaces = tmp_path / "workspaces"
    good = _make_scenario_runs(workspaces, 5)
    broken = workspaces / "ws-0" / "scenarios" / "sc-1"
    for index in range(3):
        (broken / "runs" / f"run-{index}").mkdir(parents=True)
    (broken / "current_result.json").write_text(
        json.dumps({"run_id": "6f1c2a3e-4b5d-4c6e-8f90-1a2b3c4d5e6f"})
    )

    totals = gc.prune_workspace_runs(workspaces, max_runs=1, dry_run=False)

    assert totals["runs"] == 4
    assert len(list(good.iterdir())) == 1
    assert len(list((broken / "runs").iterdir())) == 3
    shown = capsys.readouterr().out
    assert "ws-0/scenarios/sc-1" in shown
    assert "current result" in shown


@pytest.mark.cli
@pytest.mark.skipif(
    not hasattr(os, "geteuid") or os.geteuid() == 0,
    reason="folder permissions do not apply to root",
)
def test_run_pruning_carries_on_past_an_unreadable_scenario(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    workspaces = tmp_path / "workspaces"
    good = _make_scenario_runs(workspaces, 5)
    locked = workspaces / "ws-0" / "scenarios" / "sc-1"
    (locked / "runs" / "run-0").mkdir(parents=True)
    locked.chmod(0)
    try:
        totals = gc.prune_workspace_runs(workspaces, max_runs=1, dry_run=False)
    finally:
        locked.chmod(0o755)

    assert totals["runs"] == 4
    assert len(list(good.iterdir())) == 1
    shown = capsys.readouterr().out
    assert "ws-0/scenarios/sc-1" in shown
    assert "could not be read" in shown
