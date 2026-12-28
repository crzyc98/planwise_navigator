"""Recent calibration runs: listing, current-match checks and applied stamps (#1450)."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from planalign_api.models.calibration import CalibrationContext, CalibrationJob
from planalign_api.models.scenario import ScenarioCreate
from planalign_api.models.workspace import WorkspaceCreate
from planalign_api.routers import calibration
from planalign_api.services.calibration_jobs import JobStore
from planalign_api.storage.workspace_storage import WorkspaceStorage
from planalign_orchestrator.calibration_optimizer import (
    AutoCalibrationResult,
    AutoCalibrationSettings,
)
from planalign_orchestrator.calibration_runner import (
    CalibrationParameterSet,
    CalibrationRun,
    PerYearCompensationResult,
)
from planalign_orchestrator.calibration_worker import WorkerRequest

pytestmark = pytest.mark.fast

NOW = datetime(2026, 1, 2, 3, 4, 5)
SETTINGS = AutoCalibrationSettings(
    target_workforce_growth=0.03, target_comp_growth=0.04, search_mode="horizon"
)
OUTCOME = AutoCalibrationResult(
    settings=SETTINGS,
    starting_params=CalibrationParameterSet(),
    converged=True,
    status="converged",
    message="done",
    best_params=CalibrationParameterSet(cola_rate=0.021234, merit_budget=0.034567),
    achieved_comp_growth_pct=4.01,
    target_comp_growth_pct=4.0,
    max_abs_error_pct=0.12,
    start_year=2025,
    end_year=2026,
    iterations=[],
    results=[
        PerYearCompensationResult(
            simulation_year=2025, avg_compensation=123.4, headcount=2
        )
    ],
)


class History:
    """A real workspace with two scenarios, a job store and an API client."""

    def __init__(self, root: Path) -> None:
        self.storage = WorkspaceStorage(root / "workspaces")
        self.store = JobStore(root / "jobs")
        self.workspace_id = self.add_workspace()
        self.scenario_a = self.add_scenario("A")
        self.scenario_b = self.add_scenario("B")
        app = FastAPI()
        app.include_router(calibration.router)
        app.dependency_overrides[calibration.get_storage] = lambda: self.storage
        self.client = TestClient(app)

    @property
    def census(self) -> Path:
        return self.storage._workspace_path(self.workspace_id) / "census.parquet"

    def add_workspace(self) -> str:
        config = {
            "setup": {"census_parquet_path": "census.parquet"},
            "simulation": {"start_year": 2025, "end_year": 2026, "random_seed": 42},
        }
        workspace = self.storage.create_workspace(WorkspaceCreate(name="W"), config)
        folder = self.storage._workspace_path(workspace.id)
        (folder / "census.parquet").write_bytes(b"pii-safe-test-census")
        return workspace.id

    def add_scenario(self, name: str) -> str:
        scenario = self.storage.create_scenario(
            self.workspace_id, ScenarioCreate(name=name)
        )
        assert scenario is not None
        return scenario.id

    def context(self, scenario_id: str | None) -> CalibrationContext:
        identity = calibration._current_identity(
            self.workspace_id, scenario_id, self.storage
        )
        return CalibrationContext(
            workspace_id=self.workspace_id,
            scenario_id=scenario_id,
            source_scenario_id=self.scenario_a,
            source_run_id="source",
            config_fingerprint=identity.config_fingerprint,
            census_fingerprint=identity.census_fingerprint,
            random_seed=identity.random_seed,
            start_year=identity.start_year,
            end_year=identity.end_year,
        )

    def add_job(self, run_id: str, **fields: Any) -> CalibrationJob:
        """Save a completed optimize job for scenario A, unless told otherwise."""
        values: dict[str, Any] = {
            "kind": "optimize",
            "status": "completed",
            "created_at": NOW,
            "outcome": OUTCOME,
            "settings": SETTINGS,
        } | fields
        if "context" not in values:
            values["context"] = self.context(self.scenario_a)
        job = CalibrationJob(run_id=run_id, **values)
        self.store.save(job)
        return job

    def runs(self, **params: str) -> list[dict[str, Any]]:
        response = self.client.get(
            "/calibration/runs", params={"workspace_id": self.workspace_id} | params
        )
        assert response.status_code == 200, response.text
        return response.json()

    def run_ids(self, **params: str) -> list[str]:
        return [run["run_id"] for run in self.runs(**params)]

    def apply(self, job: CalibrationJob, **changes: Any) -> dict[str, Any]:
        assert job.context is not None and job.outcome is not None
        body = {
            "context": job.context.model_dump(mode="json"),
            "best_params": job.outcome.best_params.model_dump(mode="json"),
            "target_comp_growth_pct": job.outcome.target_comp_growth_pct,
            "run_id": job.run_id,
        } | changes
        response = self.client.post("/calibration/apply", json=body)
        assert response.status_code == 200, response.text
        return response.json()

    def applied_at(self, run_id: str) -> datetime | None:
        job = self.store.load(run_id)
        assert job is not None
        return job.applied_at


@pytest.fixture
def history(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> History:
    built = History(tmp_path)
    monkeypatch.setattr(calibration, "get_job_store", lambda: built.store)
    return built


# -- listing ----------------------------------------------------------------


def test_no_runs_is_an_empty_list(history: History) -> None:
    assert history.runs() == []


def test_unknown_workspace_is_404_and_workspace_id_is_required(
    history: History,
) -> None:
    for unknown in ("missing", "", "..", f"../workspaces/{history.workspace_id}"):
        missing = history.client.get(
            "/calibration/runs", params={"workspace_id": unknown}
        )
        assert missing.status_code == 404, unknown
    assert history.client.get("/calibration/runs").status_code == 422


def test_filters_by_workspace_and_scenario(history: History) -> None:
    context = history.context(history.scenario_a)
    history.add_job("a", context=context)
    history.add_job("b", context=history.context(history.scenario_b), kind="run")
    history.add_job("base", context=history.context(None))
    history.add_job("other", context=context.model_copy(update={"workspace_id": "x"}))
    history.add_job("no_context", context=None)

    assert set(history.run_ids()) == {"a", "b", "base"}
    assert history.run_ids(scenario_id=history.scenario_a) == ["a"]
    assert history.run_ids(scenario_id=history.scenario_b) == ["b"]
    assert history.run_ids(scenario_id="unknown") == []


def test_newest_first_with_a_stable_tie_break(history: History) -> None:
    history.add_job("old", created_at=NOW - timedelta(hours=1))
    for run_id in ("tie_b", "tie_c", "tie_a"):
        history.add_job(run_id)
    history.add_job("new", created_at=NOW + timedelta(hours=1))
    assert history.run_ids() == ["new", "tie_c", "tie_b", "tie_a", "old"]


def test_pruned_runs_leave_the_list(history: History) -> None:
    context = history.context(history.scenario_a)
    for index in range(22):
        history.add_job(
            f"job{index}", context=context, created_at=NOW + timedelta(minutes=index)
        )
    history.store.prune_finished(set())
    assert history.run_ids() == [f"job{index}" for index in range(21, 1, -1)]


def _sent(value: datetime) -> str:
    """How the API writes a server-local time: with its offset, or Z for UTC."""
    return value.astimezone().isoformat().replace("+00:00", "Z")


def test_summary_has_targets_and_result_but_no_heavy_payload(history: History) -> None:
    job = history.add_job("done", completed_at=NOW + timedelta(minutes=5))
    assert job.context is not None
    assert history.runs() == [
        {
            "run_id": "done",
            "kind": "optimize",
            "status": "completed",
            # Server-local times leave with an offset, so any browser reads them right.
            "created_at": _sent(NOW),
            "completed_at": _sent(NOW + timedelta(minutes=5)),
            "context": job.context.model_dump(mode="json"),
            "search_mode": "horizon",
            "target_workforce_growth": 0.03,
            "target_comp_growth": 0.04,
            "outcome_status": "converged",
            "max_abs_error_pct": 0.12,
            "error": None,
            "applied_at": None,
            "matches_current": True,
        }
    ]


@pytest.mark.parametrize("status", ["queued", "running", "failed", "cancelled"])
def test_unfinished_runs_show_targets_without_resolving_the_scenario(
    history: History, monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    history.add_job("job", status=status, outcome=None, error="why")
    resolve = Mock()
    monkeypatch.setattr(calibration, "_current_identity", resolve)
    [run] = history.runs()
    assert (run["target_comp_growth"], run["error"]) == (0.04, "why")
    assert (run["outcome_status"], run["matches_current"]) == (None, None)
    resolve.assert_not_called()


def test_records_from_earlier_releases_use_the_outcome_settings(
    history: History,
) -> None:
    history.add_job("old")
    path = history.store.job_dir("old") / "job.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    del record["settings"], record["applied_at"]
    path.write_text(json.dumps(record), encoding="utf-8")

    [run] = history.runs()
    assert run["search_mode"] == "horizon"
    assert run["target_workforce_growth"] == 0.03
    assert run["applied_at"] is None


def test_enqueue_saves_the_settings(
    history: History, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(calibration, "get_job_runner", Mock())
    run = CalibrationRun(
        start_year=2025, end_year=2026, params=CalibrationParameterSet()
    )
    target = calibration._ResolvedTarget(
        config_path=tmp_path / "config.yaml",
        database_path=tmp_path / "calibration.duckdb",
        context=history.context(None),
    )
    request = WorkerRequest(kind="optimize", run=run, settings=SETTINGS)
    job = history.store.load(calibration._enqueue(request, target).run_id)
    assert job is not None
    assert (job.status, job.settings, job.context) == (
        "queued",
        SETTINGS,
        target.context,
    )


# -- matches_current --------------------------------------------------------


def test_config_and_census_changes_make_a_run_stale(history: History) -> None:
    history.add_job("a")
    history.add_job("b", context=history.context(history.scenario_b))
    history.storage.update_scenario(
        history.workspace_id,
        history.scenario_a,
        config_overrides={"simulation": {"random_seed": 7}},
    )
    matches = {run["run_id"]: run["matches_current"] for run in history.runs()}
    assert matches == {"a": False, "b": True}

    history.census.write_bytes(b"replacement-census")
    assert not any(run["matches_current"] for run in history.runs())


def test_one_unresolvable_scenario_does_not_fail_the_list(history: History) -> None:
    history.add_job("deleted")
    invalid = history.add_scenario("invalid")
    history.add_job("invalid", context=history.context(invalid))
    broken = history.add_scenario("broken")
    history.add_job("broken", context=history.context(broken))
    history.add_job("good", context=history.context(history.scenario_b))

    history.storage.delete_scenario(history.workspace_id, history.scenario_a)
    history.storage.update_scenario(
        history.workspace_id,
        invalid,
        config_overrides={"simulation": {"start_year": 2030, "end_year": 2026}},
    )
    history.storage._scenario_json_path(history.workspace_id, broken).write_text("{")

    matches = {run["run_id"]: run["matches_current"] for run in history.runs()}
    assert matches == {
        "deleted": False,
        "invalid": False,
        "broken": False,
        "good": True,
    }


def test_a_finished_run_without_a_result_is_not_offered(history: History) -> None:
    history.add_job("plain_run", kind="run", outcome=None)
    history.add_job("no_outcome", outcome=None)
    history.add_job("no_years", outcome=OUTCOME.model_copy(update={"results": []}))
    assert [run["matches_current"] for run in history.runs()] == [None] * 3


def test_missing_census_is_not_current(history: History) -> None:
    history.add_job("a")
    history.census.unlink()
    assert [run["matches_current"] for run in history.runs()] == [False]


def test_unexpected_errors_are_not_swallowed(
    history: History, monkeypatch: pytest.MonkeyPatch
) -> None:
    history.add_job("a")
    monkeypatch.setattr(
        calibration, "_current_identity", Mock(side_effect=AssertionError("bug"))
    )
    with pytest.raises(AssertionError, match="bug"):
        history.runs()


def test_each_scenario_is_resolved_once(
    history: History, monkeypatch: pytest.MonkeyPatch
) -> None:
    context_a = history.context(history.scenario_a)
    context_b = history.context(history.scenario_b)
    for index in range(3):
        history.add_job(f"a{index}", context=context_a)
        history.add_job(f"b{index}", context=context_b)
        # An unresolvable scenario is not retried for each of its runs.
        history.add_job(
            f"gone{index}", context=context_a.model_copy(update={"scenario_id": "gone"})
        )
    resolve = Mock(wraps=calibration._current_identity)
    monkeypatch.setattr(calibration, "_current_identity", resolve)

    assert len(history.runs()) == 9
    resolved = sorted(call.args[1] for call in resolve.call_args_list)
    assert resolved == sorted([history.scenario_a, history.scenario_b, "gone"])


# -- applied_at -------------------------------------------------------------


def test_apply_stamps_the_run(history: History) -> None:
    job = history.add_job("done")
    assert history.apply(job)["total_failed"] == 0
    [run] = history.runs()
    assert datetime.fromisoformat(run["applied_at"]).utcoffset() is not None
    # Applying rewrote the config, so the same candidate cannot be applied again.
    assert run["matches_current"] is False


@pytest.mark.parametrize(
    "changes",
    [
        {"run_id": None},
        {"run_id": "pruned"},
        {"run_id": "../done"},
        {"run_id": ""},
        {"run_id": "x" * 5000},
        {"best_params": {"cola_rate": 0.05}},
        {"target_comp_growth_pct": 4.5},
    ],
)
def test_a_mismatched_run_id_applies_without_a_stamp(
    history: History, changes: dict[str, Any]
) -> None:
    job = history.add_job("done")
    assert history.apply(job, **changes)["total_applied"] == 2
    assert history.applied_at("done") is None


@pytest.mark.parametrize(
    "stored", [{"kind": "run"}, {"status": "failed"}, {"outcome": None}]
)
def test_only_completed_optimize_runs_are_stamped(
    history: History, stored: dict[str, Any]
) -> None:
    job = history.add_job("done")
    history.add_job("done", **stored)
    history.apply(job)
    assert history.applied_at("done") is None


def test_another_scenarios_run_is_not_stamped(history: History) -> None:
    job = history.add_job("done")
    history.add_job("done", context=history.context(history.scenario_b))
    history.apply(job)
    assert history.applied_at("done") is None


def test_partly_failed_apply_is_not_stamped(
    history: History, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = history.add_job("done")
    update = history.storage.update_scenario

    def fail_b(workspace_id: str, scenario_id: str, **changes: Any) -> object:
        if scenario_id == history.scenario_b:
            raise OSError("disk full")
        return update(workspace_id, scenario_id, **changes)

    monkeypatch.setattr(history.storage, "update_scenario", fail_b)
    result = history.apply(job)
    assert (result["total_applied"], result["total_failed"]) == (1, 1)
    assert history.applied_at("done") is None


@pytest.mark.parametrize("failure", [OSError("disk full"), LookupError("pruned")])
def test_a_failed_stamp_does_not_fail_the_apply(
    history: History, monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    job = history.add_job("done")
    monkeypatch.setattr(history.store, "update", Mock(side_effect=failure))
    assert history.apply(job)["total_applied"] == 2
    assert history.applied_at("done") is None


def test_filtering_by_a_deleted_scenario_works_through_the_whole_app(
    history: History, client_factory: Callable[[str | None], TestClient]
) -> None:
    """The run-consistency headers added to scenario reads must not break it."""
    history.add_job("a")
    history.storage.delete_scenario(history.workspace_id, history.scenario_a)
    response = client_factory(None).get(
        "/api/calibration/runs",
        params={
            "workspace_id": history.workspace_id,
            "scenario_id": history.scenario_a,
        },
    )
    assert response.status_code == 200, response.text
    assert [run["matches_current"] for run in response.json()] == [False]
