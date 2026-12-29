"""Census ages follow the simulation's start year (#1475).

Each run simulates two years of the same census. Ages are measured at the
year-end before the first simulated year and rise by one each year after.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import duckdb
import pytest
import yaml

from planalign_orchestrator import ConstructionSpec, build_orchestrator
from planalign_orchestrator.config import load_simulation_config
from tests.fixtures.invariant_simulation import (
    CENSUS_CSV,
    CONFIG_YAML,
    _database_environment,
)

pytestmark = [pytest.mark.integration, pytest.mark.multi_year_invariants]


def _config(census: Path, start_year: int) -> dict[str, Any]:
    raw: dict[str, Any] = yaml.safe_load(CONFIG_YAML.read_text())
    raw["scenario_id"] = f"census_age_{start_year}"
    raw["simulation"].update(start_year=start_year, end_year=start_year + 1)
    raw["setup"]["census_parquet_path"] = str(census)
    return raw


def _simulate(root: Path, start_year: int) -> Path:
    census = root / "census.parquet"
    with duckdb.connect() as conn:
        conn.read_csv(str(CENSUS_CSV)).write_parquet(str(census))
    config_path = root / "config.yaml"
    config_path.write_text(yaml.safe_dump(_config(census, start_year)))
    database = root / "sim.duckdb"
    with _database_environment(database):
        build_orchestrator(
            ConstructionSpec(
                config=load_simulation_config(config_path, env_overrides=False),
                database=database,
                dbt_artifacts_dir=root / "dbt",
                threads=1,
                entry_point="invariant_test",
                validation_mode=True,
            )
        ).orchestrator.execute_multi_year_simulation(
            start_year=start_year, end_year=start_year + 1
        )
    return database


@pytest.mark.parametrize("start_year", [2025, 2026, 2027])
def test_census_ages_are_measured_the_year_before_the_first_simulated_year(
    tmp_path: Path,
    shared_dev_database_guard: tuple[int, str] | None,
    start_year: int,
) -> None:
    del shared_dev_database_guard  # asserts the shared dev DB is untouched
    database = _simulate(tmp_path, start_year)

    with duckdb.connect(str(database), read_only=True) as conn:
        rows = conn.execute("""
            SELECT snapshot.simulation_year, snapshot.current_age,
                   YEAR(census.employee_birth_date)
            FROM fct_workforce_snapshot snapshot
            JOIN stg_census_data census USING (employee_id)
            """).fetchall()

    assert {year for year, _, _ in rows} == {start_year, start_year + 1}
    assert [row for row in rows if row[1] != row[0] - 1 - row[2]] == []
