"""Replacement and growth hires retain census schedules across years."""

from pathlib import Path

import duckdb
import pytest

from tests.fixtures.invariant_simulation import _execute
from tests.integration.test_partial_hours_and_entry_dates import (
    _build_config,
    _write_hours_census,
)

pytestmark = pytest.mark.integration


def test_replacement_hours(tmp_path: Path) -> None:
    source = _write_hours_census(tmp_path / "source.parquet")
    census = tmp_path / "census.parquet"
    # Salaried workers leave hours blank. They still belong in the growth pool.
    with duckdb.connect(":memory:") as db:
        db.read_parquet(str(source)).project(
            "* REPLACE (NULLIF(hours_worked, 2080) AS hours_worked)"
        ).write_parquet(str(census))
    cfg = _build_config(
        census, tmp_path / "cfg.yaml", scenario_id="replacement", core_eligibility={}
    )
    cfg.workforce.new_hire_hours_distribution = None
    cfg.workforce.match_replacement_hours = True
    run = _execute(tmp_path / "hours.duckdb", census, cfg)
    assert run.error is None, repr(run.error)
    with duckdb.connect(str(run.database), read_only=True) as conn:
        pairs = conn.execute("""
            WITH departures AS (
              SELECT t.level_id, ROW_NUMBER() OVER (PARTITION BY t.level_id ORDER BY t.employee_id) AS slot,
                     COALESCE(w.scheduled_hours_per_week, 40) AS expected
              FROM int_termination_events t
              JOIN fct_workforce_snapshot w ON w.employee_id = t.employee_id
                AND w.simulation_year = t.simulation_year - 1
            ), hires AS (
              SELECT level_id, scheduled_hours_per_week, compensation_amount,
                     ROW_NUMBER() OVER (PARTITION BY level_id ORDER BY employee_id) AS slot
              FROM int_hiring_events
            )
            SELECT expected, h.scheduled_hours_per_week, h.compensation_amount
            FROM hires h LEFT JOIN departures d USING (level_id, slot)
        """).fetchall()
        assert any(expected is not None and expected < 30 for expected, _, _ in pairs)
        assert any(expected is None and actual < 30 for expected, actual, _ in pairs)
        assert any(expected is None and actual == 40 for expected, actual, _ in pairs)
        for expected, actual, pay in pairs:
            assert pay > 0
            if expected is not None:
                assert expected == actual
        rows = conn.execute("""
            SELECT h.scheduled_hours_per_week, s.scheduled_hours_per_week, s.annual_hours_worked
            FROM fct_workforce_snapshot h
            JOIN fct_workforce_snapshot s USING (employee_id)
            WHERE h.employee_id LIKE 'NH_2025_%' AND h.simulation_year = 2025
              AND h.scheduled_hours_per_week BETWEEN 1 AND 30
              AND s.simulation_year = 2027 AND s.employment_status = 'active'
        """).fetchall()
        assert rows
        for initial, later, annual in rows:
            assert initial == later
            assert abs(float(annual) - float(later) * 52) <= 1
