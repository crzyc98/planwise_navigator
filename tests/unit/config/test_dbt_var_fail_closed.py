"""validate_dbt_vars rejects vars with no registered check (#1348).

Every var a real run sends to dbt must still validate: the vars exported from
the default and edge configs, the Studio-only branches, and the vars the
orchestrator adds per command.
"""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path
from typing import Any, Iterator

import pytest
import yaml

from planalign_orchestrator.config import SimulationConfig, to_dbt_vars
from planalign_orchestrator.config.dbt_var_validation import validate_dbt_vars
from tests.fixtures.plan_design_formula_families.config import (
    CORE_FAMILIES,
    MATCH_FAMILIES,
    apply_single_design_formula,
    apply_two_design_formulas,
)
from tests.fixtures.studio_grandfathered_design import load_studio_payload

pytestmark = [pytest.mark.fast, pytest.mark.config]

ROOT = Path(__file__).resolve().parents[3]
DEFAULT_CONFIG = ROOT / "config/simulation_config.yaml"
EDGE_CONFIG_DIR = ROOT / "tests/fixtures/edge_config"


def _default_raw() -> dict[str, Any]:
    return yaml.safe_load(DEFAULT_CONFIG.read_text())


def _config(raw: dict[str, Any]) -> SimulationConfig:
    return SimulationConfig.model_validate(raw)


def _acquisition_minimum_wage_configs(tmp_path: Path) -> Iterator[SimulationConfig]:
    scripts = str(ROOT / "scripts")
    sys.path.insert(0, scripts)
    try:
        import validate_acquisition_minimum_wage as validation
    finally:
        sys.path.remove(scripts)
    plan = validation.Plan(
        census=tmp_path / "census.parquet",
        config=DEFAULT_CONFIG,
        out=tmp_path,
        start_year=2026,
        end_year=2028,
        minimum_wage=21.0,
        headcount=50,
    )
    for run in validation.planned_runs([7], edge=True):
        yield _config(validation.build_config(plan, run))


def _studio_maximal_config() -> SimulationConfig:
    from tests.test_dbt_var_coverage import _maximal_config

    config = _maximal_config()
    config.new_hire["job_level_compensation"] = [
        {"level": 1, "min_compensation": 40000, "max_compensation": 60000}
    ]
    return config


def _runtime_vars(base: dict[str, Any]) -> list[dict[str, Any]]:
    """The vars DbtRunner receives once the orchestrator adds per-command values."""
    parent = "1a2b3c4d:model_000:int_baseline_workforce"
    return [
        {**base, "simulation_year": 2026, "shard_id": 0, "total_shards": 2},
        {"hazard_params_hash": hashlib.sha256(b"params").hexdigest()},
        {
            **base,
            "simulation_year": 2026,
            "thread_local_seed": 123456789,
            "model_execution_order": 3,
            "model_execution_id": f"{parent}:int_baseline_workforce:3",
            "deterministic_execution": True,
        },
    ]


def _assert_valid(variables: dict[str, Any], label: str) -> None:
    assert validate_dbt_vars(variables) == [], label


def test_real_run_vars_all_have_registered_checks(tmp_path: Path) -> None:
    configs: list[tuple[str, SimulationConfig]] = [("default", _config(_default_raw()))]
    configs += [
        (path.name, _config(yaml.safe_load(path.read_text())))
        for path in sorted(EDGE_CONFIG_DIR.glob("*.yaml"))
    ]
    configs += [
        (f"acq-minwage-{idx}", config)
        for idx, config in enumerate(_acquisition_minimum_wage_configs(tmp_path))
    ]
    configs.append(
        ("grandfathered", _config({**_default_raw(), **load_studio_payload()}))
    )
    base = _config(_default_raw())
    configs.append(("two_designs", apply_two_design_formulas(base)))
    configs += [
        (f"{match}/{core}", apply_single_design_formula(base, match, core))
        for match in MATCH_FAMILIES
        for core in CORE_FAMILIES
    ]
    configs.append(("studio_maximal", _studio_maximal_config()))
    assert len(configs) > 40

    for label, config in configs:
        variables = to_dbt_vars(config, database_path=tmp_path / "run.duckdb")
        _assert_valid(variables, label)
        for extra in _runtime_vars(variables):
            _assert_valid(extra, f"{label} + runtime vars")


def test_frozen_subsystem_seeds_validate() -> None:
    config = _config(_default_raw())
    ensemble = config.ensemble.model_copy(
        update={"frozen_subsystem_seeds": {"termination": 11, "hiring": 12}}
    )
    variables = to_dbt_vars(config.model_copy(update={"ensemble": ensemble}))
    assert variables["random_seed_termination"] == 11
    _assert_valid(variables, "frozen seeds")


