"""Unit tests for employer core hire-date eligibility cutoff (#1424)."""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path
from typing import Any

import duckdb
import pytest
import yaml
from pydantic import ValidationError

from planalign_api.models.scenario import ScenarioCreate
from planalign_api.models.studio_config import StudioConfig, validate_studio_config
from planalign_api.models.workspace import WorkspaceCreate
from planalign_api.services.workspace_service import WorkspaceService  # noqa: F401
from planalign_api.storage.workspace_storage import WorkspaceStorage
from planalign_orchestrator.config.dbt_var_validation import validate_dbt_vars
from planalign_orchestrator.config.export import (
    _export_core_contribution_vars,
    resolve_core_hired_on_or_after,
    resolve_effective_core_contribution,
    to_dbt_vars,
)
from planalign_orchestrator.config.loader import (
    SimulationConfig,
    load_simulation_config,
)
from planalign_orchestrator.config.workforce import parse_optional_iso_date
from planalign_orchestrator.core_eligibility_warnings import (
    report_missing_hire_dates_for_core_cutoff,
    warn_core_hire_date_after_horizon,
)
from planalign_orchestrator.run_metadata import compute_config_fingerprint

pytestmark = [pytest.mark.fast, pytest.mark.config]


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
    payload["employer_core_contribution"]["eligibility"][
        "hired_on_or_after"
    ] = raw_value
    cfg = SimulationConfig.model_validate(payload)
    exported = to_dbt_vars(cfg)

    assert resolve_core_hired_on_or_after(cfg) == expected
    assert validate_dbt_vars(exported) == []
    core_elig = exported["employer_core_contribution"]["eligibility"]
    if expected is None:
        assert "hired_on_or_after" not in core_elig
    else:
        assert core_elig["hired_on_or_after"] == expected


