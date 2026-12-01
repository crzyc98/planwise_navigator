"""In-process readers outside planalign_api also refuse external file access.

Each test builds a database whose relations are views over ``read_text`` of a
temp secret file (or whose sidecar files are symlinks) and checks the reader
fails without returning the secret or naming its path.
"""

from __future__ import annotations

from pathlib import Path

import duckdb
import pytest
from fastapi import HTTPException

from planalign_core.duckdb_access import (
    ResultDatabaseAccessError,
    SIDECAR_SUFFIXES,
    connect_locked,
    connect_sandboxed_memory,
    open_result_database,
)

pytestmark = [pytest.mark.fast]

SECRET = "SECRET-CONTENT-1353"


@pytest.fixture
def secret_file(tmp_path: Path) -> Path:
    path = tmp_path / "outside" / "secret.txt"
    path.parent.mkdir()
    path.write_text(SECRET)
    return path


def _literal(path: Path) -> str:
    return "'" + str(path).replace("'", "''") + "'"


def _read_text(path: Path) -> str:
    return f"read_text({_literal(path)})"


def _assert_path_free(error: BaseException, secret_file: Path) -> None:
    text = str(error)
    assert SECRET not in text
    assert str(secret_file) not in text
    assert "secret.txt" not in text


# --- 1. Evidence packs --------------------------------------------------------


def test_evidence_pack_refuses_run_metadata_view(
    tmp_path: Path, secret_file: Path
) -> None:
    from planalign_evidence.service import (
        EvidenceTarget,
        UnsupportedEvidenceError,
        build_evidence_pack,
    )
    from tests.fixtures.evidence_pack import create_evidence_scenario

    scenario = create_evidence_scenario(tmp_path / "scenario")
    with duckdb.connect(str(scenario.database_path)) as conn:
        conn.execute("DROP TABLE run_metadata")
        run_id = scenario.run_id.replace("'", "''")
        conn.execute(
            f"CREATE VIEW run_metadata AS SELECT '{run_id}' AS run_id, "
            "TIMESTAMP '2026-01-01' AS run_timestamp, 42 AS random_seed, "
            f"content AS config_fingerprint FROM {_read_text(secret_file)}"
        )
    target = EvidenceTarget(
        scenario.database_path,
        scenario.result_store,
        scenario.scenario_id,
        scenario.run_id,
        scenario.workspace_id,
        "Evidence Scenario",
    )
    with pytest.raises(UnsupportedEvidenceError) as raised:
        build_evidence_pack(target, "active_headcount", 2025, 2027)
    _assert_path_free(raised.value, secret_file)


# --- 2. Optimizer and ensemble extraction ----------------------------------


def test_optimizer_percentile_refuses_distribution_view(
    tmp_path: Path, secret_file: Path
) -> None:
    from planalign_optimizer.metrics import evaluate_constraint_metric
    from planalign_optimizer.models import ConstraintSpec

    database = tmp_path / "ensemble.duckdb"
    with duckdb.connect(str(database)) as conn:
        conn.execute(
            "CREATE VIEW fct_metric_distributions AS SELECT 'm' AS metric, "
            "2025 AS simulation_year, 'e' AS ensemble_id, 's' AS scenario_id, "
            f"length(content)::DOUBLE AS p50 FROM {_read_text(secret_file)}"
        )
    constraint = ConstraintSpec(metric="m", operator="<=", threshold=1, percentile=50)
    with pytest.raises(ResultDatabaseAccessError) as raised:
        evaluate_constraint_metric(constraint, {}, ensemble_database=database)
    _assert_path_free(raised.value, secret_file)


def test_point_metrics_refuse_snapshot_view(tmp_path: Path, secret_file: Path) -> None:
    from planalign_optimizer.metrics import extract_point_metrics

    database = tmp_path / "candidate.duckdb"
    with duckdb.connect(str(database)) as conn:
        conn.execute(
            "CREATE VIEW fct_workforce_snapshot AS SELECT 2025 AS simulation_year, "
            f"content AS employee_id FROM {_read_text(secret_file)}"
        )
    with pytest.raises(ResultDatabaseAccessError) as raised:
        extract_point_metrics(database)
    _assert_path_free(raised.value, secret_file)


# --- 3. Symlinked database and sidecar files -------------------------------


@pytest.fixture
def normal_db(tmp_path: Path) -> Path:
    path = tmp_path / "db" / "simulation.duckdb"
    path.parent.mkdir()
    with duckdb.connect(str(path)) as conn:
        conn.execute("CREATE TABLE t AS SELECT 1 AS x")
    return path


def _link_sidecar(database: Path, suffix: str, secret_file: Path) -> None:
    link = Path(f"{database}{suffix}")
    if suffix == "":
        real = database.with_name("real.duckdb")
        database.rename(real)
        link.symlink_to(real)
    elif suffix == ".tmp":
        link.symlink_to(secret_file.parent, target_is_directory=True)
    else:
        link.symlink_to(secret_file)


