"""Isolated multi-year simulations for match ceilings and eligibility reasons (#1432).

1. ``two_designs``: the ``new_hires`` design's match stops at 3% while the
   run-wide match and the ``existing`` design go to 5%.
2. ``tenure_graded``: one tenure-graded design, contract checks off, two
   employees without a hire date, and ``require_active_at_year_end: false`` with
   both termination exceptions off.
3. ``match_disabled``: ``dc_plan.match_enabled: false`` over an active formula.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Iterator

import pytest

from planalign_orchestrator.config import SimulationConfig, to_dbt_vars
from tests.fixtures.invariant_simulation import ROOT, SHARED_DEV_DB, file_signature
from tests.integration.test_per_design_none_simulation import (
    ACTIVE_CORE,
    ACTIVE_MATCH,
    EXIST_HIGH_IDS,
    EXIST_LOW_IDS,
    EXIST_UNENROLLED_IDS,
    MID_2018_IDS,
    NEW_HIGH_IDS,
    NEW_LOW_IDS,
    NEW_UNENROLLED_IDS,
    NULL_HIRE_IDS,
    _base_config_dict,
    _build_synthetic_census,
    _design_entry,
    _rows,
    _run_simulation,
    _sql_in,
    _two_active_design_config,
)

pytestmark = [pytest.mark.integration, pytest.mark.multi_year_invariants]

END_YEAR = 2026
LOW_CAP_MATCH: dict[str, Any] = {
    "family": "deferral_based",
    "match_template": "simple",
    "cap_percent": 0.03,
    "tiers": [{"employee_min": 0.0, "employee_max": 0.03, "match_rate": 1.0}],
}


def _two_design_config(census: Path) -> dict[str, Any]:
    raw = _two_active_design_config(census, "match_ceiling_two_designs")
    raw["plan_design_parameters"] = {
        "existing": _design_entry(match=ACTIVE_MATCH, employer_core=ACTIVE_CORE),
        "new_hires": _design_entry(match=LOW_CAP_MATCH, employer_core=ACTIVE_CORE),
    }
    return raw


def _tenure_graded_config(null_census: Path) -> dict[str, Any]:
    raw = _base_config_dict(null_census, "match_ceiling_tenure_graded")
    raw["setup"]["enforce_contracts"] = False
    raw["dc_plan"]["match_status"] = "tenure_graded"
    # No band covers fewer than 6 years, so the 2020 hires have no match.
    raw["dc_plan"]["tenure_graded_bands"] = [
        {
            "min_years": 6,
            "max_years": 8,
            "tiers": [
                {"employee_min": 0.0, "employee_max": 0.02, "match_rate": 1.0},
                {"employee_min": 0.02, "employee_max": 0.04, "match_rate": 0.5},
            ],
        },
        {
            "min_years": 8,
            "max_years": None,
            "tiers": [{"employee_min": 0.0, "employee_max": 0.03, "match_rate": 1.0}],
        },
    ]
    raw["employer_match"]["eligibility"].update(
        {"minimum_tenure_years": 1, "require_active_at_year_end": False}
    )
    return raw


@pytest.fixture(scope="module")
def configs(tmp_path_factory: pytest.TempPathFactory) -> dict[str, dict[str, Any]]:
    root = tmp_path_factory.mktemp("match-ceiling-census")
    census = _build_synthetic_census(root)
    disabled = _base_config_dict(census, "match_ceiling_disabled")
    disabled["dc_plan"]["match_enabled"] = False
    built = {
        "two_designs": _two_design_config(census),
        "tenure_graded": _tenure_graded_config(
            _build_synthetic_census(root, include_null_hire=True)
        ),
        "match_disabled": disabled,
    }
    for raw in built.values():
        raw["simulation"]["end_year"] = END_YEAR
    return built


@pytest.fixture(scope="module")
def databases(
    configs: dict[str, dict[str, Any]],
    tmp_path_factory: pytest.TempPathFactory,
    shared_dev_database_guard: tuple[int, str] | None,
) -> Iterator[dict[str, Path]]:
    root = tmp_path_factory.mktemp("match-ceiling-runs")
    yield {
        name: _run_simulation(raw, root / name, end_year=END_YEAR).database
        for name, raw in configs.items()
    }
    assert file_signature(SHARED_DEV_DB) == shared_dev_database_guard


def _voluntary_rates(database: Path, ids: tuple[str, ...]) -> set[float]:
    """Voluntary enrollment rates of low earners, whose own rate is 3% or 4%."""
    rows = _rows(
        database,
        f"""
        SELECT DISTINCT CAST(employee_deferral_rate AS DOUBLE)
        FROM fct_yearly_events
        WHERE event_type = 'enrollment'
          AND event_category = 'voluntary_enrollment'
          AND employee_id IN ({_sql_in(ids)})
          AND compensation_amount < 50000
        """,
    )
    return {rate for (rate,) in rows}


def _response_targets(database: Path, ids: tuple[str, ...]) -> list[float]:
    rows = _rows(
        database,
        f"""
        SELECT CAST(employee_deferral_rate AS DOUBLE)
        FROM fct_yearly_events
        WHERE event_type = 'deferral_match_response'
          AND employee_id IN ({_sql_in(ids)})
        """,
    )
    return [rate for (rate,) in rows]


def test_voluntary_enrollees_go_to_their_own_designs_cap(
    databases: dict[str, Path],
) -> None:
    db = databases["two_designs"]
    ceilings = _rows(
        db,
        """
        SELECT DISTINCT plan_design_id, CAST(match_magnet_ceiling AS DOUBLE)
        FROM int_voluntary_enrollment_decision ORDER BY 1
        """,
    )
    assert ceilings == [("existing", 0.05), ("new_hires", 0.03)]
    assert _voluntary_rates(db, EXIST_UNENROLLED_IDS) == {0.05}
    new_rates = _voluntary_rates(db, NEW_UNENROLLED_IDS)
    assert new_rates
    # 3% is the design's cap; 4% is a year-2 enrollee's own choice above it,
    # which the magnet leaves alone. None are drawn to the run-wide 5%.
    assert new_rates <= {0.03, 0.04}


def test_tenure_graded_response_targets_the_band_maximum(
    databases: dict[str, Path],
) -> None:
    db = databases["tenure_graded"]
    for ids, band_max in (
        (MID_2018_IDS, 0.04),
        (EXIST_LOW_IDS + EXIST_HIGH_IDS, 0.03),
    ):
        assert _response_targets(db, ids) == [pytest.approx(band_max)] * len(ids)


def test_employees_outside_every_band_do_not_respond(
    databases: dict[str, Path],
) -> None:
    ids = NEW_LOW_IDS + NEW_HIGH_IDS
    assert _response_targets(databases["tenure_graded"], ids) == []


def test_missing_hire_date_reason_agrees_with_the_flag(
    databases: dict[str, Path],
) -> None:
    rows = _rows(
        databases["tenure_graded"],
        f"""
        SELECT eligible_for_match, match_eligibility_reason
        FROM int_employer_eligibility
        WHERE employee_id IN ({_sql_in(NULL_HIRE_IDS)})
          AND simulation_year = 2025
        """,
    )
    assert rows == [(False, "missing_hire_date")] * len(NULL_HIRE_IDS)


@pytest.mark.parametrize("name", ["two_designs", "tenure_graded", "match_disabled"])
def test_reason_and_flag_agree_for_every_row(
    databases: dict[str, Path], name: str
) -> None:
    mismatches = _rows(
        databases[name],
        """
        SELECT employee_id, simulation_year, eligible_for_match, match_eligibility_reason
        FROM int_employer_eligibility
        WHERE match_apply_eligibility
          AND eligible_for_match != (match_eligibility_reason = 'eligible')
        """,
    )
    assert mismatches == []


def test_consistency_checks_accept_excluded_terminations(
    configs: dict[str, dict[str, Any]], databases: dict[str, Path], tmp_path: Path
) -> None:
    db = databases["tenure_graded"]
    excluded = _rows(
        db,
        """
        SELECT COUNT(*) FROM int_employer_eligibility
        WHERE match_eligibility_reason = 'inactive_eoy' AND NOT match_requires_active_eoy
        """,
    )
    assert excluded[0][0] > 0

    config = SimulationConfig.model_validate(configs["tenure_graded"])
    dbt_vars = {**to_dbt_vars(config), "simulation_year": END_YEAR}
    result = subprocess.run(
        [
            str(Path(sys.executable).parent / "dbt"),
            "test",
            "--threads",
            "1",
            "--target-path",
            str(tmp_path / "target"),
            "--log-path",
            str(tmp_path / "logs"),
            "--vars",
            json.dumps(dbt_vars, default=str),
            "--select",
            "e058_active_eoy_requirement_consistency",
            "test_e058_match_eligibility_consistency",
            "test_e058_business_logic",
        ],
        cwd=ROOT / "dbt",
        env={
            **os.environ,
            "DATABASE_PATH": str(db),
            "DBT_PROFILES_DIR": str(ROOT / "dbt"),
        },
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert result.returncode == 0, result.stdout[-4000:]
    # dbt exits 0 when a warn-severity check finds rows, so look for warnings too.
    assert "WARN=0" in result.stdout, result.stdout[-4000:]
    assert "3 data tests" in result.stdout


def test_match_switched_off_does_not_move_deferrals(
    databases: dict[str, Path],
) -> None:
    db = databases["match_disabled"]
    paid, responses = _rows(
        db,
        """
        SELECT (SELECT CAST(SUM(employer_match_amount) AS DOUBLE)
                FROM fct_workforce_snapshot),
               (SELECT COUNT(*) FROM fct_yearly_events
                WHERE event_type = 'deferral_match_response')
        """,
    )[0]
    assert paid == 0.0
    assert responses == 0
    rates = _voluntary_rates(db, EXIST_UNENROLLED_IDS + NEW_UNENROLLED_IDS)
    assert rates
    assert rates <= {0.03, 0.04}