def test_unquoted_yaml_date_loads_and_exports_as_iso_string(tmp_path: Path) -> None:
    payload = _base_raw()
    payload["employer_core_contribution"]["eligibility"]["hired_on_or_after"] = date(
        2013, 1, 1
    )
    config_path = tmp_path / "cutoff.yaml"
    dumped = yaml.safe_dump(payload, sort_keys=False)
    assert "hired_on_or_after: 2013-01-01" in dumped
    config_path.write_text(dumped)

    cfg = load_simulation_config(config_path, env_overrides=False)
    exported = to_dbt_vars(cfg)
    assert (
        exported["employer_core_contribution"]["eligibility"]["hired_on_or_after"]
        == "2013-01-01"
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
def test_bad_dates_rejected_in_yaml_and_dbt_var_validation(bad_value: object) -> None:
    payload = _base_raw()
    payload["employer_core_contribution"]["eligibility"][
        "hired_on_or_after"
    ] = bad_value
    with pytest.raises(ValidationError, match="hired_on_or_after"):
        SimulationConfig.model_validate(payload)

    problems = validate_dbt_vars(
        {
            "employer_core_contribution": {
                "eligibility": {"hired_on_or_after": bad_value}
            }
        }
    )
    assert any(
        p["field"] == "employer_core_contribution.eligibility.hired_on_or_after"
        for p in problems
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
    with pytest.raises(ValueError, match="core_hired_on_or_after") as caught:
        validate_studio_config({"dc_plan": {"core_hired_on_or_after": bad_value}})
    if isinstance(bad_value, str):
        assert bad_value not in str(caught.value)

    with pytest.raises(ValueError, match="hired_on_or_after"):
        validate_studio_config(
            {
                "employer_core_contribution": {
                    "eligibility": {"hired_on_or_after": bad_value}
                }
            }
        )


def test_mutated_invalid_date_is_not_swallowed_by_export() -> None:
    cfg = _base_config()
    cfg.employer_core_contribution["eligibility"]["hired_on_or_after"] = "2013-02-29"
    with pytest.raises(ValueError, match="hired_on_or_after"):
        _export_core_contribution_vars(cfg)


def test_parse_optional_iso_date_allow_blank_behavior() -> None:
    assert parse_optional_iso_date("", field="x", allow_blank=True) is None
    assert parse_optional_iso_date("   ", field="x", allow_blank=True) is None
    with pytest.raises(ValueError, match="x"):
        parse_optional_iso_date("", field="x", allow_blank=False)


# ---------------------------------------------------------------------------
# Rejected under employer_match.eligibility
# ---------------------------------------------------------------------------


def test_hired_on_or_after_rejected_under_employer_match_eligibility() -> None:
    problems = validate_dbt_vars(
        {"employer_match": {"eligibility": {"hired_on_or_after": "2013-01-01"}}}
    )
    assert [p["field"] for p in problems] == ["employer_match.eligibility"]
    assert "hired_on_or_after" in problems[0]["message"]

    payload = _base_raw()
    payload["employer_match"]["eligibility"]["hired_on_or_after"] = "2013-01-01"
    with pytest.raises(
        ValidationError, match="employer_match.eligibility.hired_on_or_after"
    ):
        SimulationConfig.model_validate(payload)

    with pytest.raises(
        ValueError, match="employer_match.eligibility.hired_on_or_after"
    ):
        validate_studio_config(
            {"employer_match": {"eligibility": {"hired_on_or_after": "2013-01-01"}}}
        )


# ---------------------------------------------------------------------------
# Fingerprint & dbt_vars invariance + null/empty clearing
# ---------------------------------------------------------------------------


def test_omitted_key_keeps_dbt_vars_and_fingerprint_unchanged() -> None:
    omitted = _base_config()
    explicit_none_payload = _base_raw()
    explicit_none_payload["employer_core_contribution"]["eligibility"][
        "hired_on_or_after"
    ] = None
    explicit_none = SimulationConfig.model_validate(explicit_none_payload)

    assert to_dbt_vars(explicit_none) == to_dbt_vars(omitted)
    assert compute_config_fingerprint(explicit_none) == compute_config_fingerprint(
        omitted
    )
    assert (
        "hired_on_or_after"
        not in to_dbt_vars(omitted)["employer_core_contribution"]["eligibility"]
    )


def test_setting_key_changes_dbt_vars_and_fingerprint() -> None:
    baseline = _base_config()
    payload_a = _base_raw()
    payload_a["employer_core_contribution"]["eligibility"][
        "hired_on_or_after"
    ] = "2013-01-01"
    payload_b = _base_raw()
    payload_b["employer_core_contribution"]["eligibility"][
        "hired_on_or_after"
    ] = "2015-06-01"

    cfg_a = SimulationConfig.model_validate(payload_a)
    cfg_b = SimulationConfig.model_validate(payload_b)

    fp_base = compute_config_fingerprint(baseline)
    fp_a = compute_config_fingerprint(cfg_a)
    fp_b = compute_config_fingerprint(cfg_b)
    assert fp_a != fp_base
    assert fp_b != fp_base
    assert fp_a != fp_b


@pytest.mark.parametrize("clear_value", [None, "", "   "])
def test_studio_null_or_empty_clears_inherited_yaml_cutoff(
    clear_value: object,
) -> None:
    baseline = _base_config()
    payload = _base_raw()
    payload["employer_core_contribution"]["eligibility"][
        "hired_on_or_after"
    ] = "2013-01-01"
    payload["dc_plan"]["core_hired_on_or_after"] = clear_value
    cleared = SimulationConfig.model_validate(payload)

    exported = to_dbt_vars(cleared)
    assert (
        "hired_on_or_after" not in exported["employer_core_contribution"]["eligibility"]
    )
    assert exported == to_dbt_vars(baseline)
    assert compute_config_fingerprint(cleared) == compute_config_fingerprint(baseline)

    effective = resolve_effective_core_contribution(payload)
    assert effective is not None
    assert "hired_on_or_after" not in effective.get("eligibility", {})


def test_studio_payload_overrides_yaml_and_clears_workspace_inheritance(
    tmp_path: Path,
) -> None:
    storage = WorkspaceStorage(tmp_path / "workspaces")
    base = _base_raw()
    base["dc_plan"]["core_hired_on_or_after"] = "2013-01-01"
    workspace = storage.create_workspace(WorkspaceCreate(name="Core Cutoff"), base)

    override_scenario = storage.create_scenario(
        workspace.id,
        ScenarioCreate(
            name="Override",
            config_overrides={"dc_plan": {"core_hired_on_or_after": date(2016, 7, 1)}},
        ),
    )
    cleared_scenario = storage.create_scenario(
        workspace.id,
        ScenarioCreate(
            name="Cleared",
            config_overrides={"dc_plan": {"core_hired_on_or_after": ""}},
        ),
    )
    assert override_scenario is not None
    assert cleared_scenario is not None

    # Saved scenario overrides must stay JSON-serializable ISO strings / null.
    assert json.dumps(override_scenario.config_overrides)
    assert override_scenario.config_overrides == {
        "dc_plan": {"core_hired_on_or_after": "2016-07-01"}
    }
    assert cleared_scenario.config_overrides == {
        "dc_plan": {"core_hired_on_or_after": None}
    }

    merged_override = storage.get_merged_config(workspace.id, override_scenario.id)
    merged_cleared = storage.get_merged_config(workspace.id, cleared_scenario.id)
    assert merged_override is not None and merged_cleared is not None

    cfg_override = SimulationConfig.model_validate(merged_override)
    cfg_cleared = SimulationConfig.model_validate(merged_cleared)
    assert (
        to_dbt_vars(cfg_override)["employer_core_contribution"]["eligibility"][
            "hired_on_or_after"
        ]
        == "2016-07-01"
    )
    assert (
        "hired_on_or_after"
        not in to_dbt_vars(cfg_cleared)["employer_core_contribution"]["eligibility"]
    )


def test_studio_config_omitted_field_stays_unset() -> None:
    parsed = StudioConfig.model_validate({"dc_plan": {"auto_enroll": True}})
    assert parsed.model_dump(exclude_unset=True) == {"dc_plan": {"auto_enroll": True}}


def test_dc_plan_only_cutoff_exports_without_yaml_core_block() -> None:
    payload = _base_raw()
    payload.pop("employer_core_contribution", None)
    payload["dc_plan"] = {"core_hired_on_or_after": "2013-01-01"}
    cfg = SimulationConfig.model_validate(payload)
    exported = to_dbt_vars(cfg)
    assert exported["employer_core_contribution"]["eligibility"] == {
        "hired_on_or_after": "2013-01-01"
    }
    assert validate_dbt_vars(exported) == []


# ---------------------------------------------------------------------------
# Run warnings
# ---------------------------------------------------------------------------


def test_warn_after_horizon_only_when_cutoff_exceeds_end_year() -> None:
    sink = _WarningSink()
    assert warn_core_hire_date_after_horizon(None, 2027, sink) is None
    assert warn_core_hire_date_after_horizon("2027-12-31", 2027, sink) is None
    assert sink.calls == []

    message = warn_core_hire_date_after_horizon("2028-01-01", 2027, sink)
    assert message is not None
    assert "2028-01-01" in message
    assert "2027" in message
    assert len(sink.calls) == 1
    assert sink.calls[0][1]["check"] == "core_hired_on_or_after_beyond_horizon"


def test_report_missing_hire_dates_warns_with_count_only_and_skips_cleanly() -> None:
    sink = _WarningSink()
    with duckdb.connect(":memory:") as conn:
        # Missing staging table is advisory and never raises.
        assert (
            report_missing_hire_dates_for_core_cutoff(conn, "2013-01-01", sink) is None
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

        # Unset cutoff produces no warning.
        assert report_missing_hire_dates_for_core_cutoff(conn, None, sink) is None
        assert sink.calls == []

        message = report_missing_hire_dates_for_core_cutoff(conn, "2013-01-01", sink)
        assert message is not None
        assert "2 active employee(s)" in message
        assert "missing_hire_date" in message
        assert "2013-01-01" in message
        assert "SECRET_" not in message
        assert len(sink.calls) == 1
        assert sink.calls[0][1]["check"] == "core_cutoff_missing_hire_date"

        # Clean active rows stay silent even if terminated rows lack hire date.
        conn.execute(
            "DELETE FROM stg_census_data WHERE employee_termination_date IS NULL "
            "AND employee_hire_date IS NULL"
        )
        assert (
            report_missing_hire_dates_for_core_cutoff(conn, "2013-01-01", sink) is None
        )
        assert len(sink.calls) == 1


@pytest.mark.fast
def test_config_diff_treats_yaml_date_and_iso_string_as_same() -> None:
    from datetime import date as _date

    from planalign_api.services.config_diff_service import _same

    assert _same(_date(2013, 1, 1), "2013-01-01")
    assert _same(
        {"hired_on_or_after": _date(2013, 1, 1)}, {"hired_on_or_after": "2013-01-01"}
    )
    assert not _same(_date(2013, 1, 1), "2013-01-02")
