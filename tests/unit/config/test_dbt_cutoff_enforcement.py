"""Hire-date cutoffs: the auto-enrollment rule, validation, export and warning (#1459).

The SQL tests render the real macros, including ``require_optional_iso_date``,
and evaluate them in DuckDB against hand-written expectations.
"""

from __future__ import annotations

from pathlib import Path
import re
from types import SimpleNamespace
from typing import Any

import duckdb
from jinja2 import StrictUndefined
from jinja2.nativetypes import NativeEnvironment
import pytest
import yaml

from planalign_orchestrator.config import load_simulation_config, to_dbt_vars
from planalign_orchestrator.employer_eligibility_warnings import (
    warn_auto_enrollment_cutoff_after_horizon,
)

pytestmark = [pytest.mark.fast, pytest.mark.config]

ROOT = Path(__file__).resolve().parents[3]
DBT = ROOT / "dbt"
CONFIG_YAML = ROOT / "tests/fixtures/invariant_config.yaml"
NEW_HIRES = "new_hires_only"
ALL_ELIGIBLE = "all_eligible_employees"
MID_HORIZON = "2027-01-01"


def _raise_compiler_error(message: str) -> None:
    raise ValueError(message)


def _macros(**variables: Any) -> Any:
    source = "\n".join(
        (DBT / "macros" / name).read_text()
        for name in (
            "utils/require_optional_iso_date.sql",
            "enrollment_eligibility.sql",
        )
    )
    env = NativeEnvironment(undefined=StrictUndefined)
    return env.from_string(source).make_module(
        {
            "var": lambda name, default=None: variables.get(name, default),
            "modules": SimpleNamespace(re=re),
            "exceptions": SimpleNamespace(raise_compiler_error=_raise_compiler_error),
            "return": lambda value: value,
        }
    )


def _in_scope(
    scope: str,
    cutoff: str | None,
    year: int,
    hire: str | None,
    entry: str | None,
    *,
    pass_entry: bool = True,
) -> Any:
    variables: dict[str, Any] = {"start_year": 2025}
    if cutoff is not None:
        variables["auto_enrollment_hire_date_cutoff"] = cutoff
    predicate = _macros(**variables).is_eligible_for_auto_enrollment_scope(
        "hire", "year", f"'{scope}'", "entry" if pass_entry else None
    )
    with duckdb.connect() as conn:
        row = conn.execute(
            f"SELECT {predicate} FROM "
            "(SELECT ?::INTEGER AS year, ?::DATE AS hire, ?::DATE AS entry)",
            [year, hire, entry],
        ).fetchone()
    assert row is not None
    return row[0]


# (scope, cutoff, simulated year, hire date, plan entry date, expected)
RULE_CASES = [
    # The issue's table: 2027-01-01 cutoff in a 2025 start.
    (NEW_HIRES, MID_HORIZON, 2026, "2026-06-01", "2026-06-01", False),
    (NEW_HIRES, MID_HORIZON, 2027, "2026-06-01", "2027-01-01", False),
    (NEW_HIRES, MID_HORIZON, 2027, "2027-06-01", "2027-06-01", True),
    (NEW_HIRES, MID_HORIZON, 2028, "2027-06-01", "2028-01-01", True),
    # Around the cutoff itself, in a later year.
    (NEW_HIRES, "2026-07-01", 2026, "2026-06-30", "2026-06-30", False),
    (NEW_HIRES, "2026-07-01", 2026, "2026-07-01", "2026-07-01", True),
    (NEW_HIRES, "2026-07-01", 2026, "2026-07-02", "2026-07-02", True),
    # After the cutoff, but neither hired nor first eligible this year.
    (NEW_HIRES, "2026-07-01", 2028, "2026-07-02", "2026-07-02", False),
    # First year: everyone hired on or after the cutoff, whatever the entry year.
    (NEW_HIRES, "2020-01-01", 2025, "2019-12-31", "2019-12-31", False),
    (NEW_HIRES, "2020-01-01", 2025, "2020-01-01", "2020-01-01", True),
    (NEW_HIRES, "2020-01-01", 2025, "2022-05-01", None, True),
    # Missing dates are FALSE, never NULL.
    (NEW_HIRES, MID_HORIZON, 2025, None, None, False),
    (NEW_HIRES, MID_HORIZON, 2027, None, "2027-06-01", False),
    (NEW_HIRES, MID_HORIZON, 2028, "2027-06-01", None, False),
    (NEW_HIRES, MID_HORIZON, 2027, "2027-06-01", None, True),
    # Default cutoff (var unset): later-year hires and deferred entries stay in.
    (NEW_HIRES, None, 2025, "2019-12-31", "2019-12-31", False),
    (NEW_HIRES, None, 2025, "2020-01-01", "2020-01-01", True),
    (NEW_HIRES, None, 2026, "2026-03-01", "2026-03-01", True),
    (NEW_HIRES, None, 2026, "2025-08-01", "2026-01-01", True),
    (NEW_HIRES, None, 2026, "2025-08-01", "2025-08-01", False),
    # All eligible employees: the cutoff alone decides, every year.
    (ALL_ELIGIBLE, MID_HORIZON, 2026, "2026-06-01", "2026-06-01", False),
    (ALL_ELIGIBLE, MID_HORIZON, 2028, "2027-01-01", "2027-01-01", True),
    (ALL_ELIGIBLE, MID_HORIZON, 2028, None, "2028-01-01", False),
]


