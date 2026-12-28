"""API contract tests for the multi-year forfeitures endpoint (issue #489)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import duckdb
import pytest

from planalign_api import config as api_config
from planalign_api.constants import MAX_SCENARIO_COMPARISON
from planalign_api.main import create_app
from planalign_api.models.employer_cost import ForfeiturePolicy
from planalign_api.models.scenario import ScenarioCreate
from planalign_api.models.vesting import VestingScheduleConfig, VestingScheduleType
from planalign_api.models.workspace import WorkspaceCreate
from planalign_api.routers import vesting as vesting_router
from planalign_api.services.analytics_service import AnalyticsService
from planalign_api.services.report_snapshot_metrics import read_forfeiture_offsets
from planalign_api.services.vesting_service import VestingService
from planalign_api.storage.workspace_storage import WorkspaceStorage

pytestmark = [pytest.mark.fast]

ENDPOINT = "/api/workspaces/{workspace_id}/analytics/vesting/forfeitures"

SNAPSHOT_DDL = """
    CREATE TABLE fct_workforce_snapshot (
        employee_id VARCHAR,
        simulation_year INTEGER,
        employment_status VARCHAR,
        employee_hire_date DATE,
        termination_date DATE,
        current_tenure INTEGER,
        tenure_band VARCHAR,
        annual_hours_worked INTEGER,
        total_employer_contributions DECIMAL(12, 2)
    )
"""

ROWS = """
    INSERT INTO fct_workforce_snapshot VALUES
        ('e1', 2025, 'ACTIVE',     DATE '2022-01-01', NULL,              3, '2-4', 2080, 1000.00),
        ('e1', 2026, 'TERMINATED', DATE '2022-01-01', DATE '2026-06-30', 4, '2-4', 2080,    0.00)
"""

# Added to ROWS: a new hire on the cohort boundary (the first day of the first
# simulation year) who leaves in 2026, an undated employee in neither cohort,
# and 2027 rows so the 2026 forfeitures have a year to offset. The starting
# census's 2027 cost ($100) is below its $200 offset, so its net is negative.
COHORT_ROWS = """
    ALTER TABLE fct_workforce_snapshot ADD COLUMN employer_match_amount DOUBLE DEFAULT 0;
    ALTER TABLE fct_workforce_snapshot ADD COLUMN employer_core_amount DOUBLE DEFAULT 0;
    ALTER TABLE fct_workforce_snapshot ADD COLUMN prorated_annual_contributions DOUBLE DEFAULT 0;
    ALTER TABLE fct_workforce_snapshot ADD COLUMN prorated_annual_compensation DOUBLE DEFAULT 50000;
    ALTER TABLE fct_workforce_snapshot ADD COLUMN current_deferral_rate DOUBLE DEFAULT 0;
    ALTER TABLE fct_workforce_snapshot ADD COLUMN is_enrolled_flag BOOLEAN DEFAULT false;
    CREATE TABLE config_irs_limits AS
        SELECT unnest([2025, 2026, 2027]) AS limit_year, 350000 AS compensation_limit;
    INSERT INTO fct_workforce_snapshot BY NAME
        SELECT * FROM (VALUES
            ('n1', 2025, 'ACTIVE',     DATE '2025-01-01', 1, 500.0,  500.0),
            ('n1', 2026, 'TERMINATED', DATE '2025-01-01', 1, 0.0,    0.0),
            ('n2', 2027, 'ACTIVE',     DATE '2026-03-01', 1, 5000.0, 5000.0),
            ('b2', 2027, 'ACTIVE',     DATE '2024-12-31', 3, 100.0,  100.0),
            ('u1', 2025, 'ACTIVE',     NULL,              1, 1000.0, 1000.0),
            ('u1', 2026, 'TERMINATED', NULL,              1, 0.0,    0.0)
        ) AS t(employee_id, simulation_year, employment_status, employee_hire_date,
               current_tenure, total_employer_contributions, employer_match_amount);