@pytest.mark.parametrize(
    "name",
    [
        "foo",
        "custom_var",
        "random_seed_payroll",
        "voluntary_enrollment_income_multipliers_",
        "voluntary_enrollment_income_multipliers_Bad-Name",
        "opt_out_rate_x y",
    ],
)
def test_unregistered_var_is_rejected(name: str) -> None:
    assert validate_dbt_vars({name: 1}) == [
        {
            "section": "engine_variables",
            "field": name,
            "message": "is not a recognized engine variable",
        }
    ]


def test_non_string_var_name_is_rejected() -> None:
    problems = validate_dbt_vars({1: "x"})  # type: ignore[dict-item]
    assert [problem["field"] for problem in problems] == ["1"]


_SHA = hashlib.sha256(b"x").hexdigest()

# name -> (valid values, invalid values) for each var registered by #1348.
NEW_VARS: dict[str, tuple[list[Any], list[Any]]] = {
    "cola_rate": ([0, 0.02, 1], [-0.01, 1.5, "0.02", True, float("nan")]),
    "merit_budget": ([0.035], [2, None]),
    "raise_budget": ([0.04, 1.4, 2], [-1, 2.1, "x"]),
    "raise_coverage": ([0.9, 1], [1.1, None]),
    "raise_flat_share": ([None, 0, 0.5], [1.2, "0.5"]),
    "total_termination_rate": ([0, 0.12], [1.01, None]),
    "new_hire_salary_growth_rate": ([0.03], [-0.1, "0.03"]),
    "promotion_base_increase_pct": ([0.2], [1.5, None]),
    "promotion_distribution_range": ([0.05], [-0.05, "x"]),
    "promotion_normal_std_dev": ([0.02], [2, None]),
    "deferral_match_response_upward_partial_factor": ([0.5], [1.5, "0.5"]),
    "deferral_match_response_downward_partial_factor": ([0.5], [-0.5, None]),
    "target_growth_rate": ([-0.05, 0, 0.15], [1.5, -2, "0.03", None]),
    "promotion_rate_multiplier": ([0, 1.0, 5], [5.1, -1, None]),
    "promotion_max_cap_amount": ([0, 500000], [-1, "500000", float("inf")]),
    "hire_pay_ratio": ([0.5, 1.0, 1.5], [0.4, 1.6, None]),
    "market_scenario_adjustment": ([-5, 0, 10], [500, "5", None]),
    "employer_core_points_pre_service_rate": ([0, 1.0, 100], [101, -1, None]),
    "employer_core_integration_level_value": (
        [None, -5, 0, 80.0, 50000],
        ["x", float("inf")],
    ),
    "employer_core_points_min_service_years": ([1, 3], [0, 2.5, "3", True]),
    "voluntary_enrollment_income_multipliers_low": ([0.7, 1.25, -0.1], ["1"]),
    "voluntary_enrollment_job_level_multipliers_manager": ([1.1], [None]),
    "year_over_year_conversion_income_multipliers_low_income": ([0.8], [float("nan")]),
    "year_over_year_conversion_tenure_multipliers_new_employee": ([0.7], ["0.7"]),
    "shared_pay_scale": ([True, False], [1, "true", None]),
    "new_hire_eligibility_match_census": ([False], [0]),
    "enforce_contracts": ([True], ["yes"]),
    "deterministic_execution": ([True], [1]),
    "dbt_threads": ([1, 6], [0, -1, 1.5, "6", True]),
    "event_shards": ([1], [0, None]),
    "max_parallel_years": ([1], [0, "1"]),
    "deferral_spread_max_lift": ([0, 4], [-1, 4.5]),
    "shard_id": ([0, 3], [-1, "0"]),
    "total_shards": ([1, 2], [0, None]),
    "thread_local_seed": ([0, 2**31 - 1], [-1, "1"]),
    "model_execution_order": ([0, 12], [-1, 1.0]),
    "random_seed_termination": ([-1, 0, 42], ["42", True]),
    "random_seed_hiring": ([-7], [None]),
    "random_seed_promotion": ([7], [1.5]),
    "plan_eligibility_minimum_age": ([0, 21], [22, -1, 18.0, None]),
    "event_generation_mode": (["sql"], ["polars", "", None]),
    "contribution_wage_evidence_path": (
        ["", "/runs/o'brien run/run.wage_evidence.parquet", "/runs/a\xa0b.parquet"],
        [None, 1, "/runs/a\x00b.parquet"],
    ),
    "hazard_params_hash": ([_SHA], ["default", _SHA.upper(), _SHA + "\n", None]),
    "model_execution_id": (
        [
            "1a2b3c4d:model_001:int_x:int_x:1",
            "1a2b3c4d:model_002:staging.*:staging.*",
            "tag:foundation +int_x",
        ],
        ["", "x'y", 'x"y', "a\\b", "{x}", "a\n", "x" * 513, None],
    ),
    "temp_directory": (
        ["/var/spill/planalign", "relative/spill", "C:\\spill dir", "/runs/caf\xe9"],
        [
            "",
            " ",
            "   ",
            "\xa0",
            "/o'brien",
            '/a"b',
            "/a\x00b",
            "/a\nb",
            "/a\x7fb",
            "/" * 4097,
            None,
            1,
        ],
    ),
}