@pytest.mark.parametrize(
    ("scope", "cutoff", "year", "hire", "entry", "expected"), RULE_CASES
)
def test_auto_enrollment_scope_rule(
    scope: str,
    cutoff: str | None,
    year: int,
    hire: str | None,
    entry: str | None,
    expected: bool,
) -> None:
    assert _in_scope(scope, cutoff, year, hire, entry) is expected


def test_rule_without_an_entry_date_column_uses_the_hire_year() -> None:
    args = (NEW_HIRES, MID_HORIZON, 2028)
    assert _in_scope(*args, "2028-02-01", None, pass_entry=False) is True
    assert _in_scope(*args, "2027-06-01", "2028-01-01", pass_entry=False) is False


def test_blank_cutoff_uses_the_default_and_bad_dates_are_rejected() -> None:
    blank = _macros(auto_enrollment_hire_date_cutoff="  ").get_hire_date_cutoff()
    assert blank.strip() == "2020-01-01"
    with pytest.raises(ValueError, match="auto_enrollment_hire_date_cutoff must be"):
        _macros(auto_enrollment_hire_date_cutoff="2026-02-30").get_hire_date_cutoff()


def _dbt_vars(
    tmp_path: Path,
    *,
    auto_enrollment: dict[str, Any] | None = None,
    dc_plan: dict[str, Any] | None = None,
    escalation_cutoff: str | None = None,
) -> dict[str, Any]:
    raw = yaml.safe_load(CONFIG_YAML.read_text())
    raw["enrollment"]["auto_enrollment"].update(auto_enrollment or {})
    if escalation_cutoff is not None:
        raw["deferral_auto_escalation"]["hire_date_cutoff"] = escalation_cutoff
    if dc_plan is not None:
        raw["dc_plan"] = dc_plan
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(raw))
    return to_dbt_vars(load_simulation_config(path, env_overrides=False))


def test_export_trims_cutoffs_from_yaml_and_studio(tmp_path: Path) -> None:
    from_yaml = _dbt_vars(
        tmp_path,
        auto_enrollment={"hire_date_cutoff": " 2025-01-01 "},
        escalation_cutoff=" 2024-01-01 ",
    )
    assert from_yaml["auto_enrollment_hire_date_cutoff"] == "2025-01-01"
    assert from_yaml["deferral_escalation_hire_date_cutoff"] == "2024-01-01"
    from_studio = _dbt_vars(
        tmp_path, dc_plan={"auto_enroll_hire_date_cutoff": " 2026-01-01 "}
    )
    assert from_studio["auto_enrollment_hire_date_cutoff"] == "2026-01-01"


class _Sink:
    def __init__(self) -> None:
        self.checks: list[str] = []

    def log_warning(self, message: str, **details: Any) -> None:
        self.checks.append(details["check"])


@pytest.mark.parametrize("scope", [NEW_HIRES, ALL_ELIGIBLE])
@pytest.mark.parametrize("source", ["yaml", "studio"])
def test_warns_when_the_cutoff_is_after_the_last_simulated_year(
    tmp_path: Path, scope: str, source: str
) -> None:
    def warn(cutoff: str, enabled: bool = True) -> tuple[str | None, list[str]]:
        if source == "yaml":
            settings: dict[str, Any] = {
                "auto_enrollment": {
                    "enabled": enabled,
                    "scope": scope,
                    "hire_date_cutoff": cutoff,
                }
            }
        else:
            settings = {
                "dc_plan": {
                    "auto_enroll": enabled,
                    "auto_enroll_scope": scope,
                    "auto_enroll_hire_date_cutoff": cutoff,
                }
            }
        sink = _Sink()
        message = warn_auto_enrollment_cutoff_after_horizon(
            _dbt_vars(tmp_path, **settings), 2027, sink=sink
        )
        return message, sink.checks

    message, checks = warn("2028-01-01")
    assert message is not None and "2028-01-01" in message and "2027" in message
    assert checks == ["auto_enrollment_hire_date_cutoff_beyond_horizon"]
    assert warn("2027-12-31") == (None, [])
    assert warn("2028-01-01", enabled=False) == (None, [])