@pytest.mark.parametrize("suffix", SIDECAR_SUFFIXES)
def test_linked_sidecar_is_refused(
    normal_db: Path, secret_file: Path, suffix: str
) -> None:
    _link_sidecar(normal_db, suffix, secret_file)
    with pytest.raises(ResultDatabaseAccessError) as raised:
        with open_result_database(normal_db) as conn:
            conn.execute("SELECT * FROM t").fetchall()
    _assert_path_free(raised.value, secret_file)


@pytest.mark.parametrize("suffix", SIDECAR_SUFFIXES)
def test_sandbox_refuses_linked_attachment(
    tmp_path: Path, normal_db: Path, secret_file: Path, suffix: str
) -> None:
    _link_sidecar(normal_db, suffix, secret_file)
    with pytest.raises(ResultDatabaseAccessError):
        connect_sandboxed_memory(attach=[normal_db], temp_directory=tmp_path / "spill")


def test_linked_tmp_directory_was_readable_without_the_check(
    normal_db: Path, secret_file: Path
) -> None:
    """Documents why the check exists: DuckDB allows ``<db>.tmp`` by itself."""
    with duckdb.connect(str(normal_db)) as conn:
        conn.execute(
            "CREATE VIEW v AS SELECT content FROM "
            + _read_text(Path(f"{normal_db}.tmp") / secret_file.name)
        )
    _link_sidecar(normal_db, ".tmp", secret_file)
    with duckdb.connect(
        str(normal_db),
        read_only=True,
        config={"enable_external_access": False, "lock_configuration": True},
    ) as conn:
        assert conn.execute("SELECT * FROM v").fetchall() == [(SECRET,)]


# --- 5. Year-range cleanup ----------------------------------------------------


def test_cleanup_skips_views_and_cannot_read_files(
    tmp_path: Path, secret_file: Path
) -> None:
    from planalign_api.services.simulation.db_cleanup import (
        cleanup_years_outside_range,
    )

    database = tmp_path / "scenario.duckdb"
    with duckdb.connect(str(database)) as conn:
        conn.execute(
            "CREATE TABLE fct_workforce_snapshot AS "
            "SELECT * FROM (VALUES (2024), (2025)) t(simulation_year)"
        )
        conn.execute(
            "CREATE VIEW fct_yearly_events AS SELECT 2024 AS simulation_year, "
            f"content FROM {_read_text(secret_file)}"
        )
    assert cleanup_years_outside_range(database, 2025, 2027) == {
        "fct_workforce_snapshot": 1
    }
    with connect_locked(database, read_only=False) as conn:
        with pytest.raises(duckdb.PermissionException):
            conn.execute("SELECT * FROM fct_yearly_events").fetchall()
        conn.execute("DELETE FROM fct_workforce_snapshot")


# --- 6. Read-only connection pools --------------------------------------------


def test_read_only_pool_is_locked(tmp_path: Path, secret_file: Path) -> None:
    from planalign_orchestrator.utils import DatabaseConnectionManager

    database = tmp_path / "run.duckdb"
    with duckdb.connect(str(database)) as conn:
        conn.execute(
            "CREATE VIEW fct_workforce_snapshot AS SELECT content AS employee_id "
            f"FROM {_read_text(secret_file)}"
        )
    with DatabaseConnectionManager(database, read_only=True) as manager:
        with manager.get_connection() as conn:
            with pytest.raises(duckdb.PermissionException):
                conn.execute("SELECT * FROM fct_workforce_snapshot").fetchall()
            with pytest.raises(duckdb.InvalidInputException):
                conn.execute("SET lock_configuration = false")
        # Coexists in-process with the API's locked readers of the same file.
        with open_result_database(database) as reader:
            reader.execute("SELECT 1").fetchone()


# --- 7. Calibration --------------------------------------------------------------


def test_calibration_source_with_snapshot_view_is_refused(
    tmp_path: Path, secret_file: Path
) -> None:
    from planalign_api.routers.calibration import _require_calibration_source

    database = tmp_path / "source.duckdb"
    with duckdb.connect(str(database)) as conn:
        conn.execute(
            "CREATE VIEW fct_workforce_snapshot AS SELECT 2025 AS simulation_year, "
            f"content AS employee_id FROM {_read_text(secret_file)}"
        )
    with pytest.raises(HTTPException) as raised:
        _require_calibration_source(database)
    assert raised.value.status_code == 409
    _assert_path_free(raised.value, secret_file)
    assert str(database) not in str(raised.value.detail)


def test_calibration_source_with_tables_is_accepted(tmp_path: Path) -> None:
    from planalign_api.routers.calibration import _require_calibration_source

    database = tmp_path / "source.duckdb"
    with duckdb.connect(str(database)) as conn:
        conn.execute("CREATE TABLE fct_workforce_snapshot AS SELECT 1 AS x")
        conn.execute("CREATE VIEW unrelated AS SELECT 1 AS x")
    _require_calibration_source(database)


def test_calibration_reads_are_locked(tmp_path: Path, secret_file: Path) -> None:
    from planalign_orchestrator.calibration_runner import _existing_table_names

    database = tmp_path / "calibration.duckdb"
    duckdb.connect(str(database)).close()
    Path(f"{database}.wal.recovery").symlink_to(secret_file)
    with pytest.raises(ResultDatabaseAccessError):
        _existing_table_names(database)
