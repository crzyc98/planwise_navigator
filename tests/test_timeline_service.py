"""Fast contract tests for the employee timeline service."""

from pathlib import Path

import pytest

from planalign_api.services.database_path_resolver import ResolvedDatabasePath
from planalign_api.services.timeline_service import TimelineService

pytest_plugins = ["tests.fixtures.database"]


class _Resolver:
    def __init__(self, path: Path) -> None:
        self.path = path

    def resolve(self, workspace_id: str, scenario_id: str) -> ResolvedDatabasePath:
        return ResolvedDatabasePath(path=self.path, source="scenario")


@pytest.fixture
def service(timeline_db: Path) -> TimelineService:
    return TimelineService(object(), _Resolver(timeline_db))  # type: ignore[arg-type]


@pytest.mark.fast
def test_timeline_merges_orders_and_paginates_stably(service: TimelineService) -> None:
    first = service.get_timeline("ws", "scenario", "  emp_a  ", years=2)
    second = service.get_timeline("ws", "scenario", "EMP_A", years=2)

    assert first.employee_id == "EMP_A"
    assert first.available_years == [2025, 2026, 2027]
    assert [year.simulation_year for year in first.years] == [2025, 2026]
    assert [event.event_id for year in first.years for event in year.events] == [
        "e-hire",
        "e-elig",
        "e-enroll",
        "m-2025",
        "e-escalate",
        "e-raise",
        "m-2026",
    ]
    assert first.years == second.years
    assert first.years[0].state is not None
    assert first.employee is not None
    assert first.employee.employee_ssn == "***-**-0001"


@pytest.mark.fast
def test_event_only_and_snapshot_only_years(service: TimelineService) -> None:
    event_only = service.get_timeline("ws", "scenario", "EMP_A", start_year=2027)
    snapshot_only = service.get_timeline("ws", "scenario", "emp_b")

    assert event_only.years[0].state is None
    assert snapshot_only.employee is not None
    assert all(
        not year.events and year.state is not None for year in snapshot_only.years
    )


@pytest.mark.fast
def test_unknown_employee_has_domain_not_found_response(
    service: TimelineService,
) -> None:
    result = service.get_timeline("ws", "scenario", "missing")
    assert result.employee is None
    assert result.available_years == []
    assert result.years == []


@pytest.mark.fast
def test_search_composes_filters_and_paginates(service: TimelineService) -> None:
    autocomplete = service.search_employees("ws", "scenario", q=" emp_")
    filtered = service.search_employees(
        "ws",
        "scenario",
        status="terminated",
        year=2026,
        enrolled=False,
        has_escalations=False,
        page=1,
        page_size=1,
    )

    assert {row.employee_id for row in autocomplete.results} == {"EMP_A", "EMP_B"}
    assert filtered.total == 1
    assert filtered.results[0].employee_id == "EMP_B"
    assert filtered.page_size == 1


@pytest.mark.fast
def test_legacy_archive_sources_remain_unverified(service: TimelineService) -> None:
    state = service.get_timeline("ws", "scenario", "EMP_A").years[0].state
    assert state.contribution_source_policy == "legacy_unverified"
    assert state.mandatory_roth_status == "not_evaluated"
    assert state.prior_year_employer_fica_wages is None
    assert "stored amounts are unchanged" in state.contribution_source_assumptions


@pytest.mark.fast
def test_timeline_reads_stored_source_evidence(
    service: TimelineService, timeline_db: Path
) -> None:
    import duckdb

    with duckdb.connect(str(timeline_db)) as connection:
        connection.execute(
            "ALTER TABLE fct_workforce_snapshot ADD COLUMN contribution_source_policy VARCHAR DEFAULT 'assumed_split'"
        )
        connection.execute(
            "ALTER TABLE fct_workforce_snapshot ADD COLUMN mandatory_roth_status VARCHAR DEFAULT 'unresolved_wages'"
        )
    state = service.get_timeline("ws", "scenario", "EMP_A").years[0].state
    assert state.contribution_source_policy == "assumed_split"
    assert state.mandatory_roth_status == "unresolved_wages"


