"""Small simulations with chosen census cohorts added to the reference census."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Mapping

import duckdb
import yaml

from planalign_orchestrator import ConstructionSpec, build_orchestrator
from planalign_orchestrator.config import load_simulation_config
from tests.fixtures.invariant_simulation import (
    CENSUS_CSV,
    CONFIG_YAML,
    _database_environment,
)

COHORT_SIZE = 20
START_YEAR = 2025


@dataclass(frozen=True)
class CensusCohort:
    """Identical employees; ``age`` is their age in the first simulated year."""

    age: int
    hired: date
    deferral_rate: float = 0.0
    eligibility_override: bool | None = None


def cohort_ids(name: str) -> set[str]:
    return {f"{name}_{n:02d}" for n in range(COHORT_SIZE)}


def write_census(path: Path, cohorts: Mapping[str, CensusCohort]) -> None:
    """Add the cohorts, cloned from one non-participant, to the census."""
    with duckdb.connect() as conn:
        conn.read_csv(str(CENSUS_CSV)).create("census")
        for index, (name, cohort) in enumerate(cohorts.items()):
            conn.execute(
                """
                INSERT INTO census
                SELECT template.* REPLACE (
                  printf('%s_%02d', $cohort, n) AS employee_id,
                  printf('999-90-%04d', $first_ssn + n) AS employee_ssn,
                  $born::DATE AS employee_birth_date,
                  $hired::DATE AS employee_hire_date,
                  $hired::DATE AS eligibility_entry_date,
                  $rate AS employee_deferral_rate,
                  $override::BOOLEAN AS eligibility_override)
                FROM (SELECT * FROM census WHERE employee_deferral_rate = 0
                        AND active AND employee_termination_date IS NULL
                      ORDER BY employee_id LIMIT 1) template,
                  range($size) AS clones(n)
                """,
                {
                    "cohort": name,
                    "first_ssn": index * COHORT_SIZE,
                    # Ages are measured at the year-end before the first year.
                    "born": date(START_YEAR - 1 - cohort.age, 6, 15),
                    "hired": cohort.hired,
                    "rate": cohort.deferral_rate,
                    "override": cohort.eligibility_override,
                    "size": COHORT_SIZE,
                },
            )
        conn.table("census").write_parquet(str(path))


def base_config(census: Path, scenario_id: str, end_year: int) -> dict[str, Any]:
    """The invariant config with voluntary enrollment switched off.

    Voluntary enrollment wins over auto-enrollment in the same year, so without
    it everyone in scope must be auto-enrolled in their first eligible year.
    """
    raw: dict[str, Any] = yaml.safe_load(CONFIG_YAML.read_text())
    raw["scenario_id"] = scenario_id
    raw["simulation"].update(start_year=START_YEAR, end_year=end_year)
    raw["setup"]["census_parquet_path"] = str(census)
    raw["enrollment"]["voluntary_enrollment"] = {
        "base_rates_by_age": dict.fromkeys(
            ("young", "mid_career", "mature", "senior"), 0.0
        )
    }
    raw["enrollment"]["year_over_year_conversion"] = {"enabled": False}
    return raw


def simulate(root: Path, raw: Mapping[str, Any]) -> Path:
    config_path = root / "config.yaml"
    config_path.write_text(yaml.safe_dump(dict(raw), sort_keys=False))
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
            start_year=raw["simulation"]["start_year"],
            end_year=raw["simulation"]["end_year"],
        )
    return database


def rows(database: Path, sql: str) -> list[tuple[Any, ...]]:
    with duckdb.connect(str(database), read_only=True) as conn:
        return conn.execute(sql).fetchall()


def enrollments(database: Path) -> dict[str, list[tuple[int, str]]]:
    """(year, category) of every enrollment event, by employee."""
    events: dict[str, list[tuple[int, str]]] = defaultdict(list)
    for employee, year, category in rows(
        database,
        """SELECT employee_id, simulation_year, event_category
           FROM fct_yearly_events WHERE event_type = 'enrollment' ORDER BY ALL""",
    ):
        events[employee].append((year, category))
    return events


def active_at_year_end(database: Path, year: int) -> set[str]:
    return {
        employee
        for (employee,) in rows(
            database,
            f"""SELECT employee_id FROM fct_workforce_snapshot
                WHERE simulation_year = {year} AND employment_status = 'active'""",
        )
    }


def assert_auto_enrolled_only_in(
    database: Path, employees: set[str], year: int
) -> None:
    """Everyone still employed enrolled once, in ``year``; leavers may miss it."""
    actual = enrollments(database)
    expected = [(year, "auto_enrollment")]
    active = employees & active_at_year_end(database, year)
    assert active, "someone must become eligible"
    assert {e: actual[e] for e in active if actual[e] != expected} == {}
    assert all(actual[e] in ([], expected) for e in employees - active)
