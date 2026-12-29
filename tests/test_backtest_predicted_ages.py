"""Backtest age bands use year-end ages, like the census they are scored against."""

from __future__ import annotations

from collections.abc import Iterator

import duckdb
import pytest

from planalign_backtest.models import MetricValue
from planalign_backtest.predicted import _snapshot

pytestmark = pytest.mark.fast


@pytest.fixture
def conn() -> Iterator[duckdb.DuckDBPyConnection]:
    with duckdb.connect(":memory:") as connection:
        # Born 1990: enters 2025 aged 34 and is 35 at the end of it.
        connection.execute("""
            CREATE TABLE fct_workforce_snapshot AS
            SELECT 2025 AS simulation_year, 'active' AS employment_status,
                   DATE '1990-06-15' AS employee_birth_date, 34 AS current_age,
                   '25-34' AS age_band, '< 2' AS tenure_band,
                   90000.0 AS current_compensation, TRUE AS is_enrolled_flag,
                   0.05 AS current_deferral_rate
            """)
        yield connection


def test_age_band_is_the_age_at_the_end_of_the_scored_year(
    conn: duckdb.DuckDBPyConnection,
) -> None:
    target: dict[MetricValue, float | None] = {}
    _snapshot(conn, 2025, target)

    bands = {
        value.metric: count
        for value, count in target.items()
        if value.metric.startswith("headcount.by_age_band.")
    }
    assert bands == {"headcount.by_age_band.35-44": 1.0}
