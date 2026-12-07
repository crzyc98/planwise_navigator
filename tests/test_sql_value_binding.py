"""Values and file paths reach DuckDB as bound parameters (#1348).

Each changed SQL site is run with a value or path that contains a single quote
and must treat it as data.
"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator
from unittest.mock import MagicMock

import duckdb
import pandas as pd
import pytest

from planalign_core.sql_identifiers import SQLSecurityError, validate_column_name

pytestmark = pytest.mark.fast

QUOTED = "o'brien"


@pytest.mark.parametrize("name", ["employee_id", "_col1", "A"])
def test_identifier_accepts_ascii_names(name: str) -> None:
    assert validate_column_name(name) == name


@pytest.mark.parametrize(
    "name", ["employee_id\n", "employé_id", "ｅｍｐ", "col٣", "a-b", "1col", " a"]
)
def test_identifier_rejects_newline_and_non_ascii(name: str) -> None:
    with pytest.raises(SQLSecurityError):
        validate_column_name(name)


def _workforce_db() -> duckdb.DuckDBPyConnection:
    conn = duckdb.connect(":memory:")
    conn.execute(
        "CREATE TABLE fct_workforce_snapshot (employee_id VARCHAR, tenure_years"
        " DOUBLE, age DOUBLE, department VARCHAR, annual_compensation DOUBLE,"
        " simulation_year INTEGER, scenario_id VARCHAR, is_active BOOLEAN)"
    )
    conn.execute(
        "CREATE TABLE fct_yearly_events (employee_id VARCHAR, scenario_id VARCHAR,"
        " simulation_year INTEGER, event_type VARCHAR)"
    )
    conn.execute(
        "INSERT INTO fct_workforce_snapshot VALUES"
        " ('E1', 10, 40, 'ops', 90000, 2026, ?, true),"
        " ('E2', 10, 40, 'ops', 90000, 2026, 'other', true)",
        [QUOTED],
    )
    conn.execute(
        "INSERT INTO fct_yearly_events VALUES ('E1', ?, 2026, 'hire')", [QUOTED]
    )
    return conn


def test_sabbatical_eligibility_binds_scenario_id() -> None:
    from planalign_orchestrator.generators.base import EventContext
    from planalign_orchestrator.generators.sabbatical import SabbaticalEventGenerator

    conn = _workforce_db()
    db_manager = MagicMock()
    db_manager.execute_with_retry.side_effect = lambda query: query(conn)
    context = EventContext(
        simulation_year=2026,
        scenario_id=QUOTED,
        plan_design_id="default",
        random_seed=42,
        dbt_runner=MagicMock(),
        db_manager=db_manager,
        config=MagicMock(),
    )
    eligible = SabbaticalEventGenerator().get_eligible_employees(context)
    assert [row["employee_id"] for row in eligible] == ["E1"]


def _wrapper(conn: duckdb.DuckDBPyConnection) -> Any:
    @contextmanager
    def get_connection() -> Iterator[duckdb.DuckDBPyConnection]:
        yield conn

    wrapper = MagicMock()
    wrapper.db.get_connection = get_connection
    return wrapper


@pytest.mark.parametrize(
    ("event_type", "expected"),
    [("hire", 1), ("hire' OR '1'='1", 0), (None, 1)],
)
def test_analyze_event_filter_is_bound(event_type: str | None, expected: int) -> None:
    from planalign_cli.commands.analyze import _get_event_data

    rows = _get_event_data(_wrapper(_workforce_db()), 2026, event_type)
    assert len(rows) == expected


def test_seed_load_reads_a_path_with_a_quote(tmp_path: Path) -> None:
    from planalign_orchestrator.init_database import DatabaseInitializer

    seeds = tmp_path / f"{QUOTED} seeds"
    seeds.mkdir()
    (seeds / "comp_levers.csv").write_text("lever,value\nmerit,0.03\n")
    initializer = DatabaseInitializer(db_path=tmp_path / "init.duckdb")
    initializer.seeds_dir = seeds
    conn = duckdb.connect(":memory:")
    conn.execute("CREATE TABLE stg_comp_levers (lever VARCHAR, value DOUBLE)")
    initializer.load_seed_data(conn)
    assert conn.execute("SELECT * FROM stg_comp_levers").fetchall() == [("merit", 0.03)]


def test_import_service_reads_and_writes_paths_with_a_quote(tmp_path: Path) -> None:
    from planalign_api.services.import_service import ImportService

    service = ImportService(workspaces_root=tmp_path / f"{QUOTED} workspaces")
    source = service._source_parquet_path("ws-test", "imp-1")
    source.parent.mkdir(parents=True)
    conn = duckdb.connect(":memory:")
    conn.register("_src", pd.DataFrame({"a": ["1", "2", "3"]}))
    conn.execute("COPY _src TO ? (FORMAT PARQUET)", [str(source)])
    conn.close()

    preview = service.get_raw_preview("ws-test", "imp-1", limit=2)
    assert preview["a"].tolist() == ["1", "2"]


@pytest.fixture()
def quoted_client(tmp_path: Path) -> Iterator[Any]:
    """API client whose workspaces root has a single quote in its path."""
    import json

    from fastapi.testclient import TestClient

    from planalign_api.main import app
    from planalign_api.routers.imports import get_import_service, get_workspace_storage
    from planalign_api.services.import_service import ImportService
    from planalign_api.storage.workspace_storage import WorkspaceStorage

    root = tmp_path / f"{QUOTED} workspaces"
    (root / "ws-test").mkdir(parents=True)
    (root / "ws-test" / "workspace.json").write_text(
        json.dumps(
            {
                "id": "ws-test",
                "name": "Test",
                "created_at": "2026-01-01T00:00:00",
                "updated_at": "2026-01-01T00:00:00",
            }
        )
    )
    app.dependency_overrides[get_import_service] = lambda: ImportService(
        workspaces_root=root
    )
    app.dependency_overrides[get_workspace_storage] = lambda: WorkspaceStorage(root)
    yield TestClient(app)
    app.dependency_overrides.clear()


def _mapping(column: str, output: str, output_type: str) -> dict[str, Any]:
    transforms = (
        [{"transform_type": "date_parse", "params": {"format": "%Y-%m-%d"}}]
        if output_type == "date"
        else []
    )
    return {
        "input_column": column,
        "output_column": output,
        "output_type": output_type,
        "is_excluded": False,
        "transformations": transforms,
    }


def test_import_upload_and_generate_write_under_a_quoted_root(
    quoted_client: Any, tmp_path: Path
) -> None:
    import io

    csv = "EmpID,DOB,Hire Date,Salary,Active\nE001,1980-01-01,2020-01-01,95000,Y\n"
    upload = quoted_client.post(
        "/api/workspaces/ws-test/imports/upload",
        files={"file": ("census.csv", io.BytesIO(csv.encode()), "text/csv")},
    )
    assert upload.status_code == 201, upload.text
    import_id = upload.json()["import_id"]
    mapping = {
        "field_mappings": [
            _mapping("EmpID", "employee_id", "string"),
            _mapping("DOB", "employee_birth_date", "date"),
            _mapping("Hire Date", "employee_hire_date", "date"),
            _mapping("Salary", "employee_gross_compensation", "decimal"),
            _mapping("Active", "active", "boolean"),
        ]
    }
    base = f"/api/workspaces/ws-test/imports/{import_id}"
    assert quoted_client.put(f"{base}/mapping", json=mapping).status_code == 200
    generated = quoted_client.post(
        f"{base}/generate", json={"census_as_of_date": "2025-12-31"}
    )
    assert generated.status_code == 202, generated.text
    written = list((tmp_path / f"{QUOTED} workspaces").rglob("data/imports/*.parquet"))
    assert len(written) == 1


def test_import_sheet_select_writes_under_a_quoted_root(quoted_client: Any) -> None:
    import io

    workbook = io.BytesIO()
    with pd.ExcelWriter(workbook) as writer:
        pd.DataFrame({"EmpID": ["E1"]}).to_excel(writer, sheet_name="A", index=False)
        pd.DataFrame({"EmpID": ["E2", "E3"]}).to_excel(
            writer, sheet_name="B", index=False
        )
    upload = quoted_client.post(
        "/api/workspaces/ws-test/imports/upload",
        files={
            "file": ("census.xlsx", workbook.getvalue(), "application/octet-stream")
        },
    )
    assert upload.status_code == 201, upload.text
    selected = quoted_client.patch(
        f"/api/workspaces/ws-test/imports/{upload.json()['import_id']}/sheet",
        json={"sheet_name": "B"},
    )
    assert selected.status_code == 200, selected.text
    assert selected.json()["row_count"] == 2


def test_identifier_pattern_is_anchored_for_match() -> None:
    from planalign_core.sql_identifiers import VALID_IDENTIFIER_PATTERN

    assert VALID_IDENTIFIER_PATTERN.match("employee_id; DROP") is None
    assert VALID_IDENTIFIER_PATTERN.match("employee_id\n") is None
    assert VALID_IDENTIFIER_PATTERN.match("employee_id") is not None


def test_file_path_rules_test_the_null_character(tmp_path: Path) -> None:
    from planalign_api.services.sql_security import validate_file_path_for_sql

    literal = tmp_path / "a\\x00b.parquet"
    assert validate_file_path_for_sql(literal, [tmp_path]) == str(literal.resolve())
    with pytest.raises(SQLSecurityError):
        validate_file_path_for_sql(tmp_path / "a\x00b.parquet", [tmp_path])


@pytest.mark.parametrize(
    ("start", "end", "expected"),
    [(2026, 2026, 1), (2027, None, 0), (None, 2026, 1), (None, None, 1)],
)
def test_analyze_year_filter_is_bound(
    start: int | None, end: int | None, expected: int
) -> None:
    from planalign_cli.commands.analyze import _get_workforce_data, _year_filter

    clause, params = _year_filter(start, end)
    assert clause.count("?") == len(params)
    conn = _workforce_db()
    conn.execute(
        "ALTER TABLE fct_workforce_snapshot ADD COLUMN employment_status VARCHAR;"
        " ALTER TABLE fct_workforce_snapshot ADD COLUMN is_enrolled_flag BOOLEAN;"
        " ALTER TABLE fct_workforce_snapshot ADD COLUMN current_compensation DOUBLE;"
        " ALTER TABLE fct_workforce_snapshot ADD COLUMN current_age DOUBLE;"
        " ALTER TABLE fct_workforce_snapshot ADD COLUMN current_tenure DOUBLE;"
    )
    assert len(_get_workforce_data(_wrapper(conn), start, end)) == expected


def test_drop_all_tables_quotes_names_read_from_the_database(tmp_path: Path) -> None:
    from planalign_orchestrator.init_database import DatabaseInitializer

    conn = duckdb.connect(":memory:")
    for name in ("plain", 'odd "name"', "has space"):
        escaped = name.replace('"', '""')
        conn.execute(f'CREATE TABLE "{escaped}" (x INTEGER)')
    DatabaseInitializer(db_path=tmp_path / "init.duckdb").drop_all_tables(conn)
    assert conn.execute("SHOW TABLES").fetchall() == []


BAD_IDENTIFIERS = ["fct_yearly_events; SELECT 1", "events e", "1col", ""]


@pytest.mark.parametrize("bad", BAD_IDENTIFIERS)
def test_validation_rules_take_plain_identifiers_only(bad: str) -> None:
    from planalign_orchestrator.validation import (
        EventSequenceRule,
        EventSpikeRule,
        HireTerminationRatioRule,
        RowCountDriftRule,
    )

    for build in (
        lambda: RowCountDriftRule(bad, "target"),
        lambda: RowCountDriftRule("source", "target", year_column=bad),
        lambda: HireTerminationRatioRule(table=bad),
        lambda: EventSequenceRule(employee_col=bad),
        lambda: EventSpikeRule(year_col=bad),
    ):
        with pytest.raises(SQLSecurityError):
            build()


def test_validation_rule_defaults_still_build() -> None:
    from planalign_orchestrator.validation import (
        EventSequenceRule,
        EventSpikeRule,
        HireTerminationRatioRule,
    )

    assert EventSequenceRule().table == "fct_yearly_events"
    assert HireTerminationRatioRule().event_col == "event_type"
    assert EventSpikeRule().year_col == "simulation_year"


def test_accumulator_contract_takes_plain_identifiers_only() -> None:
    from pydantic import ValidationError

    from planalign_orchestrator.state_accumulator.contract import (
        StateAccumulatorContract,
    )

    fields = {
        "model_name": "int_x_accumulator",
        "table_name": "int_x_accumulator",
        "start_year_source": "int_baseline_workforce",
    }
    assert StateAccumulatorContract(**fields).prior_year_column == "simulation_year"
    with pytest.raises(ValidationError):
        StateAccumulatorContract(**{**fields, "table_name": "t; SELECT 1"})
    with pytest.raises(ValidationError):
        StateAccumulatorContract(**fields, prior_year_column="year = 1 OR 1")


def test_year_dependency_check_refuses_a_bad_table_name() -> None:
    from planalign_orchestrator.state_accumulator.validator import (
        YearDependencyValidator,
    )

    validator = YearDependencyValidator(MagicMock(), start_year=2025)
    with pytest.raises(SQLSecurityError):
        validator._check_table_year_count("t; SELECT 1", "simulation_year", 2025)


def test_hazard_lookup_refuses_a_bad_table_name() -> None:
    from planalign_orchestrator.generators.base import EventContext
    from planalign_orchestrator.generators.promotion import PromotionEventGenerator

    generator = PromotionEventGenerator()
    generator.hazard_table_name = "config_promotion_hazard; SELECT 1"
    context = MagicMock(spec=EventContext)
    with pytest.raises(SQLSecurityError):
        generator.get_hazard_rate("25-34", "2-4", 1, context)
