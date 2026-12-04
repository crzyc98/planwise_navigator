"""Tests for simulation start concurrency guards."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import BackgroundTasks, HTTPException

from planalign_api.models.simulation import RunRequest, SimulationRun
from planalign_api.routers import simulations


@pytest.fixture
def simulation_start(monkeypatch, tmp_path):
    """Set up a startable scenario and synchronous endpoint dependencies."""
    scenario = SimpleNamespace(id="scenario-123", status="not_run")
    workspace = SimpleNamespace(id="workspace-123")
    storage = MagicMock()
    storage.get_merged_config.return_value = {
        "simulation": {"start_year": 2025, "end_year": 2027}
    }
    storage.get_scenario.return_value = scenario
    storage._scenario_path.return_value = tmp_path / "scenario-123"
    monkeypatch.setattr(simulations, "_active_runs", {})
    monkeypatch.setattr(
        simulations,
        "_find_scenario_and_workspace",
        lambda storage, scenario_id: (workspace, scenario),
    )
    return scenario, storage, MagicMock()


def _start(storage, service):
    return simulations.start_simulation(
        "scenario-123", RunRequest(), BackgroundTasks(), storage, service
    )


def test_start_rejects_scenario_with_queued_run(simulation_start):
    """Queued runs reserve a scenario before the background task starts."""
    scenario, storage, service = simulation_start
    scenario.status = "queued"

    with pytest.raises(HTTPException) as exc_info:
        _start(storage, service)

    assert exc_info.value.status_code == 409
    storage.update_scenario_status.assert_not_called()


def test_overlapping_starts_accept_at_most_one_run(simulation_start):
    """The check-and-reserve section admits only one run per scenario."""
    _, storage, service = simulation_start

    def start_once(_):
        try:
            return _start(storage, service)
        except HTTPException as exc:
            return exc

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(start_once, range(2)))

    assert sum(isinstance(result, SimulationRun) for result in results) == 1
    conflicts = [result for result in results if isinstance(result, HTTPException)]
    assert len(conflicts) == 1
    assert conflicts[0].status_code == 409
    assert storage.update_scenario_status.call_count == 1


@pytest.mark.parametrize("previous_status", ["completed", "failed", "cancelled"])
def test_start_allows_terminal_previous_runs(simulation_start, previous_status):
    """Terminal run records do not block a new simulation."""
    scenario, storage, service = simulation_start
    scenario.status = previous_status
    simulations._active_runs["previous-run"] = SimulationRun(
        id="previous-run",
        scenario_id="scenario-123",
        status=previous_status,
        started_at=datetime.now(timezone.utc),
    )

    run = _start(storage, service)

    assert run.status == "pending"
    storage.update_scenario_status.assert_called_once_with(
        "workspace-123", "scenario-123", "queued", run.id
    )


def test_terminal_registry_entries_are_evicted_and_registry_stays_bounded(
    simulation_start,
):
    """Terminal state is persisted elsewhere and does not accumulate in memory."""
    for index in range(500):
        run = SimulationRun(
            id=f"run-{index}",
            scenario_id="scenario-123",
            status="pending",
            started_at=datetime.now(timezone.utc),
        )
        simulations._register_active_run(run)
        simulations.update_run_status(run.id, status="completed")

    assert simulations._active_runs == {}
    assert simulations.get_active_runs() == []


def test_status_uses_persisted_terminal_state_after_registry_eviction(
    simulation_start,
):
    """Eviction cannot erase the terminal status exposed by durable storage."""
    scenario, storage, _ = simulation_start
    scenario.status = "completed"
    scenario.last_run_id = "run-1"
    scenario.last_run_at = datetime.now(timezone.utc)
    simulations._register_active_run(
        SimulationRun(
            id="run-1",
            scenario_id="scenario-123",
            status="running",
            started_at=scenario.last_run_at,
        )
    )
    simulations.update_run_status("run-1", status="completed")

    result = simulations.get_run_status("scenario-123", storage)

    assert result.status == "completed"
    assert result.id == "run-1"