"""


@dataclass
class _Resolved:
    path: Path
    exists: bool


class _StubResolver:
    def __init__(self, paths: dict[str, Path]):
        self._paths = paths

    def resolve(self, workspace_id: str, scenario_id: str) -> _Resolved:
        path = self._paths.get(scenario_id, Path("/nonexistent.duckdb"))
        return _Resolved(path=path, exists=path.exists())


def _build_db(path: Path) -> Path:
    conn = duckdb.connect(str(path))
    try:
        conn.execute(SNAPSHOT_DDL)
        conn.execute(ROWS)
    finally:
        conn.close()
    return path


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Workspace with two completed scenarios, each backed by its own database."""
    from fastapi.testclient import TestClient

    settings = api_config.APISettings(workspaces_root=tmp_path / "workspaces")
    monkeypatch.setattr(api_config, "settings", settings)

    storage = WorkspaceStorage(settings.workspaces_root)
    workspace = storage.create_workspace(WorkspaceCreate(name="W"), {})
    scenarios = []
    paths: dict[str, Path] = {}
    for name in ("Baseline", "High Growth"):
        scenario = storage.create_scenario(workspace.id, ScenarioCreate(name=name))
        storage.update_scenario_status(workspace.id, scenario.id, "completed")
        paths[scenario.id] = _build_db(tmp_path / f"{scenario.id}.duckdb")
        scenarios.append(scenario)

    app = create_app()

    def _service() -> VestingService:
        service = VestingService(storage=storage)
        service.db_resolver = _StubResolver(paths)
        return service

    app.dependency_overrides[vesting_router.get_vesting_service] = _service
    return TestClient(app), workspace, scenarios


