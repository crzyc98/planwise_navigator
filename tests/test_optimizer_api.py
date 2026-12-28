"""Fast API tests for the plan-design optimizer router (issue #557).

Exercises the background-job contract (POST 202 + poll), fail-fast spec/
directory validation (422/409), and the fresh-directory reservation set, with
``run_optimizer`` mocked so no real ``ScenarioRunPool``/multiprocessing runs.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from planalign_api.config import APISettings
from planalign_api.routers import optimizer as optimizer_router
from planalign_optimizer.models import (
    Candidate,
    DesignSpaceSpec,
    LeverSpec,
    ObjectiveConstraintSpec,
    ObjectiveTerm,
    OptimizerRun,
)

pytestmark = [pytest.mark.fast]

BASELINE_CONFIG = "config/simulation_config.yaml"


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    from fastapi import FastAPI

    # API runs may only write under optimizer_runs_root; tests use tmp_path.
    settings = APISettings(optimizer_runs_root=tmp_path)
    app = FastAPI()
    app.include_router(optimizer_router.router, prefix="/api")
    app.dependency_overrides[optimizer_router.get_settings] = lambda: settings
    return TestClient(app)


@pytest.fixture(autouse=True)
def _reset_reservations():
    optimizer_router._reserved_dirs.clear()
    yield
    optimizer_router._reserved_dirs.clear()


def _await_job(client: TestClient, run_id: str, timeout: float = 5.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        resp = client.get(f"/api/optimizer/runs/{run_id}")
        assert resp.status_code == 200
        job = resp.json()
        if job["status"] in ("completed", "failed"):
            return job
        time.sleep(0.02)
    raise AssertionError(f"Optimizer job {run_id} did not finish in {timeout}s")


def _valid_spec() -> dict:
    return {
        "design_space": {
            "levers": [
                {
                    "name": "auto_enrollment.default_deferral_rate",
                    "kind": "continuous",
                    "bounds": [0.03, 0.08],
                }
            ]
        },
        "objective": {
            "objectives": [{"metric": "participation_rate", "direction": "maximize"}]
        },
        "baseline": {"config_path": BASELINE_CONFIG},
    }


def _sample_run(**overrides) -> OptimizerRun:
    defaults = dict(
        run_id="run-0000",
        design_space=DesignSpaceSpec(
            levers=(
                LeverSpec(
                    name="auto_enrollment.default_deferral_rate",
                    kind="continuous",
                    bounds=(0.03, 0.08),
                ),
            )
        ),
        objective_constraint_spec=ObjectiveConstraintSpec(
            objectives=(
                ObjectiveTerm(metric="participation_rate", direction="maximize"),
            )
        ),
        max_runs=3,
        search_seed=0,
        baseline_config_fingerprint="fp-abc123",
        candidates=(
            Candidate(
                candidate_id="candidate-0000",
                lever_values={"auto_enrollment.default_deferral_rate": 0.05},
                status="feasible",
                objective_values={"participation_rate": 0.87},
            ),
        ),
        ranked_feasible=("candidate-0000",),
        pareto_frontier=None,
        binding_infeasible_constraints=None,
    )
    defaults.update(overrides)
    return OptimizerRun(**defaults)


def test_run_returns_completed_job_with_candidates(
    client, monkeypatch, tmp_path
) -> None:
    monkeypatch.setattr(
        optimizer_router, "run_optimizer", lambda *a, **kw: (_sample_run(), None)
    )
    db_dir = tmp_path / "db"

    resp = client.post(
        "/api/optimizer/run",
        json={
            "spec": _valid_spec(),
            "max_runs": 3,
            "database_dir": str(db_dir),
        },
    )
    assert resp.status_code == 202
    body = resp.json()
    assert body["run_id"].startswith("opt_")
    assert body["status"] == "queued"

    job = _await_job(client, body["run_id"])
    assert job["status"] == "completed"
    assert job["result"]["candidates"][0]["candidate_id"] == "candidate-0000"
    assert job["result"]["ranked_feasible"] == ["candidate-0000"]
    # Named relative to the optimizer runs root (#1311).
    assert job["output_dir"] == "db"
    assert (tmp_path / job["output_dir"] / "optimizer_results.json").exists()


def test_candidate_database_paths_are_relative_to_runs_root(
    client, monkeypatch, tmp_path
) -> None:
    """Responses name each candidate database below the runs root (#1311)."""
    db_dir = tmp_path / "db"
    db_path = db_dir / "candidates" / "candidate-0000" / "scenario.duckdb"
    run = _sample_run()
    run = run.model_copy(
        update={
            "candidates": (run.candidates[0].model_copy(update={"db_path": db_path}),)
        }
    )
    monkeypatch.setattr(optimizer_router, "run_optimizer", lambda *a, **kw: (run, None))

    resp = client.post(
        "/api/optimizer/run",
        json={"spec": _valid_spec(), "max_runs": 3, "database_dir": str(db_dir)},
    )
    run_id = resp.json()["run_id"]
    job = _await_job(client, run_id)
    detail = client.get(f"/api/optimizer/runs/{run_id}/candidates/candidate-0000")

    expected = "db/candidates/candidate-0000/scenario.duckdb"
    assert job["result"]["candidates"][0]["db_path"] == expected
    assert detail.json()["db_path"] == expected
    assert str(tmp_path) not in resp.text + str(job) + detail.text
    # The exports on the server keep the full path for CLI users.
    exported = (db_dir / "optimizer_results.json").read_text()
    assert str(db_path) in exported


def test_run_rejects_invalid_spec_yaml(client) -> None:
    bad_spec = _valid_spec()
    bad_spec["design_space"]["levers"][0]["name"] = "not_a_real_lever"
    resp = client.post("/api/optimizer/run", json={"spec": bad_spec, "max_runs": 3})
    assert resp.status_code == 422
    assert "not_a_real_lever" in resp.json()["detail"]


def test_run_rejects_lever_count_over_max(client) -> None:
    spec = _valid_spec()
    spec["design_space"]["levers"] = [
        {
            "name": "auto_enrollment.default_deferral_rate",
            "kind": "continuous",
            "bounds": [0.03, 0.08],
        }
    ] * 9
    resp = client.post("/api/optimizer/run", json={"spec": spec, "max_runs": 3})
    assert resp.status_code == 422


def test_run_rejects_dirty_output_dir(client, tmp_path) -> None:
    dirty = tmp_path / "dirty"
    dirty.mkdir()
    (dirty / "leftover.txt").write_text("stale")

    resp = client.post(
        "/api/optimizer/run",
        json={"spec": _valid_spec(), "max_runs": 3, "database_dir": str(dirty)},
    )
    assert resp.status_code == 409


def test_concurrent_runs_same_directory_conflict(client, monkeypatch, tmp_path) -> None:
    gate = threading.Event()
    started = threading.Event()

    def _slow_optimizer(*a, **kw):
        started.set()
        gate.wait(timeout=5.0)
        return _sample_run(), None

    monkeypatch.setattr(optimizer_router, "run_optimizer", _slow_optimizer)
    db_dir = tmp_path / "shared"

    r1 = client.post(
        "/api/optimizer/run",
        json={"spec": _valid_spec(), "max_runs": 3, "database_dir": str(db_dir)},
    )
    assert r1.status_code == 202
    assert started.wait(timeout=2.0)

    r2 = client.post(
        "/api/optimizer/run",
        json={"spec": _valid_spec(), "max_runs": 3, "database_dir": str(db_dir)},
    )
    assert r2.status_code == 409

    gate.set()
    job1 = _await_job(client, r1.json()["run_id"])
    assert job1["status"] == "completed"


def test_run_surfaces_binding_infeasible_constraints(
    client, monkeypatch, tmp_path
) -> None:
    infeasible_run = _sample_run(
        ranked_feasible=(),
        pareto_frontier=None,
        binding_infeasible_constraints=("participation_rate",),
        candidates=(
            Candidate(
                candidate_id="candidate-0000",
                lever_values={"auto_enrollment.default_deferral_rate": 0.05},
                status="infeasible",
                objective_values={"participation_rate": 0.5},
            ),
        ),
    )
    monkeypatch.setattr(
        optimizer_router, "run_optimizer", lambda *a, **kw: (infeasible_run, None)
    )
    resp = client.post(
        "/api/optimizer/run",
        json={
            "spec": _valid_spec(),
            "max_runs": 3,
            "database_dir": str(tmp_path / "db"),
        },
    )
    assert resp.status_code == 202
    job = _await_job(client, resp.json()["run_id"])
    assert job["status"] == "completed"
    assert job["result"]["binding_infeasible_constraints"] == ["participation_rate"]
    assert job["result"]["ranked_feasible"] == []


def test_validate_endpoint_returns_seed_preview_for_valid_spec(client) -> None:
    resp = client.post(
        "/api/optimizer/validate",
        json={"spec": _valid_spec(), "max_runs": 4},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["valid"] is True
    assert body["resolved_spec"] is not None
    assert body["seed_phase_count"] >= 1
    assert len(body["seed_phase_candidates"]) == body["seed_phase_count"]


def test_validate_endpoint_returns_error_for_invalid_spec(client) -> None:
    bad_spec = _valid_spec()
    bad_spec["objective"]["objectives"][0]["metric"] = "not_a_real_metric"
    resp = client.post("/api/optimizer/validate", json={"spec": bad_spec})
    assert resp.status_code == 200
    body = resp.json()
    assert body["valid"] is False
    assert "not_a_real_metric" in body["error"]


def test_validate_endpoint_requires_exactly_one_input(client) -> None:
    resp = client.post("/api/optimizer/validate", json={})
    assert resp.status_code == 200
    assert resp.json()["valid"] is False

    resp = client.post(
        "/api/optimizer/validate",
        json={"spec": _valid_spec(), "spec_yaml": "design_space: {}"},
    )
    assert resp.status_code == 200
    assert resp.json()["valid"] is False


def test_candidate_detail_returns_single_candidate(
    client, monkeypatch, tmp_path
) -> None:
    monkeypatch.setattr(
        optimizer_router, "run_optimizer", lambda *a, **kw: (_sample_run(), None)
    )
    resp = client.post(
        "/api/optimizer/run",
        json={
            "spec": _valid_spec(),
            "max_runs": 3,
            "database_dir": str(tmp_path / "db"),
        },
    )
    run_id = resp.json()["run_id"]
    _await_job(client, run_id)

    detail = client.get(f"/api/optimizer/runs/{run_id}/candidates/candidate-0000")
    assert detail.status_code == 200
    assert detail.json()["status"] == "feasible"

    missing = client.get(f"/api/optimizer/runs/{run_id}/candidates/nope")
    assert missing.status_code == 404


def test_get_run_404_for_unknown_run_id(client) -> None:
    resp = client.get("/api/optimizer/runs/opt_does_not_exist")
    assert resp.status_code == 404


def test_build_failure_maps_to_500_with_logged_exception(
    client, monkeypatch, tmp_path
) -> None:
    def _boom(*a, **kw):
        raise RuntimeError("scenario pool exploded")

    monkeypatch.setattr(optimizer_router, "run_optimizer", _boom)
    resp = client.post(
        "/api/optimizer/run",
        json={
            "spec": _valid_spec(),
            "max_runs": 3,
            "database_dir": str(tmp_path / "db"),
        },
    )
    assert resp.status_code == 202
    job = _await_job(client, resp.json()["run_id"])
    assert job["status"] == "failed"
    assert job["error_status"] == 500
    # Raw exception text is never exposed; only a stable message + error ID.
    assert "scenario pool exploded" not in job["error"]
    assert "error_id:" in job["error"]


def test_workspace_baseline_rejects_census_outside_workspaces_root(tmp_path) -> None:
    from fastapi import HTTPException
    from planalign_api.models.workspace import WorkspaceCreate
    from planalign_api.storage.workspace_storage import WorkspaceStorage

    outside = tmp_path / "outside.parquet"
    outside.write_bytes(b"PAR1dummy")
    storage = WorkspaceStorage(tmp_path / "workspaces")
    ws = storage.create_workspace(
        WorkspaceCreate(name="WS"),
        {"setup": {"census_parquet_path": str(outside)}},
    )

    with pytest.raises(HTTPException) as exc_info:
        optimizer_router._workspace_baseline_path(ws.id, storage)
    assert exc_info.value.status_code == 422
    assert "points outside this workspace" in exc_info.value.detail
    assert str(tmp_path) not in exc_info.value.detail


# ---------------------------------------------------------------------------
# Request size limits (#1353)
# ---------------------------------------------------------------------------


def _discrete_spec(choice_counts: list[int]) -> dict:
    # Levers the baseline config resolves (it has two match tiers).
    names = [
        "employer_match.tier_1_rate",
        "employer_match.tier_2_rate",
        "employer_match.tier_1_cap",
        "employer_match.tier_2_cap",
    ]
    spec = _valid_spec()
    spec["design_space"]["levers"] = [
        {"name": name, "kind": "discrete", "choices": list(range(count))}
        for name, count in zip(names, choice_counts)
    ]
    return spec


def _limited_client(tmp_path: Path, **limits: int) -> TestClient:
    from fastapi import FastAPI

    settings = APISettings(optimizer_runs_root=tmp_path, **limits)
    app = FastAPI()
    app.include_router(optimizer_router.router, prefix="/api")
    app.dependency_overrides[optimizer_router.get_settings] = lambda: settings
    return TestClient(app)


@pytest.mark.parametrize("endpoint", ["validate", "run"])
def test_max_runs_over_server_limit_is_422(tmp_path, endpoint) -> None:
    client = _limited_client(tmp_path, optimizer_max_runs=50)
    resp = client.post(
        f"/api/optimizer/{endpoint}", json={"spec": _valid_spec(), "max_runs": 51}
    )
    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert detail == "max_runs must be at most 50, the server's run limit"


def test_max_runs_setting_defaults_to_200_with_a_ceiling() -> None:
    from pydantic import ValidationError

    assert APISettings().optimizer_max_runs == 200
    assert APISettings(optimizer_max_runs=10_000).optimizer_max_runs == 10_000
    with pytest.raises(ValidationError):
        APISettings(optimizer_max_runs=10_001)


def test_max_runs_at_server_limit_is_accepted(tmp_path, monkeypatch) -> None:
    client = _limited_client(tmp_path, optimizer_max_runs=50)
    monkeypatch.setattr(
        optimizer_router, "run_optimizer", lambda *a, **kw: (_sample_run(), None)
    )
    validated = client.post(
        "/api/optimizer/validate", json={"spec": _valid_spec(), "max_runs": 50}
    )
    assert validated.status_code == 200
    assert validated.json()["valid"] is True
    started = client.post(
        "/api/optimizer/run",
        json={
            "spec": _valid_spec(),
            "max_runs": 50,
            "database_dir": str(tmp_path / "db"),
        },
    )
    assert started.status_code == 202
    assert _await_job(client, started.json()["run_id"])["status"] == "completed"


def test_parallel_is_accepted_and_ignored_up_to_its_bound(
    client, monkeypatch, tmp_path
) -> None:
    seen: list[object] = []

    def _fake(*args, **kwargs):
        seen.append(kwargs.get("parallel"))
        return _sample_run(), None

    monkeypatch.setattr(optimizer_router, "run_optimizer", _fake)
    limit = optimizer_router.MAX_REQUEST_PARALLEL
    started = client.post(
        "/api/optimizer/run",
        json={
            "spec": _valid_spec(),
            "max_runs": 3,
            "parallel": limit,
            "database_dir": str(tmp_path / "db"),
        },
    )
    assert started.status_code == 202
    assert _await_job(client, started.json()["run_id"])["status"] == "completed"
    assert seen == [1]
    too_many = client.post(
        "/api/optimizer/run",
        json={"spec": _valid_spec(), "max_runs": 3, "parallel": limit + 1},
    )
    assert too_many.status_code == 422


def test_validate_preview_is_a_prefix_of_the_seed_phase(tmp_path, monkeypatch) -> None:
    from planalign_optimizer.design_space import sample_candidates
    from planalign_optimizer.models import OptimizerSpec

    client = _limited_client(tmp_path, optimizer_max_runs=1_000)
    resp = client.post(
        "/api/optimizer/validate", json={"spec": _valid_spec(), "max_runs": 1_000}
    )
    assert resp.status_code == 200
    body = resp.json()
    cap = optimizer_router.OPTIMIZER_PREVIEW_MAX_CANDIDATES
    assert body["seed_phase_count"] == 600
    space = OptimizerSpec.model_validate(_valid_spec()).design_space
    expected = sample_candidates(space, 600, seed=0)[:cap]
    assert body["seed_phase_candidates"] == expected


def test_default_max_runs_preview_is_complete(client) -> None:
    resp = client.post(
        "/api/optimizer/validate", json={"spec": _valid_spec(), "max_runs": 200}
    )
    body = resp.json()
    assert body["seed_phase_count"] == 120
    assert len(body["seed_phase_candidates"]) == 120


def test_preview_at_the_setting_ceiling_is_fast(tmp_path) -> None:
    client = _limited_client(tmp_path, optimizer_max_runs=10_000)
    started = time.perf_counter()
    resp = client.post(
        "/api/optimizer/validate", json={"spec": _valid_spec(), "max_runs": 10_000}
    )
    assert resp.status_code == 200
    assert resp.json()["seed_phase_count"] == 6_000
    assert len(resp.json()["seed_phase_candidates"]) == 200
    assert time.perf_counter() - started < 5.0


def test_lever_over_choice_limit_is_rejected(client) -> None:
    spec = _discrete_spec([101])
    validated = client.post(
        "/api/optimizer/validate", json={"spec": spec, "max_runs": 20}
    )
    assert validated.status_code == 200
    assert validated.json()["valid"] is False
    assert "declares 101 choices" in validated.json()["error"]
    started = client.post("/api/optimizer/run", json={"spec": spec, "max_runs": 20})
    assert started.status_code == 422
    assert "declares 101 choices" in started.json()["detail"]


def test_large_discrete_grid_previews_without_enumerating_it(
    client, monkeypatch
) -> None:
    import itertools

    def _no_product(*args: object) -> object:
        raise AssertionError("the discrete grid must not be enumerated")

    monkeypatch.setattr(itertools, "product", _no_product)
    resp = client.post(
        "/api/optimizer/validate",
        json={"spec": _discrete_spec([100] * 4), "max_runs": 20},
    )
    body = resp.json()
    assert body["valid"] is True, body["error"]
    assert len(body["seed_phase_candidates"]) == 12


def test_spec_yaml_length_is_bounded(client) -> None:
    limit = optimizer_router.MAX_SPEC_YAML_CHARS
    resp = client.post("/api/optimizer/validate", json={"spec_yaml": "#" * (limit + 1)})
    assert resp.status_code == 422


def test_spec_yaml_aliases_are_rejected(client) -> None:
    resp = client.post(
        "/api/optimizer/validate",
        json={"spec_yaml": "a: &a [x, x]\nb: [*a, *a]\n"},
    )
    assert resp.status_code == 200
    assert resp.json()["valid"] is False
    assert "anchors or aliases" in resp.json()["error"]


@pytest.mark.parametrize("name", ["flow_sequence", "block_sequence", "mixed_flow"])
def test_deep_spec_yaml_is_invalid_not_500(client, name) -> None:
    from tests.test_optimizer_spec_io import DEEP_YAML

    started = time.perf_counter()
    resp = client.post("/api/optimizer/validate", json={"spec_yaml": DEEP_YAML[name]})
    assert resp.status_code == 200
    assert resp.json()["valid"] is False
    assert "nested more than" in resp.json()["error"]
    assert time.perf_counter() - started < 10.0


@pytest.mark.parametrize("endpoint", ["validate", "run"])
def test_request_body_over_1_mib_is_413(client, endpoint) -> None:
    padding = "x" * (1024 * 1024)
    resp = client.post(
        f"/api/optimizer/{endpoint}",
        json={"spec": {"pad": padding}, "max_runs": 3},
    )
    assert resp.status_code == 413


def test_request_body_without_a_length_is_rejected(client) -> None:
    def _chunks():
        yield b'{"spec": {}, '
        yield b'"max_runs": 3}'

    resp = client.post(
        "/api/optimizer/validate",
        content=_chunks(),
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 411


def test_request_body_under_1_mib_is_accepted(client) -> None:
    resp = client.post(
        "/api/optimizer/validate",
        json={"spec": _valid_spec(), "max_runs": 3},
    )
    assert resp.status_code == 200
    assert resp.json()["valid"] is True


def test_spec_yaml_with_lone_surrogate_is_invalid_not_500(client) -> None:
    resp = client.post(
        "/api/optimizer/validate",
        content=b'{"spec_yaml": "a: \\ud800"}',
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 200
    assert resp.json()["valid"] is False
