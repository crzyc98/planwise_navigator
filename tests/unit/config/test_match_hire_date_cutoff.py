"""Unit tests for employer match hire-date eligibility cutoff (#1425)."""

from __future__ import annotations

import json
import logging
import re
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import duckdb
import pytest
import yaml
from jinja2 import StrictUndefined
from jinja2.nativetypes import NativeEnvironment
from pydantic import ValidationError

from planalign_api.models.scenario import ScenarioCreate
from planalign_api.models.studio_config import StudioConfig, validate_studio_config
from planalign_api.models.workspace import WorkspaceCreate
from planalign_api.services.workspace_service import WorkspaceService  # noqa: F401
from planalign_api.storage.workspace_storage import WorkspaceStorage
from planalign_orchestrator.config.dbt_var_validation import validate_dbt_vars
from planalign_orchestrator.config.export import (
    _export_employer_match_vars,
    resolve_core_hired_on_or_after,
    resolve_match_hired_on_or_after,
    to_dbt_vars,
)
from planalign_orchestrator.config.loader import (
    SimulationConfig,
    load_simulation_config,
)
from planalign_orchestrator.config.workforce import EmployerMatchEligibilitySettings
from planalign_orchestrator.employer_eligibility_warnings import (
    report_missing_hire_dates_for_cutoff,
    warn_hire_date_cutoff_after_horizon,
)
from planalign_orchestrator.run_metadata import compute_config_fingerprint

pytestmark = [pytest.mark.fast, pytest.mark.config]

MACROS_DIR = Path(__file__).resolve().parents[3] / "dbt/macros"


def _base_raw() -> dict[str, Any]:
    return yaml.safe_load(Path("config/simulation_config.yaml").read_text())


def _base_config() -> SimulationConfig:
    return SimulationConfig.model_validate(_base_raw())


class _WarningSink:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []

    def log_warning(self, message: str, **kwargs: object) -> None:
        self.calls.append((message, kwargs))


# ---------------------------------------------------------------------------
# Parsing & validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw_value", "expected"),
    [
        ("2013-01-01", "2013-01-01"),
        ("2012-02-29", "2012-02-29"),
        (date(2013, 1, 1), "2013-01-01"),
        (None, None),
    ],
)
def test_valid_iso_dates_parse_and_export_from_yaml(
    raw_value: object, expected: str | None
) -> None:
    payload = _base_raw()
    payload["employer_match"]["eligibility"]["hired_on_or_after"] = raw_value
    cfg = SimulationConfig.model_validate(payload)
    exported = to_dbt_vars(cfg)

    assert resolve_match_hired_on_or_after(cfg) == expected
    assert validate_dbt_vars(exported) == []
    match_elig = exported["employer_match"]["eligibility"]
    if expected is None:
        assert "hired_on_or_after" not in match_elig
    else:
        assert match_elig["hired_on_or_after"] == expected


def test_unquoted_yaml_date_loads_and_exports_as_iso_string(tmp_path: Path) -> None:
    payload = _base_raw()
    payload["employer_match"]["eligibility"]["hired_on_or_after"] = date(2013, 1, 1)
    config_path = tmp_path / "match_cutoff.yaml"
    dumped = yaml.safe_dump(payload, sort_keys=False)
    assert "hired_on_or_after: 2013-01-01" in dumped
    config_path.write_text(dumped)

    cfg = load_simulation_config(config_path, env_overrides=False)
    exported = to_dbt_vars(cfg)
    assert (
        exported["employer_match"]["eligibility"]["hired_on_or_after"] == "2013-01-01"
    )
    assert validate_dbt_vars(exported) == []