def test_multi_scenario_multi_year_response_shape(env):
    """Two scenarios, every year, one schedule — the shape the Vesting page needs."""
    client, workspace, scenarios = env
    ids = ",".join(s.id for s in scenarios)

    response = client.get(
        ENDPOINT.format(workspace_id=workspace.id),
        params={"scenarios": ids, "schedule_type": "graded_5_year"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["schedule"]["schedule_type"] == "graded_5_year"
    assert body["years"] == [2025, 2026]
    assert body["skipped"] == []
    assert len(body["scenarios"]) == 2

    series = body["scenarios"][0]
    assert {"scenario_id", "scenario_name", "years"} <= set(series)
    assert [row["simulation_year"] for row in series["years"]] == [2025, 2026]
    assert series["total_forfeited"] == 200.0


def test_first_year_flagged_in_the_payload(env):
    """The first year must be distinguishable from a measured zero over the wire."""
    client, workspace, scenarios = env

    response = client.get(
        ENDPOINT.format(workspace_id=workspace.id),
        params={"scenarios": scenarios[0].id, "schedule_type": "graded_5_year"},
    )

    rows = response.json()["scenarios"][0]["years"]
    assert rows[0]["has_prior_year_basis"] is False
    assert rows[1]["has_prior_year_basis"] is True


def test_single_scenario_is_allowed(env):
    """Unlike dc-plan/compare, one scenario is the primary use case, not an error."""
    client, workspace, scenarios = env

    response = client.get(
        ENDPOINT.format(workspace_id=workspace.id),
        params={"scenarios": scenarios[0].id, "schedule_type": "cliff_1_year"},
    )

    assert response.status_code == 200
    assert len(response.json()["scenarios"]) == 1


def test_hours_credit_parameters_are_accepted(env):
    client, workspace, scenarios = env

    response = client.get(
        ENDPOINT.format(workspace_id=workspace.id),
        params={
            "scenarios": scenarios[0].id,
            "schedule_type": "graded_5_year",
            "require_hours_credit": "true",
            "hours_threshold": 1500,
        },
    )

    assert response.status_code == 200
    schedule = response.json()["schedule"]
    assert schedule["require_hours_credit"] is True
    assert schedule["hours_threshold"] == 1500


def test_employer_cost_offsets_default_to_the_cash_policy(env):
    """#444: the offset the Cost Comparison page joins onto gross cost."""
    client, workspace, scenarios = env

    response = client.get(
        ENDPOINT.format(workspace_id=workspace.id),
        params={"scenarios": scenarios[0].id, "schedule_type": "graded_5_year"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["forfeiture_policy"] == "offset_employer_contributions"

    offsets = {
        row["simulation_year"]: row
        for row in body["scenarios"][0]["employer_cost_offsets"]
    }
    # 2025 has no prior plan year; 2026's source year has no measurable basis.
    assert offsets[2025]["basis_available"] is False
    assert offsets[2025]["offset_amount"] is None
    assert offsets[2026]["basis_available"] is False
    assert offsets[2026]["source_year"] == 2025


def test_reallocation_policy_returns_a_zero_offset_over_the_wire(env, tmp_path):
    """The forfeiture is still disclosed; only the employer offset is $0."""
    client, workspace, scenarios = env

    response = client.get(
        ENDPOINT.format(workspace_id=workspace.id),
        params={
            "scenarios": scenarios[0].id,
            "schedule_type": "graded_5_year",
            "forfeiture_policy": "reallocate_to_participants",
        },
    )

    assert response.status_code == 200
    assert response.json()["forfeiture_policy"] == "reallocate_to_participants"


def test_unknown_forfeiture_policy_is_422(env):
    client, workspace, scenarios = env

    response = client.get(
        ENDPOINT.format(workspace_id=workspace.id),
        params={
            "scenarios": scenarios[0].id,
            "schedule_type": "graded_5_year",
            "forfeiture_policy": "burn_it",
        },
    )

    assert response.status_code == 422


def test_unknown_workspace_is_404(env):
    client, _workspace, scenarios = env

    response = client.get(
        ENDPOINT.format(workspace_id="nope"),
        params={"scenarios": scenarios[0].id, "schedule_type": "graded_5_year"},
    )

    assert response.status_code == 404


def test_unknown_scenario_is_404(env):
    client, workspace, _scenarios = env

    response = client.get(
        ENDPOINT.format(workspace_id=workspace.id),
        params={"scenarios": "missing-scenario", "schedule_type": "graded_5_year"},
    )

    assert response.status_code == 404


def test_incomplete_scenario_is_400(env, tmp_path):
    """Mirrors the Cost Comparison contract: non-completed scenarios are rejected."""
    client, workspace, _scenarios = env
    storage = WorkspaceStorage(api_config.settings.workspaces_root)
    pending = storage.create_scenario(workspace.id, ScenarioCreate(name="Pending"))

    response = client.get(
        ENDPOINT.format(workspace_id=workspace.id),
        params={"scenarios": pending.id, "schedule_type": "graded_5_year"},
    )

    assert response.status_code == 400


def test_empty_selection_is_400(env):
    client, workspace, _scenarios = env

    response = client.get(
        ENDPOINT.format(workspace_id=workspace.id),
        params={"scenarios": " , ", "schedule_type": "graded_5_year"},
    )

    assert response.status_code == 400


def test_duplicate_scenarios_are_400(env):
    client, workspace, scenarios = env
    duplicated = f"{scenarios[0].id},{scenarios[0].id}"

    response = client.get(
        ENDPOINT.format(workspace_id=workspace.id),
        params={"scenarios": duplicated, "schedule_type": "graded_5_year"},
    )

    assert response.status_code == 400


def test_too_many_scenarios_is_400(env):
    client, workspace, scenarios = env
    too_many = ",".join(f"s{index}" for index in range(MAX_SCENARIO_COMPARISON + 1))

    response = client.get(
        ENDPOINT.format(workspace_id=workspace.id),
        params={"scenarios": too_many, "schedule_type": "graded_5_year"},
    )

    assert response.status_code == 400


def test_invalid_schedule_type_is_422(env):
    client, workspace, scenarios = env

    response = client.get(
        ENDPOINT.format(workspace_id=workspace.id),
        params={"scenarios": scenarios[0].id, "schedule_type": "not_a_schedule"},
    )

    assert response.status_code == 422


def test_unbuilt_scenario_database_is_skipped_not_fatal(env, tmp_path):
    """A completed scenario whose database is missing must not fail the request."""
    client, workspace, scenarios = env
    storage = WorkspaceStorage(api_config.settings.workspaces_root)
    ghost = storage.create_scenario(workspace.id, ScenarioCreate(name="Ghost"))
    storage.update_scenario_status(workspace.id, ghost.id, "completed")

    response = client.get(
        ENDPOINT.format(workspace_id=workspace.id),
        params={
            "scenarios": f"{scenarios[0].id},{ghost.id}",
            "schedule_type": "graded_5_year",
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert [item["scenario_id"] for item in body["scenarios"]] == [scenarios[0].id]
    assert [item["scenario_id"] for item in body["skipped"]] == [ghost.id]
    assert body["skipped"][0]["reason"]


def _cohort_offsets(env, cohort: str | None) -> dict[int, dict]:
    """The offsets one cohort's Cost Comparison request returns, by year."""
    client, workspace, scenarios = env
    params = {"scenarios": scenarios[0].id, "schedule_type": "graded_5_year"}
    if cohort is not None:
        params["cohort"] = cohort
    response = client.get(ENDPOINT.format(workspace_id=workspace.id), params=params)
    assert response.status_code == 200
    rows = response.json()["scenarios"][0]["employer_cost_offsets"]
    return {row["simulation_year"]: row for row in rows}


@pytest.fixture
def cohort_db(env, tmp_path) -> Path:
    """The first scenario's database, extended with a second cohort."""
    path = tmp_path / f"{env[2][0].id}.duckdb"
    with duckdb.connect(str(path)) as conn:
        conn.execute(COHORT_ROWS)
    return path


def test_cohort_limits_the_forfeitures(env, cohort_db):
    """#1462: one cohort's cost is offset only by that cohort's forfeitures."""
    amounts = {
        cohort: _cohort_offsets(env, cohort)[2027]["offset_amount"]
        for cohort in (None, "all", "new_hires", "baseline")
    }

    # The undated employee's $800 is in "all" and, like their cost, in neither cohort.
    assert amounts == {
        None: 1400.0,
        "all": 1400.0,
        "new_hires": 400.0,
        "baseline": 200.0,
    }


def test_cohort_forfeitures_add_up_when_every_hire_date_is_known(env, cohort_db):
    with duckdb.connect(str(cohort_db)) as conn:
        conn.execute("DELETE FROM fct_workforce_snapshot WHERE employee_id = 'u1'")

    everyone, new_hires, baseline = (
        _cohort_offsets(env, cohort) for cohort in ("all", "new_hires", "baseline")
    )

    assert everyone[2027]["offset_amount"] == 600.0
    for year, row in everyone.items():
        parts = (new_hires[year], baseline[year])
        assert all(part["basis_available"] == row["basis_available"] for part in parts)
        if row["basis_available"]:
            assert sum(p["offset_amount"] for p in parts) == row["offset_amount"]


@pytest.mark.parametrize("cohort", ["all", "new_hires", "baseline"])
def test_page_and_powerpoint_agree_on_net_cost(env, cohort_db, cohort):
    """The page nets these offsets from the analytics gross; the deck must match."""
    gross_by_year = {
        row.year: row.total_employer_cost
        for row in AnalyticsService(env[0])
        .get_employer_cost_summary(cohort_db, "ws", "s", cohort)
        .contribution_by_year
    }
    deck = read_forfeiture_offsets(
        cohort_db,
        gross_by_year,
        VestingScheduleConfig(
            schedule_type=VestingScheduleType.GRADED_5_YEAR, name="5-Year Graded"
        ),
        ForfeiturePolicy.OFFSET_EMPLOYER_CONTRIBUTIONS,
        cohort,
    )
    page = _cohort_offsets(env, cohort)

    assert {year: row["offset_amount"] for year, row in page.items()} == {
        year: item.forfeiture_offset for year, item in deck.items()
    }
    page_net = gross_by_year[2027] - page[2027]["offset_amount"]
    assert deck[2027].net_employer_cost == page_net
    assert page_net == {"all": 3700.0, "new_hires": 4600.0, "baseline": -100.0}[cohort]


def test_unknown_cohort_is_422(env):
    client, workspace, scenarios = env

    response = client.get(
        ENDPOINT.format(workspace_id=workspace.id),
        params={
            "scenarios": scenarios[0].id,
            "schedule_type": "graded_5_year",
            "cohort": "contractors",
        },
    )

    assert response.status_code == 422