@pytest.mark.fast
def test_null_audit_columns_in_older_rows_remain_unverified(
    service: TimelineService, timeline_db: Path
) -> None:
    import duckdb

    with duckdb.connect(str(timeline_db)) as connection:
        connection.execute(
            "ALTER TABLE fct_workforce_snapshot ADD COLUMN contribution_source_policy VARCHAR"
        )
        connection.execute(
            "ALTER TABLE fct_workforce_snapshot ADD COLUMN mandatory_roth_status VARCHAR"
        )
    state = service.get_timeline("ws", "scenario", "EMP_A").years[0].state
    assert state.contribution_source_policy == "legacy_unverified"
    assert state.mandatory_roth_status == "not_evaluated"


@pytest.mark.fast
def test_legacy_database_without_eligibility_columns_loads_and_omits_fields(
    service: TimelineService,
) -> None:
    """Databases created before #1424/#1425 lack eligible_for_core/match and int_employer_eligibility."""
    state = service.get_timeline("ws", "scenario", "EMP_A").years[0].state
    assert state is not None
    assert state.eligible_for_core is None
    assert state.core_eligibility_reason is None
    assert state.eligible_for_match is None
    assert state.match_eligibility_reason is None


@pytest.mark.fast
def test_timeline_shows_core_and_match_eligibility_and_exclusion_reasons(
    service: TimelineService, timeline_db: Path
) -> None:
    import duckdb

    with duckdb.connect(str(timeline_db)) as connection:
        connection.execute(
            "ALTER TABLE fct_workforce_snapshot ADD COLUMN eligible_for_core BOOLEAN"
        )
        connection.execute(
            "ALTER TABLE fct_workforce_snapshot ADD COLUMN eligible_for_match BOOLEAN"
        )
        connection.execute(
            "UPDATE fct_workforce_snapshot SET eligible_for_core = FALSE, eligible_for_match = TRUE "
            "WHERE employee_id = 'EMP_A' AND simulation_year = 2025"
        )
        connection.execute(
            "UPDATE fct_workforce_snapshot SET eligible_for_core = TRUE, eligible_for_match = FALSE "
            "WHERE employee_id = 'EMP_A' AND simulation_year = 2026"
        )
        connection.execute("""
            CREATE TABLE int_employer_eligibility (
                employee_id VARCHAR,
                simulation_year INTEGER,
                core_eligibility_reason VARCHAR,
                match_eligibility_reason VARCHAR
            )
            """)
        connection.executemany(
            "INSERT INTO int_employer_eligibility VALUES (?, ?, ?, ?)",
            [
                (
                    "EMP_A",
                    2025,
                    "hired_before_cutoff",
                    "backward_compatibility_simple_rule",
                ),
                ("EMP_A", 2026, "eligible", "hired_before_cutoff"),
            ],
        )

    timeline = service.get_timeline("ws", "scenario", "EMP_A", years=2)
    y2025 = timeline.years[0].state
    y2026 = timeline.years[1].state
    assert y2025 is not None and y2026 is not None

    assert y2025.eligible_for_core is False
    assert y2025.core_eligibility_reason == "hired_before_cutoff"
    # Eligible for match: simple-rule tag must not surface as an exclusion reason.
    assert y2025.eligible_for_match is True
    assert y2025.match_eligibility_reason is None

    assert y2026.eligible_for_core is True
    assert y2026.core_eligibility_reason is None
    assert y2026.eligible_for_match is False
    assert y2026.match_eligibility_reason == "hired_before_cutoff"


@pytest.mark.fast
def test_timeline_handles_partial_eligibility_schema_without_core_reason(
    service: TimelineService, timeline_db: Path
) -> None:
    import duckdb

    with duckdb.connect(str(timeline_db)) as connection:
        connection.execute(
            "ALTER TABLE fct_workforce_snapshot ADD COLUMN eligible_for_match BOOLEAN DEFAULT FALSE"
        )
        connection.execute("""
            CREATE TABLE int_employer_eligibility (
                employee_id VARCHAR,
                simulation_year INTEGER,
                match_eligibility_reason VARCHAR
            )
            """)
        connection.execute(
            "INSERT INTO int_employer_eligibility VALUES ('EMP_A', 2025, 'insufficient_hours')"
        )

    state = service.get_timeline("ws", "scenario", "EMP_A").years[0].state
    assert state is not None
    assert state.eligible_for_core is None
    assert state.core_eligibility_reason is None
    assert state.eligible_for_match is False
    assert state.match_eligibility_reason == "insufficient_hours"