@pytest.mark.parametrize(
    ("name", "value"),
    [(name, value) for name, (good, _bad) in NEW_VARS.items() for value in good],
)
def test_newly_registered_var_accepts_valid_value(name: str, value: Any) -> None:
    assert validate_dbt_vars({name: value}) == []


@pytest.mark.parametrize(
    ("name", "value"),
    [(name, value) for name, (_good, bad) in NEW_VARS.items() for value in bad],
)
def test_newly_registered_var_rejects_bad_value(name: str, value: Any) -> None:
    problems = validate_dbt_vars({name: value})
    assert [problem["field"] for problem in problems] == [name]
    assert problems[0]["message"] != "is not a recognized engine variable"


# Free-form mapping fields in the config, by their path in the YAML.
FREE_FORM_MAPPINGS = (
    ("enrollment", "voluntary_enrollment", "base_rates_by_age"),
    ("enrollment", "voluntary_enrollment", "income_multipliers"),
    ("enrollment", "voluntary_enrollment", "job_level_multipliers"),
    (
        "enrollment",
        "voluntary_enrollment",
        "deferral_rates",
        "demographic_base_rates",
    ),
    ("enrollment", "year_over_year_conversion", "base_rates_by_age"),
    ("enrollment", "year_over_year_conversion", "income_multipliers"),
    ("enrollment", "year_over_year_conversion", "tenure_multipliers"),
    ("compensation", "promotion_compensation", "advanced", "market_adjustments"),
)
ODD_KEYS = ("Manager", "Low", "low-income", "0-2", "new employee", "25_34")


def _set_path(raw: dict[str, Any], path: tuple[str, ...], value: Any) -> None:
    node = raw
    for key in path[:-1]:
        if not isinstance(node.get(key), dict):
            node[key] = {}
        node = node[key]
    node[path[-1]] = value


@pytest.mark.parametrize("path", FREE_FORM_MAPPINGS, ids=".".join)
def test_free_form_mapping_keys_never_fail_validation(
    path: tuple[str, ...], caplog: pytest.LogCaptureFixture
) -> None:
    raw = _default_raw()
    _set_path(raw, path, {key: 0.5 for key in ODD_KEYS})
    variables = to_dbt_vars(_config(raw))
    assert validate_dbt_vars(variables) == []
    if path[-1] != "market_adjustments":
        assert not any(key.endswith(ODD_KEYS) for key in variables)
        assert f"{'.'.join(path)}.Manager" in caplog.text


def test_known_segments_are_still_exported() -> None:
    raw = _default_raw()
    _set_path(
        raw,
        ("enrollment", "voluntary_enrollment", "job_level_multipliers"),
        {"manager": 1.3, "Manager": 9.0},
    )
    variables = to_dbt_vars(_config(raw))
    assert variables["voluntary_enrollment_job_level_multipliers_manager"] == 1.3


def test_disabled_core_integration_with_negative_level_exports_cleanly() -> None:
    raw = _default_raw()
    raw["employer_core_contribution"] = {
        **(raw.get("employer_core_contribution") or {}),
        "integration": {
            "enabled": False,
            "level_mode": "fixed_dollar",
            "level_value": -5,
            "disparity_rate": 0.0,
        },
    }
    variables = to_dbt_vars(_config(raw))
    assert variables["employer_core_integration_level_value"] == -5
    assert validate_dbt_vars(variables) == []


def test_disabled_studio_core_integration_with_negative_level() -> None:
    raw = _default_raw()
    raw["dc_plan"] = {
        **(raw.get("dc_plan") or {}),
        "core_integration_enabled": False,
        "core_integration_level_mode": "fixed_dollar",
        "core_integration_level_value": -5,
    }
    assert validate_dbt_vars(to_dbt_vars(_config(raw))) == []


def test_negative_frozen_subsystem_seed_validates() -> None:
    config = _config(_default_raw())
    ensemble = config.ensemble.model_copy(
        update={"frozen_subsystem_seeds": {"promotion": -3}}
    )
    variables = to_dbt_vars(config.model_copy(update={"ensemble": ensemble}))
    assert variables["random_seed_promotion"] == -3
    assert validate_dbt_vars(variables) == []


def test_calibration_raise_budget_above_one_validates(tmp_path: Path) -> None:
    from planalign_orchestrator.calibration_runner import (
        CalibrationParameterSet,
        CalibrationRun,
        CalibrationRunner,
    )

    run = CalibrationRun(
        start_year=2025, end_year=2026, database_path=tmp_path / "cal.duckdb"
    )
    runner = CalibrationRunner(run, threads=1)
    runner._config.compensation.raise_budget = 0.04
    runner._apply_param_overrides(
        CalibrationParameterSet(merit_budget=0.9, cola_rate=0.5)
    )
    variables = to_dbt_vars(runner._config, database_path=runner.database_path)
    assert variables["raise_budget"] == pytest.approx(1.4)
    assert validate_dbt_vars(variables) == []
