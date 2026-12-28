"""Rendered-SQL tests for the match magnet and match-response ceilings (#1432)."""

from __future__ import annotations

from typing import Any

import duckdb
import pytest

from tests.unit.config.test_match_hire_date_cutoff import _dbt_macro_module

pytestmark = [pytest.mark.fast, pytest.mark.config]

RUN_WIDE = 0.05
BANDS = [
    {
        "min_years": 0,
        "max_years": 5,
        "tiers": [
            {"employee_min": 0.0, "employee_max": 0.02, "match_rate": 1.0},
            {"employee_min": 0.02, "employee_max": 0.04, "match_rate": 0.5},
        ],
    },
    {
        "min_years": 5,
        "max_years": 10,
        "tiers": [{"employee_min": 0.0, "employee_max": 0.03, "match_rate": 1.0}],
    },
]


def _tiers(*maxima: float) -> list[dict[str, float]]:
    return [{"employee_min": 0.0, "employee_max": m, "match_rate": 1.0} for m in maxima]


def _evaluate(sql: str, years: int = 0, design: str = "d") -> float:
    with duckdb.connect(":memory:") as conn:
        row = conn.execute(
            f"SELECT {sql} FROM (SELECT ? AS yos, 0 AS pts, ? AS design_id)",
            [years, design],
        ).fetchone()
    assert row is not None
    return float(row[0])


def _ceiling(status: str, **variables: Any) -> str:
    return _dbt_macro_module(**variables).resolve_match_magnet_ceiling(
        status, "yos", "pts", RUN_WIDE, "design_id"
    )


@pytest.mark.parametrize(
    ("tiers", "expected"),
    [
        (_tiers(0.02, 0.03), 0.03),
        (_tiers(0.08), 0.08),
        ([], RUN_WIDE),
    ],
    ids=["below-run-wide", "above-run-wide", "no-tiers-falls-back"],
)
def test_design_tiers_set_the_magnet_ceiling(
    tiers: list[dict[str, float]], expected: float
) -> None:
    sql = _ceiling(
        "deferral_based",
        plan_design_parameters={
            "d": {"match": {"family": "deferral_based", "tiers": tiers}}
        },
    )
    assert _evaluate(sql) == pytest.approx(expected)


@pytest.mark.parametrize(
    ("years", "expected"), [(0, 0.04), (4, 0.04), (5, 0.03), (9, 0.03), (10, 0.0)]
)
def test_tenure_graded_ceiling_is_the_band_maximum(years: int, expected: float) -> None:
    single = _ceiling("tenure_graded", tenure_graded_bands=BANDS)
    per_design = _ceiling(
        "tenure_graded",
        plan_design_parameters={
            "d": {"match": {"family": "tenure_graded", "tenure_graded_bands": BANDS}}
        },
    )
    assert _evaluate(single, years) == pytest.approx(expected)
    assert _evaluate(per_design, years) == pytest.approx(expected)


def test_match_switched_off_makes_the_magnet_inactive() -> None:
    assert _evaluate(
        _ceiling("deferral_based", employer_match_enabled=True)
    ) == pytest.approx(RUN_WIDE)
    assert _evaluate(_ceiling("deferral_based", employer_match_enabled=False)) == 0.0
