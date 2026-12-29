"""Employer formulas use the age reached by December 31 for everyone (#1485).

`current_age` is a year lower for census employees than for new hires born in the
same year. 2025-2026 runs with a points-based match and core check that the rates
don't depend on it, with run-wide formulas and with formulas set per plan design. Tiers are narrow, so a one-year error moves people
across an edge. `test_age_banded_core_contributions` covers the age bands.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.fixtures.census_cohorts import (
    START_YEAR,
    base_config,
    rows,
    simulate,
    write_census,
)

pytestmark = [pytest.mark.integration, pytest.mark.multi_year_invariants]

TIER_WIDTH = 5
TIER_COUNT = 20
CORE_ELIGIBILITY = {
    "minimum_tenure_years": 0,
    "require_active_at_year_end": False,
    "minimum_hours_annual": 0,
    "allow_new_hires": True,
}
POINTS = """w.simulation_year - YEAR(w.employee_birth_date)
            + FLOOR(w.current_tenure)::INTEGER"""


def tier_percent(points: int) -> int:
    """1% in the first five-point tier, then 1% more in each one after."""
    return min(points // TIER_WIDTH, TIER_COUNT - 1) + 1


def _tiers() -> list[dict[str, float | None]]:
    return [
        {
            "min_points": n * TIER_WIDTH,
            "max_points": (n + 1) * TIER_WIDTH if n + 1 < TIER_COUNT else None,
        }
        for n in range(TIER_COUNT)
    ]


def _use_run_wide_formulas(raw: dict[str, Any]) -> None:
    raw["employer_match"] = {
        "employer_match_status": "points_based",
        "apply_eligibility": False,
        "points_match_tiers": [
            {**tier, "match_rate": 50, "max_deferral_pct": n + 1}
            for n, tier in enumerate(_tiers())
        ],
    }
    raw["employer_core_contribution"] = {
        "enabled": True,
        "status": "points_based",
        "contribution_rate": 0.001,
        "points_schedule": [
            {**tier, "contribution_rate": (n + 1) / 100}
            for n, tier in enumerate(_tiers())
        ],
        "eligibility": CORE_ELIGIBILITY,
    }


def _use_design_formulas(raw: dict[str, Any]) -> None:
    raw["plan_design_id"] = "points_design"
    raw["employer_core_contribution"] = {
        "enabled": True,
        "status": "flat",
        "contribution_rate": 0.001,
        "eligibility": CORE_ELIGIBILITY,
    }
    raw["plan_design_parameters"] = {
        "points_design": {
            "match": {
                "family": "points_based",
                "cap_percent": 0.20,
                "points_tiers": [
                    {
                        "min_value": tier["min_points"],
                        "max_value": tier["max_points"],
                        "match_rate": 0.5,
                        "max_deferral_pct": (n + 1) / 100,
                    }
                    for n, tier in enumerate(_tiers())
                ],
            },
            "employer_core": {
                "family": "points_based",
                "contribution_rate": 0.001,
                "points_schedule": [
                    {**tier, "rate": n + 1} for n, tier in enumerate(_tiers())
                ],
            },
            "auto_enrollment": {
                "default_deferral_rate": 0.04,
                "window_days": 45,
                "scope": "new_hires_only",
            },
            "deferral_escalation": {"increment": 0.01, "cap": 0.06},
            "eligibility": {"waiting_period_days": 0},
        }
    }


@pytest.fixture(
    scope="module",
    params=[_use_run_wide_formulas, _use_design_formulas],
    ids=["run_wide", "per_design"],
)
def database(
    request: pytest.FixtureRequest,
    tmp_path_factory: pytest.TempPathFactory,
    shared_dev_database_guard: tuple[int, str] | None,
) -> Iterator[Path]:
    del shared_dev_database_guard  # asserts the shared dev DB is untouched
    root = tmp_path_factory.mktemp("employer_formula_age")
    census = root / "census.parquet"
    write_census(census, {})
    raw = base_config(census, "employer_formula_age", START_YEAR + 1)
    raw["enrollment"]["auto_enrollment"]["scope"] = "new_hires_only"
    raw["enrollment"]["voluntary_enrollment"]["base_rates_by_age"] = dict.fromkeys(
        ("young", "mid_career", "mature", "senior"), 0.3
    )
    raw["deferral_match_response"] = {
        "enabled": True,
        "upward_participation_rate": 1.0,
        "upward_maximize_rate": 1.0,
        "upward_partial_increase_rate": 0.0,
    }
    request.param(raw)
    yield simulate(root, raw)


def _by_group(
    found: list[tuple[str, int, float]],
) -> dict[str, list[tuple[int, float]]]:
    groups: dict[str, list[tuple[int, float]]] = {"census": [], "hire": []}
    for employee, points, value in found:
        group = "hire" if employee.startswith("NH_") else "census"
        groups[group].append((points, value))
    assert all(groups.values()), "both census employees and new hires must be covered"
    return groups


def test_core_rate_uses_december_31_points(database: Path) -> None:
    paid = rows(
        database,
        f"""SELECT w.employee_id, {POINTS}, c.core_contribution_rate::DOUBLE
            FROM int_employer_core_contributions c
            JOIN int_workforce_state_accumulator w
              USING (employee_id, simulation_year)
            WHERE c.employer_core_amount > 0""",
    )
    for group, found in _by_group(paid).items():
        wrong = [
            (points, rate)
            for points, rate in found
            if rate != pytest.approx(tier_percent(points) / 100)
        ]
        assert wrong == [], group


def test_match_uses_december_31_points(database: Path) -> None:
    matched = rows(
        database,
        f"""SELECT w.employee_id, {POINTS}, m.applied_points
            FROM int_employee_match_calculations m
            JOIN int_workforce_state_accumulator w
              USING (employee_id, simulation_year)
            WHERE m.employer_match_amount > 0""",
    )
    for group, found in _by_group(matched).items():
        assert [pair for pair in found if pair[0] != pair[1]] == [], group


def test_match_response_targets_the_tier_the_match_pays(database: Path) -> None:
    """Employees aim for the deferral cap of the tier they are matched under.

    Leavers are skipped: their service is cut back to the day they leave, after
    they have already responded.
    """
    targets = rows(
        database,
        f"""SELECT {POINTS},
                   regexp_extract(e.event_details, 'target ([0-9.]+)%', 1)::DOUBLE
            FROM fct_yearly_events e
            JOIN int_workforce_state_accumulator w
              USING (employee_id, simulation_year)
            WHERE e.event_type = 'deferral_match_response'
              AND w.employment_status = 'active'""",
    )
    assert targets
    assert [t for t in targets if t[1] != tier_percent(t[0])] == []


def test_voluntary_enrollees_aim_for_the_tier_the_match_pays(database: Path) -> None:
    ceilings = rows(
        database,
        f"""SELECT {POINTS}, v.match_magnet_ceiling::DOUBLE
            FROM int_voluntary_enrollment_decision v
            JOIN int_workforce_state_accumulator w
              USING (employee_id, simulation_year)
            WHERE w.employment_status = 'active'
              AND w.employee_id NOT LIKE 'NH_%'""",
    )
    assert ceilings, "census employees must be deciding whether to enroll"
    wrong = [
        (points, ceiling)
        for points, ceiling in ceilings
        if ceiling != pytest.approx(tier_percent(points) / 100)
    ]
    assert wrong == []