@pytest.mark.parametrize(
    "bad_value",
    [
        "",
        " ",
        "2013-02-29",
        "2013-1-1",
        "2013/01/01",
        "yesterday",
        " 2013-01-01",
        "2013-01-01 ",
        "2013-01-01'; DROP TABLE x; --",
        "2013-01-01 {{ var('x') }}",
        20130101,
        True,
        datetime(2013, 1, 1, 0, 0),
    ],
)
def test_bad_dates_rejected_in_yaml_model_and_dbt_var_validation(
    bad_value: object,
) -> None:
    with pytest.raises(ValidationError, match="hired_on_or_after"):
        EmployerMatchEligibilitySettings.model_validate(
            {"hired_on_or_after": bad_value}
        )

    payload = _base_raw()
    payload["employer_match"]["eligibility"]["hired_on_or_after"] = bad_value
    with pytest.raises(ValidationError, match="hired_on_or_after"):
        SimulationConfig.model_validate(payload)

    problems = validate_dbt_vars(
        {"employer_match": {"eligibility": {"hired_on_or_after": bad_value}}}
    )
    assert any(
        p["field"] == "employer_match.eligibility.hired_on_or_after" for p in problems
    )


@pytest.mark.parametrize(
    "bad_value",
    [
        "2013-02-29",
        "2013-1-01",
        "2013/01/01",
        "2013-01-01'; --",
        20130101,
        True,
        datetime(2013, 1, 1, 12, 0),
    ],
)
def test_bad_dates_rejected_in_studio_config_without_echoing_value(
    bad_value: object,
) -> None:
    with pytest.raises(ValueError, match="match_hired_on_or_after") as caught:
        validate_studio_config({"dc_plan": {"match_hired_on_or_after": bad_value}})
    if isinstance(bad_value, str):
        assert bad_value not in str(caught.value)

    with pytest.raises(ValueError, match="hired_on_or_after"):
        validate_studio_config(
            {"employer_match": {"eligibility": {"hired_on_or_after": bad_value}}}
        )


def test_mutated_invalid_date_is_not_swallowed_by_export() -> None:
    cfg = _base_config()
    assert cfg.employer_match is not None
    cfg.employer_match.eligibility.hired_on_or_after = "2013-02-29"
    with pytest.raises(ValueError, match="hired_on_or_after"):
        _export_employer_match_vars(cfg)


# ---------------------------------------------------------------------------
# Fingerprint & dbt_vars invariance + null/empty clearing + independence
# ---------------------------------------------------------------------------


def test_omitted_key_keeps_dbt_vars_and_fingerprint_unchanged() -> None:
    omitted = _base_config()
    explicit_none_payload = _base_raw()
    explicit_none_payload["employer_match"]["eligibility"]["hired_on_or_after"] = None
    explicit_none = SimulationConfig.model_validate(explicit_none_payload)

    assert to_dbt_vars(explicit_none) == to_dbt_vars(omitted)
    assert compute_config_fingerprint(explicit_none) == compute_config_fingerprint(
        omitted
    )
    assert (
        "hired_on_or_after" not in to_dbt_vars(omitted)["employer_match"]["eligibility"]
    )


def test_setting_key_changes_fingerprint_and_preserves_apply_eligibility() -> None:
    baseline = _base_config()
    payload_a = _base_raw()
    payload_a["employer_match"]["apply_eligibility"] = False
    payload_a["employer_match"]["eligibility"]["hired_on_or_after"] = "2013-01-01"
    payload_b = _base_raw()
    payload_b["employer_match"]["apply_eligibility"] = False
    payload_b["employer_match"]["eligibility"]["hired_on_or_after"] = "2015-06-01"

    cfg_a = SimulationConfig.model_validate(payload_a)
    cfg_b = SimulationConfig.model_validate(payload_b)

    exported_a = to_dbt_vars(cfg_a)
    assert exported_a["employer_match"]["apply_eligibility"] is False
    assert (
        exported_a["employer_match"]["eligibility"]["hired_on_or_after"] == "2013-01-01"
    )
    assert compute_config_fingerprint(cfg_a) != compute_config_fingerprint(baseline)
    assert compute_config_fingerprint(cfg_a) != compute_config_fingerprint(cfg_b)


@pytest.mark.parametrize("clear_value", [None, "", "   "])
def test_studio_null_or_empty_clears_inherited_yaml_cutoff(
    clear_value: object,
) -> None:
    baseline = _base_config()
    payload = _base_raw()
    payload["employer_match"]["eligibility"]["hired_on_or_after"] = "2013-01-01"
    payload["dc_plan"]["match_hired_on_or_after"] = clear_value
    cleared = SimulationConfig.model_validate(payload)

    exported = to_dbt_vars(cleared)
    assert "hired_on_or_after" not in exported["employer_match"]["eligibility"]
    assert exported == to_dbt_vars(baseline)
    assert compute_config_fingerprint(cleared) == compute_config_fingerprint(baseline)


def test_studio_payload_overrides_yaml_and_clears_workspace_inheritance(
    tmp_path: Path,
) -> None:
    storage = WorkspaceStorage(tmp_path / "workspaces")
    base = _base_raw()
    base["dc_plan"]["match_hired_on_or_after"] = "2013-01-01"
    workspace = storage.create_workspace(WorkspaceCreate(name="Match Cutoff"), base)

    override_scenario = storage.create_scenario(
        workspace.id,
        ScenarioCreate(
            name="Override",
            config_overrides={"dc_plan": {"match_hired_on_or_after": date(2016, 7, 1)}},
        ),
    )
    cleared_scenario = storage.create_scenario(
        workspace.id,
        ScenarioCreate(
            name="Cleared",
            config_overrides={"dc_plan": {"match_hired_on_or_after": ""}},
        ),
    )
    assert override_scenario is not None
    assert cleared_scenario is not None

    assert json.dumps(override_scenario.config_overrides)
    assert override_scenario.config_overrides == {
        "dc_plan": {"match_hired_on_or_after": "2016-07-01"}
    }
    assert cleared_scenario.config_overrides == {
        "dc_plan": {"match_hired_on_or_after": None}
    }

    merged_override = storage.get_merged_config(workspace.id, override_scenario.id)
    merged_cleared = storage.get_merged_config(workspace.id, cleared_scenario.id)
    assert merged_override is not None and merged_cleared is not None

    cfg_override = SimulationConfig.model_validate(merged_override)
    cfg_cleared = SimulationConfig.model_validate(merged_cleared)
    assert (
        to_dbt_vars(cfg_override)["employer_match"]["eligibility"]["hired_on_or_after"]
        == "2016-07-01"
    )
    assert (
        "hired_on_or_after"
        not in to_dbt_vars(cfg_cleared)["employer_match"]["eligibility"]
    )


def test_dc_plan_only_cutoff_exports_without_yaml_match_block() -> None:
    payload = _base_raw()
    payload.pop("employer_match", None)
    payload["dc_plan"] = {"match_hired_on_or_after": "2013-01-01"}
    cfg = SimulationConfig.model_validate(payload)
    exported = to_dbt_vars(cfg)

    assert exported["employer_match"]["apply_eligibility"] is False
    assert (
        exported["employer_match"]["eligibility"]["hired_on_or_after"] == "2013-01-01"
    )
    assert validate_dbt_vars(exported) == []


def test_core_and_match_cutoffs_are_independent() -> None:
    payload = _base_raw()
    payload["employer_core_contribution"]["eligibility"][
        "hired_on_or_after"
    ] = "2012-01-01"
    payload["employer_match"]["eligibility"]["hired_on_or_after"] = "2018-06-15"
    both = SimulationConfig.model_validate(payload)

    assert resolve_core_hired_on_or_after(both) == "2012-01-01"
    assert resolve_match_hired_on_or_after(both) == "2018-06-15"
    exported = to_dbt_vars(both)
    assert (
        exported["employer_core_contribution"]["eligibility"]["hired_on_or_after"]
        == "2012-01-01"
    )
    assert (
        exported["employer_match"]["eligibility"]["hired_on_or_after"] == "2018-06-15"
    )

    # Clearing only match leaves core intact.
    payload["dc_plan"]["match_hired_on_or_after"] = None
    core_only = SimulationConfig.model_validate(payload)
    assert resolve_core_hired_on_or_after(core_only) == "2012-01-01"
    assert resolve_match_hired_on_or_after(core_only) is None
    exported_core_only = to_dbt_vars(core_only)
    assert (
        exported_core_only["employer_core_contribution"]["eligibility"][
            "hired_on_or_after"
        ]
        == "2012-01-01"
    )
    assert (
        "hired_on_or_after" not in exported_core_only["employer_match"]["eligibility"]
    )


def test_studio_config_omitted_match_cutoff_stays_unset() -> None:
    parsed = StudioConfig.model_validate({"dc_plan": {"auto_enroll": True}})
    assert parsed.model_dump(exclude_unset=True) == {"dc_plan": {"auto_enroll": True}}


# ---------------------------------------------------------------------------
# Run warnings
# ---------------------------------------------------------------------------


def test_match_warn_after_horizon_only_when_cutoff_exceeds_end_year(
    caplog: pytest.LogCaptureFixture,
) -> None:
    sink = _WarningSink()
    assert (
        warn_hire_date_cutoff_after_horizon(None, 2027, kind="match", sink=sink) is None
    )
    assert (
        warn_hire_date_cutoff_after_horizon("2027-12-31", 2027, kind="match", sink=sink)
        is None
    )
    assert sink.calls == []

    message = warn_hire_date_cutoff_after_horizon(
        "2028-01-01", 2027, kind="match", sink=sink
    )
    assert message is not None
    assert "Employer match" in message
    assert "2028-01-01" in message
    assert "2027" in message
    assert len(sink.calls) == 1
    assert sink.calls[0][1]["check"] == "match_hired_on_or_after_beyond_horizon"

    # Without a sink, process log names only the check identifier.
    with caplog.at_level(logging.WARNING):
        warn_hire_date_cutoff_after_horizon("2028-01-01", 2027, kind="match", sink=None)
    assert any(
        "match_hired_on_or_after_beyond_horizon" in rec.message
        and "2028-01-01" not in rec.message
        for rec in caplog.records
    )


def test_match_missing_hire_dates_warns_count_only_and_keeps_process_log_clean(
    caplog: pytest.LogCaptureFixture,
) -> None:
    sink = _WarningSink()
    with duckdb.connect(":memory:") as conn:
        assert (
            report_missing_hire_dates_for_cutoff(
                conn, "2013-01-01", kind="match", sink=sink
            )
            is None
        )
        conn.execute("""
            CREATE TABLE stg_census_data (
                employee_id VARCHAR,
                employee_hire_date DATE,
                employee_termination_date DATE
            )
            """)
        conn.executemany(
            "INSERT INTO stg_census_data VALUES (?, ?, ?)",
            [
                ("SECRET_ACTIVE_1", None, None),
                ("SECRET_ACTIVE_2", None, None),
                ("SECRET_TERM_NULL", None, date(2024, 6, 1)),
                ("SECRET_DATED", date(2015, 1, 1), None),
            ],
        )

        assert (
            report_missing_hire_dates_for_cutoff(conn, None, kind="match", sink=sink)
            is None
        )
        assert sink.calls == []

        message = report_missing_hire_dates_for_cutoff(
            conn, "2013-01-01", kind="match", sink=sink
        )
        assert message is not None
        assert "Match eligibility check: 2 active employee(s)" in message
        assert "missing_hire_date" in message
        assert "2013-01-01" in message
        assert "SECRET_" not in message
        assert len(sink.calls) == 1
        assert sink.calls[0][1]["check"] == "match_cutoff_missing_hire_date"

        # Process-log fallback emits only the check name, never counts or dates.
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            report_missing_hire_dates_for_cutoff(
                conn, "2013-01-01", kind="match", sink=None
            )
        assert any(
            "match_cutoff_missing_hire_date" in rec.message
            and "2 active" not in rec.message
            and "2013-01-01" not in rec.message
            for rec in caplog.records
        )


# ---------------------------------------------------------------------------
# Jinja macro date guard & match-magnet ceiling resolution
# ---------------------------------------------------------------------------


def _dbt_macro_module(**variables: Any) -> Any:
    source = "\n".join(
        (MACROS_DIR / rel).read_text()
        for rel in (
            "utils/require_optional_iso_date.sql",
            "get_tiered_match_rate.sql",
            "get_points_based_match_rate.sql",
            "resolve_match_magnet_ceiling.sql",
        )
    )

    def _raise_compiler_error(msg: str) -> None:
        raise ValueError(msg)

    env = NativeEnvironment(undefined=StrictUndefined)
    return env.from_string(source).make_module(
        {
            "var": lambda name, default=None: variables.get(name, default),
            "modules": SimpleNamespace(re=re),
            "exceptions": SimpleNamespace(raise_compiler_error=_raise_compiler_error),
            "return": lambda x: x,
        }
    )


def test_require_optional_iso_date_macro_validates_strictly() -> None:
    mod = _dbt_macro_module()
    assert mod.require_optional_iso_date(None, "x") is None
    assert mod.require_optional_iso_date("", "x") is None
    assert mod.require_optional_iso_date("2013-01-01", "x") == "2013-01-01"
    assert mod.require_optional_iso_date(date(2012, 2, 29), "x") == "2012-02-29"

    for bad in ("2013-02-29", "2013-1-1", "2013-01-01'; --", True, 20130101):
        with pytest.raises(ValueError, match="x must be an ISO date"):
            mod.require_optional_iso_date(bad, "x")


def test_resolve_match_magnet_ceiling_unchanged_when_unset_and_zero_before_cutoff() -> (
    None
):
    unset_mod = _dbt_macro_module()
    sql_without_hire = unset_mod.resolve_match_magnet_ceiling(
        "deferral_based", "yos", "pts", 0.05, "design_id"
    )
    sql_with_hire = unset_mod.resolve_match_magnet_ceiling(
        "deferral_based", "yos", "pts", 0.05, "design_id", "hire_date"
    )
    assert sql_with_hire == sql_without_hire

    cutoff_mod = _dbt_macro_module(
        employer_match={"eligibility": {"hired_on_or_after": "2013-01-01"}}
    )
    cutoff_sql = cutoff_mod.resolve_match_magnet_ceiling(
        "deferral_based", "yos", "pts", 0.05, "design_id", "hire_date"
    )
    with duckdb.connect(":memory:") as conn:
        rows = conn.execute(f"""
            WITH sample(id, hire_date, yos, pts, design_id) AS (
                VALUES
                    ('null_hire', CAST(NULL AS DATE), 10, 50, 'default'),
                    ('pre', DATE '2012-12-31', 10, 50, 'default'),
                    ('on', DATE '2013-01-01', 10, 50, 'default'),
                    ('post', DATE '2020-06-15', 5, 40, 'default')
            )
            SELECT id, {cutoff_sql} AS ceiling
            FROM sample
            """).fetchall()
    result = {row[0]: float(row[1]) for row in rows}
    assert result == {
        "null_hire": 0.0,
        "pre": 0.0,
        "on": pytest.approx(0.05),
        "post": pytest.approx(0.05),
    }


def test_archived_config_records_a_cleared_match_cutoff() -> None:
    from planalign_api.services.simulation.run_archiver import _effective_config

    inherited = {
        "employer_match": {"eligibility": {"hired_on_or_after": "2013-01-01"}},
        "dc_plan": {},
    }
    cleared = {
        "employer_match": {"eligibility": {"hired_on_or_after": "2013-01-01"}},
        "dc_plan": {"match_hired_on_or_after": None},
    }
    replaced = {
        "employer_match": {"eligibility": {"hired_on_or_after": "2013-01-01"}},
        "dc_plan": {"match_hired_on_or_after": "2016-07-01"},
    }

    assert _effective_config(inherited) is inherited
    assert "hired_on_or_after" not in (
        _effective_config(cleared)["employer_match"]["eligibility"]
    )
    assert (
        _effective_config(replaced)["employer_match"]["eligibility"][
            "hired_on_or_after"
        ]
        == "2016-07-01"
    )
    # The input is left as the engine saw it.
    assert cleared["employer_match"]["eligibility"] == {
        "hired_on_or_after": "2013-01-01"
    }


def test_effective_year_warns_when_the_match_cutoff_differs() -> None:
    from planalign_api.services.effective_year import history_dependent_settings

    base = {"dc_plan": {"match_tiers": [1]}}
    studio = {"dc_plan": {"match_tiers": [1], "match_hired_on_or_after": "2013-01-01"}}
    engine = {
        "dc_plan": {"match_tiers": [1]},
        "employer_match": {"eligibility": {"hired_on_or_after": "2013-01-01"}},
    }

    assert history_dependent_settings(base, base) == []
    assert history_dependent_settings(base, studio) == ["match hire-date limit"]
    assert history_dependent_settings(base, engine) == ["match hire-date limit"]
