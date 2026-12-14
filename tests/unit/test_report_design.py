"""The report's plain-words plan design states what the engine does."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from planalign_api.services.report_design import (
    ENGINE_AUTO_ENROLL_CUTOFF,
    ENGINE_AUTO_ENROLL_SCOPE,
    NOT_RECORDED,
    _band_percents,
    describe_assigned_designs,
    describe_plan_design,
)

pytestmark = [pytest.mark.fast]

ROOT = Path(__file__).resolve().parents[2]
ON = {"auto_enroll": True, "default_deferral_percent": 6.0}


def _design(dc: dict[str, Any], **config: Any):
    return describe_plan_design({"dc_plan": dc, **config})


# --------------------------------------------------------------------------
# Auto-enrollment scope and hire-date cutoff
# --------------------------------------------------------------------------
def test_engine_defaults_match_the_dbt_macro():
    macro = (ROOT / "dbt/macros/enrollment_eligibility.sql").read_text()
    assert f"var('auto_enrollment_scope', '{ENGINE_AUTO_ENROLL_SCOPE}')" in macro
    assert (
        f"var('auto_enrollment_hire_date_cutoff', '{ENGINE_AUTO_ENROLL_CUTOFF}')"
        in macro
    )


def test_all_eligible_scope_applies_the_hire_date_cutoff():
    text = _design(
        {
            **ON,
            "auto_enroll_scope": "all_eligible",
            "auto_enroll_hire_date_cutoff": "2024-01-01",
        }
    ).auto_enrollment
    assert text == (
        "Eligible employees hired on or after 2024-01-01 who are not yet enrolled "
        "are auto-enrolled at 6% of pay and may opt out."
    )


@pytest.mark.parametrize("blank", ["", "  ", None])
def test_blank_cutoff_states_the_engine_default(blank):
    text = _design(
        {
            **ON,
            "auto_enroll_scope": "all_eligible",
            "auto_enroll_hire_date_cutoff": blank,
        },
        enrollment={"auto_enrollment": {"hire_date_cutoff": "2010-01-01"}},
    ).auto_enrollment
    # export removes the var for a blank dc_plan value, so dbt's default wins.
    assert "hired on or after 2020-01-01 (the engine default)" in text


def test_new_hires_only_cutoff_applies_to_the_first_year_only():
    text = _design(
        {
            **ON,
            "auto_enroll_scope": "new_hires_only",
            "auto_enroll_hire_date_cutoff": "2025-01-01",
        }
    ).auto_enrollment
    assert text == (
        "In the first plan year, eligible employees hired on or after 2025-01-01 "
        "who are not yet enrolled are auto-enrolled at 6% of pay; after that, only "
        "each year's new hires are. Employees may opt out."
    )


def test_scope_and_cutoff_fall_back_like_the_export():
    inherited = _design(
        {"auto_enroll": True},
        enrollment={
            "auto_enrollment": {
                "scope": "new_hires_only",
                "hire_date_cutoff": "2023-06-01",
                "default_deferral_rate": 0.04,
            }
        },
    ).auto_enrollment
    assert inherited.startswith("In the first plan year")
    assert "on or after 2023-06-01 who" in inherited and "at 4% of pay" in inherited

    default = _design({"auto_enroll": True}).auto_enrollment
    assert default == (
        "Eligible employees hired on or after 2020-01-01 (the engine default) who "
        "are not yet enrolled are auto-enrolled and may opt out."
    )
    assert _design({**ON, "auto_enroll_scope": "odd"}).auto_enrollment == NOT_RECORDED


# --------------------------------------------------------------------------
# Units of every printed rate
# --------------------------------------------------------------------------
PERCENT_TIER = {
    "service_years_min": 0,
    "service_years_max": None,
    "match_rate": 70,
    "max_deferral_pct": 8,
}
FRACTION_TIER = {
    "service_years_min": 0,
    "service_years_max": None,
    "match_rate": 0.7,
    "max_deferral_pct": 0.08,
}
LEGACY_TIER = {"min_years": 0, "max_years": None, "rate": 70.0, "max_deferral_pct": 8.0}


@pytest.mark.parametrize("tier", [PERCENT_TIER, FRACTION_TIER, LEGACY_TIER])
def test_graded_match_reads_whole_percent_and_fraction_tiers(tier):
    match = _design(
        {"match_status": "graded_by_service", "match_graded_schedule": [tier]}
    ).match
    assert match == "By years of service. 0+ years: 70% of up to 8% deferred."


@pytest.mark.parametrize("tier", [PERCENT_TIER, FRACTION_TIER, LEGACY_TIER])
def test_band_units_match_the_engine_export(tier):
    from planalign_orchestrator.config import load_simulation_config
    from planalign_orchestrator.config.export import _export_employer_match_vars

    cfg = load_simulation_config(str(ROOT / "config/simulation_config.yaml"))
    cfg.dc_plan = {"match_status": "graded_by_service", "match_graded_schedule": [tier]}
    exported = _export_employer_match_vars(cfg)["employer_match_graded_schedule"][0]
    assert _band_percents(tier) == pytest.approx(
        (exported["rate"], exported["max_deferral_pct"])
    )


def test_legacy_employer_match_schedule_is_not_stated():
    """The engine only exports dc_plan.match_graded_schedule."""
    match = _design(
        {"match_status": "graded_by_service"},
        employer_match={"graded_schedule": [PERCENT_TIER]},
    ).match
    assert match == NOT_RECORDED


def test_core_bands_read_fraction_and_percent_rates():
    core = _design(
        {
            "core_status": "graded_by_service",
            "core_graded_schedule": [
                {
                    "service_years_min": 0,
                    "service_years_max": 5,
                    "contribution_rate": 0.02,
                },
                {"min_years": 5, "max_years": None, "rate": 4.0},
            ],
        }
    ).core
    assert core == (
        "By years of service: 2% (0–5 years), 4% (5+ years), whether or not the "
        "employee defers."
    )


def test_integration_reads_the_studio_percent_key():
    core = _design(
        {
            "core_status": "flat",
            "core_contribution_rate_percent": 3.0,
            "core_integration_enabled": True,
            "core_integration_level_mode": "ss_wage_base",
            "core_integration_disparity_rate_percent": 5.7,
        }
    ).core
    assert core.startswith(
        "3% of pay, plus 5.7% of pay above the Social Security wage base"
    )


def test_deferral_match_states_the_engine_cap():
    tiers = [{"employee_min": 0.0, "employee_max": 0.06, "match_rate": 1.0}]
    capped = _design({"match_tiers": tiers, "match_cap_percent": 0.04}).match
    assert capped == "100% of the first 6% deferred (up to 4% of pay)."
    uncapped = _design({"match_tiers": tiers}).match
    assert (
        uncapped
        == "100% of the first 6% deferred; the cap on the match is not recorded."
    )


# --------------------------------------------------------------------------
# Absent numbers are never printed as zero
# --------------------------------------------------------------------------
def test_absent_numbers_read_not_recorded_not_zero():
    design = _design(
        {
            "auto_escalation": True,
            "match_tiers": [{"employee_min": 0.0, "employee_max": 0.03}],
            "core_status": "flat",
            "core_integration_enabled": True,
            "core_integration_level_mode": "fixed_dollar",
        }
    )
    assert design.escalation == (
        "Deferrals rise each year (cap not recorded); the yearly increase is not "
        "recorded."
    )
    assert design.match == NOT_RECORDED
    assert design.core == NOT_RECORDED
    graded = _design(
        {
            "match_status": "graded_by_service",
            "match_graded_schedule": [{"service_years_min": 0, "match_rate": 0.5}],
            "core_status": "graded_by_service",
            "core_graded_schedule": [{"service_years_min": 0}],
        }
    )
    assert graded.match == NOT_RECORDED and graded.core == NOT_RECORDED
    for text in (*design.model_dump().values(), *graded.model_dump().values()):
        assert not re.search(r"(?<![\d.])0%", text), text


def test_integration_without_level_or_rate_says_so():
    core = _design(
        {
            "core_contribution_rate_percent": 2.0,
            "core_integration_enabled": True,
            "core_integration_level_mode": "fixed_dollar",
        }
    ).core
    assert core == (
        "2% of pay, plus an extra contribution on pay above an integration level "
        "that is not recorded (rate not recorded), whether or not the employee "
        "defers."
    )


# --------------------------------------------------------------------------
# Core and match hire-date limits (#1427)
# --------------------------------------------------------------------------
def test_core_and_match_hire_date_limits_in_dc_plan():
    tiers = [{"employee_min": 0.0, "employee_max": 0.06, "match_rate": 1.0}]
    base_dc = {
        "core_contribution_rate_percent": 3.0,
        "match_tiers": tiers,
        "match_cap_percent": 0.04,
    }
    unset = _design(base_dc)
    assert unset.core == "3% of pay, whether or not the employee defers."
    assert unset.match == "100% of the first 6% deferred (up to 4% of pay)."

    limited = _design(
        {
            **base_dc,
            "core_hired_on_or_after": "2013-01-01",
            "match_hired_on_or_after": "2015-06-01",
        }
    )
    assert limited.core == (
        "3% of pay, whether or not the employee defers. "
        "Applies only to employees hired on or after 2013-01-01."
    )
    assert limited.match == (
        "100% of the first 6% deferred (up to 4% of pay). "
        "Applies only to employees hired on or after 2015-06-01."
    )


def test_hire_date_limits_work_for_engine_key_only_config_without_dc_plan():
    design = describe_plan_design(
        {
            "enrollment": {"auto_enrollment": {"enabled": True}},
            "employer_core_contribution": {
                "eligibility": {"hired_on_or_after": "2013-01-01"}
            },
            "employer_match": {"eligibility": {"hired_on_or_after": "2018-01-01"}},
        }
    )
    assert design.eligibility == NOT_RECORDED
    assert design.auto_enrollment == NOT_RECORDED
    assert design.escalation == NOT_RECORDED
    assert design.core == (
        "Applies only to employees hired on or after 2013-01-01 (formula not recorded)."
    )
    assert design.match == (
        "Applies only to employees hired on or after 2018-01-01 (formula not recorded)."
    )

    core_only = describe_plan_design(
        {
            "employer_core_contribution": {
                "eligibility": {"hired_on_or_after": "2013-01-01"}
            },
        }
    )
    assert core_only.match == NOT_RECORDED
    assert "2013-01-01" in core_only.core


def test_hire_date_limits_precedence_and_clearing_with_both_keys():
    tiers = [{"employee_min": 0.0, "employee_max": 0.06, "match_rate": 1.0}]
    base_dc = {
        "core_contribution_rate_percent": 3.0,
        "match_tiers": tiers,
        "match_cap_percent": 0.04,
    }
    engine_sections = {
        "employer_core_contribution": {
            "eligibility": {"hired_on_or_after": "2013-01-01"}
        },
        "employer_match": {"eligibility": {"hired_on_or_after": "2014-01-01"}},
    }
    inherited = _design(base_dc, **engine_sections)
    assert "hired on or after 2013-01-01" in inherited.core
    assert "hired on or after 2014-01-01" in inherited.match

    replaced = _design(
        {
            **base_dc,
            "core_hired_on_or_after": "2020-01-01",
            "match_hired_on_or_after": "2021-01-01",
        },
        **engine_sections,
    )
    assert "2020-01-01" in replaced.core and "2013-01-01" not in replaced.core
    assert "2021-01-01" in replaced.match and "2014-01-01" not in replaced.match

    for clear_value in (None, "", "   "):
        cleared = _design(
            {
                **base_dc,
                "core_hired_on_or_after": clear_value,
                "match_hired_on_or_after": clear_value,
            },
            **engine_sections,
        )
        assert cleared.core == "3% of pay, whether or not the employee defers."
        assert cleared.match == "100% of the first 6% deferred (up to 4% of pay)."


def test_disabled_core_or_match_does_not_add_hire_date_limit():
    design = _design(
        {
            "core_enabled": False,
            "core_hired_on_or_after": "2013-01-01",
            "match_enabled": False,
            "match_hired_on_or_after": "2015-01-01",
        }
    )
    assert design.core == "No core contribution."
    assert design.match == "No employer match."


def test_engine_switch_off_suppresses_the_limit_when_dc_plan_has_no_switch():
    config = {
        "dc_plan": {"core_contribution_rate_percent": 3},
        "employer_core_contribution": {
            "enabled": False,
            "eligibility": {"hired_on_or_after": "2013-01-01"},
        },
    }
    assert "hired on or after" not in describe_plan_design(config).core


def test_malformed_hire_date_does_not_stop_the_report():
    config = {
        "dc_plan": {"core_contribution_rate_percent": 3},
        "employer_core_contribution": {
            "eligibility": {"hired_on_or_after": "2013-1-1"}
        },
        "employer_match": {"eligibility": {"hired_on_or_after": 20130101}},
    }
    design = describe_plan_design(config)
    assert "hired on or after" not in design.core
    assert "hired on or after" not in design.match
    assert (
        describe_plan_design(
            {"employer_match": {"eligibility": {"hired_on_or_after": "nope"}}}
        ).match
        == NOT_RECORDED
    )


def test_run_wide_match_status_none_reads_as_no_match():
    config = {
        "dc_plan": {"match_status": "none"},
        "employer_match": {"eligibility": {"hired_on_or_after": "2020-01-01"}},
    }
    assert describe_plan_design(config).match == "No employer match."


def test_engine_section_none_status_reads_as_off_when_dc_plan_sets_none():
    config = {
        "dc_plan": {"core_contribution_rate_percent": 3},
        "employer_core_contribution": {"status": "none"},
        "employer_match": {"employer_match_status": "none"},
    }
    design = describe_plan_design(config)
    assert design.core == "No core contribution."
    assert design.match == "No employer match."


def test_dc_plan_status_wins_over_an_engine_section_none():
    config = {
        "dc_plan": {"core_status": "flat", "core_contribution_rate_percent": 3},
        "employer_core_contribution": {"status": "none"},
    }
    assert describe_plan_design(config).core != "No core contribution."


# --------------------------------------------------------------------------
# Grandfathered / multi-design reports (#1430)
# --------------------------------------------------------------------------
def test_single_design_report_output_is_byte_identical_pinned():
    """Pin exact single-design ReportPlanDesign output and HTML rendering."""
    from datetime import datetime, timezone

    from planalign_api.models.report import ReportScenario, ScenarioReport
    from planalign_api.services.report_render import render_html

    dc_plan = {
        "eligibility_months": 3,
        "auto_enroll": True,
        "auto_enroll_scope": "new_hires_only",
        "auto_enroll_hire_date_cutoff": "2020-01-01",
        "default_deferral_percent": 3.0,
        "auto_escalation": True,
        "escalation_mode": "automatic",
        "escalation_rate_percent": 1.0,
        "escalation_cap_percent": 10.0,
        "match_enabled": True,
        "match_status": "deferral_based",
        "match_tiers": [
            {"employee_min": 0.0, "employee_max": 0.03, "match_rate": 1.0},
            {"employee_min": 0.03, "employee_max": 0.05, "match_rate": 0.5},
        ],
        "match_cap_percent": 0.04,
        "match_min_hours_annual": 1000,
        "match_require_year_end_active": True,
        "core_enabled": True,
        "core_status": "flat",
        "core_contribution_rate_percent": 2.0,
    }
    design = describe_plan_design({"dc_plan": dc_plan})
    assert design.model_dump() == {
        "eligibility": "Eligible to defer after 3 months of service.",
        "auto_enrollment": (
            "In the first plan year, eligible employees hired on or after 2020-01-01 "
            "who are not yet enrolled are auto-enrolled at 3% of pay; after that, "
            "only each year's new hires are. Employees may opt out."
        ),
        "escalation": "Deferrals rise 1% a year, up to 10% of pay.",
        "match": (
            "100% of the first 3%, then 50% of the next 2% deferred (up to 4% of pay). "
            "Requires 1,000 hours in the year and employment on the last day of the year."
        ),
        "core": "2% of pay, whether or not the employee defers.",
    }
    # Empty rules or single-design assignment stay on the identical single-design path.
    assert describe_assigned_designs({"dc_plan": dc_plan}) is None
    assert (
        describe_plan_design(
            {
                "dc_plan": dc_plan,
                "plan_design_assignment": {
                    "default_plan_design_id": "only",
                    "rules": [],
                },
            }
        )
        == design
    )
    assert (
        describe_plan_design(
            {
                "dc_plan": dc_plan,
                "plan_design_assignment": {
                    "default_plan_design_id": "only",
                    "rules": [{"cutoff": "2018-01-01", "plan_design_id": "only"}],
                },
            }
        )
        == design
    )
    report = ScenarioReport(
        title="Plan design and employer cost: Baseline",
        generated_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        anchor_scenario_id="s1",
        scenarios=[
            ReportScenario(
                scenario_id="s1",
                name="Baseline",
                is_anchor=True,
                missing_reason="Not run yet.",
                design=design,
            )
        ],
    )
    html = render_html(report)
    assert (
        "<td>100% of the first 3%, then 50% of the next 2% deferred (up to 4% of pay). "
        "Requires 1,000 hours in the year and employment on the last day of the year.</td>"
        in html
    )
    assert "<td>2% of pay, whether or not the employee defers.</td>" in html


def test_grandfathered_two_design_report_describes_each_design_and_none():
    config = {
        "dc_plan": {
            "eligibility_months": 3,
            "auto_enroll": False,
            "auto_escalation": False,
            "match_enabled": True,
            "core_enabled": True,
            "match_min_hours_annual": 1000,
        },
        "plan_design_assignment": {
            "default_plan_design_id": "existing_employees",
            "rules": [
                {
                    "type": "hire_date_cutoff",
                    "cutoff": "2018-01-01",
                    "plan_design_id": "new_hires",
                }
            ],
        },
        "plan_design_parameters": {
            "existing_employees": {
                "match": {
                    "family": "deferral_based",
                    "cap_percent": 0.04,
                    "tiers": [
                        {"employee_min": 0.0, "employee_max": 0.03, "match_rate": 1.0},
                        {"employee_min": 0.03, "employee_max": 0.05, "match_rate": 0.5},
                    ],
                },
                "employer_core": {
                    "family": "flat",
                    "contribution_rate": 0.03,
                    "integration_enabled": False,
                },
            },
            "new_hires": {
                "match": {"family": "none"},
                "employer_core": {"family": "none"},
            },
        },
    }
    design = describe_plan_design(config)
    assert design.match == (
        "Hired before 2018-01-01 (existing_employees): 100% of the first 3%, "
        "then 50% of the next 2% deferred (up to 4% of pay). "
        "Hired on or after 2018-01-01 (new_hires): No match. "
        "Requires 1,000 hours in the year."
    )
    assert design.core == (
        "Hired before 2018-01-01 (existing_employees): 3% of pay, whether or not "
        "the employee defers. "
        "Hired on or after 2018-01-01 (new_hires): No core contribution."
    )
    assert not re.search(r"(?<![\d.])0%", design.match)
    assert not re.search(r"(?<![\d.])0%", design.core)


def test_grandfathered_report_supports_three_designs_and_engine_units_without_dc_plan():
    config = {
        "plan_design_assignment": {
            "default_plan_design_id": "legacy",
            "rules": [
                {"cutoff": "2022-01-01", "plan_design_id": "newest"},
                {"cutoff": "2018-01-01", "plan_design_id": "mid"},
            ],
        },
        "plan_design_parameters": {
            "legacy": {
                "match": {"family": "none"},
                "employer_core": {
                    "family": "graded_by_service",
                    "graded_schedule": [
                        {"min_years": 0, "max_years": 5, "rate": 0.025},
                        {"min_years": 5, "max_years": None, "rate": 0.05},
                    ],
                    "integration_enabled": False,
                },
            },
            "mid": {
                "match": {
                    "family": "graded_by_service",
                    "graded_schedule": [
                        {
                            "min_value": 0,
                            "max_value": None,
                            "match_rate": 0.5,
                            "max_deferral_pct": 0.06,
                        }
                    ],
                },
                "employer_core": {
                    "family": "points_based",
                    "points_min_service_years": 2,
                    "points_pre_service_rate": 1.5,
                    "points_schedule": [
                        {"min_points": 0, "max_points": 50, "rate": 3.0},
                        {"min_points": 50, "max_points": None, "rate": 5.0},
                    ],
                    "integration_enabled": True,
                    "integration_level_mode": "ss_wage_base",
                    "integration_disparity_rate": 0.02,
                },
            },
            "newest": {
                "match": {
                    "family": "deferral_based",
                    "cap_percent": 0.04,
                    "tiers": [
                        {"employee_min": 0.0, "employee_max": 0.04, "match_rate": 1.0}
                    ],
                },
                "employer_core": {"family": "none"},
            },
        },
    }
    design = describe_plan_design(config)
    assert "Hired before 2018-01-01 (legacy): No match." in design.match
    assert (
        "Hired 2018-01-01 to before 2022-01-01 (mid): "
        "By years of service. 0+ years: 50% of up to 6% deferred."
    ) in design.match
    assert (
        "Hired on or after 2022-01-01 (newest): 100% of the first 4% deferred "
        "(up to 4% of pay)."
    ) in design.match
    assert (
        "Hired before 2018-01-01 (legacy): By years of service: 2.5% (0–5 years), "
        "5% (5+ years), whether or not the employee defers."
    ) in design.core
    assert (
        "Hired 2018-01-01 to before 2022-01-01 (mid): By points (age plus years of "
        "service): 1.5% until 2 years of service, then 3% (0–50 points), "
        "5% (50+ points), plus 2% of pay above the Social Security wage base, "
        "whether or not the employee defers."
    ) in design.core
    assert "Hired on or after 2022-01-01 (newest): No core contribution." in design.core


def test_grandfathered_report_respects_run_wide_off_switches():
    base = {
        "plan_design_assignment": {
            "default_plan_design_id": "existing",
            "rules": [{"cutoff": "2018-01-01", "plan_design_id": "new_hires"}],
        },
        "plan_design_parameters": {
            "existing": {
                "match": {
                    "family": "deferral_based",
                    "cap_percent": 0.04,
                    "tiers": [
                        {"employee_min": 0.0, "employee_max": 0.04, "match_rate": 1.0}
                    ],
                },
                "employer_core": {
                    "family": "flat",
                    "contribution_rate": 0.03,
                    "integration_enabled": False,
                },
            },
            "new_hires": {
                "match": {"family": "none"},
                "employer_core": {
                    "family": "flat",
                    "contribution_rate": 0.05,
                    "integration_enabled": False,
                },
            },
        },
    }
    dc_none = describe_plan_design(
        {**base, "dc_plan": {"core_status": "none", "match_status": "none"}}
    )
    assert dc_none.core == "No core contribution."
    assert dc_none.match == "No employer match."

    engine_none = describe_plan_design(
        {
            **base,
            "employer_core_contribution": {"status": "none"},
            "employer_match": {"employer_match_status": "none"},
        }
    )
    assert engine_none.core == "No core contribution."
    assert engine_none.match == "No employer match."
    assigned = describe_assigned_designs(
        {**base, "dc_plan": {"core_status": "none", "match_enabled": False}}
    )
    assert assigned is not None
    assert all(
        item.core == "No core contribution (off for everyone)." for item in assigned
    )
    assert all(item.match == "No match (off for everyone)." for item in assigned)


def _load_shared_description_cases() -> list[dict[str, Any]]:
    import json

    path = ROOT / "tests/fixtures/plan_design_descriptions/cases.json"
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    "case",
    _load_shared_description_cases(),
    ids=lambda item: item["name"],
)
def test_shared_plan_design_description_fixture(case: dict[str, Any]) -> None:
    assigned = describe_assigned_designs(case["config"])
    assert assigned is not None
    expected = []
    for item in case["expected"]:
        match = NOT_RECORDED if item["match"] == "Not recorded" else f"{item['match']}."
        if item["core"] == "Not recorded":
            core = NOT_RECORDED
        elif item["core_is_none"]:
            core = f"{item['core']}."
        else:
            core = f"{item['core']}, whether or not the employee defers."
        expected.append(
            {
                "plan_design_id": item["id"],
                "cohort": item["who"],
                "match": match,
                "core": core,
                "match_is_none": item["match_is_none"],
                "core_is_none": item["core_is_none"],
            }
        )
    assert [
        {
            "plan_design_id": d.plan_design_id,
            "cohort": d.cohort,
            "match": d.match,
            "core": d.core,
            "match_is_none": d.match_is_none,
            "core_is_none": d.core_is_none,
        }
        for d in assigned
    ] == expected


def test_single_assigned_design_with_parameters_describes_resolved_block() -> None:
    config = {
        "dc_plan": {
            "eligibility_months": 3,
            "auto_enroll": False,
            "auto_escalation": False,
            "match_enabled": True,
            "match_status": "deferral_based",
            "match_tiers": [
                {"employee_min": 0.0, "employee_max": 0.06, "match_rate": 0.5}
            ],
            "match_cap_percent": 0.03,
            "match_min_hours_annual": 1000,
            "core_enabled": True,
            "core_status": "flat",
            "core_contribution_rate_percent": 2.0,
            "core_integration_enabled": True,
            "core_integration_level_mode": "ss_wage_base",
            "core_integration_disparity_rate_percent": 3.0,
            "core_min_hours_annual": 1000,
        },
        "plan_design_assignment": {"default_plan_design_id": "only", "rules": []},
        "plan_design_parameters": {
            "only": {
                "match": {"family": "none"},
                "employer_core": {"family": "flat", "contribution_rate": 0.04},
            }
        },
    }
    design = describe_plan_design(config)
    assert design.match == "No match."
    assert design.core == (
        "4% of pay, plus 3% of pay above the Social Security wage base, "
        "whether or not the employee defers. Requires 1,000 hours in the year."
    )


def test_assigned_design_fallback_does_not_duplicate_hire_date_or_conditions() -> None:
    config = {
        "dc_plan": {
            "match_enabled": True,
            "match_status": "deferral_based",
            "match_tiers": [
                {"employee_min": 0.0, "employee_max": 0.04, "match_rate": 1.0}
            ],
            "match_cap_percent": 0.04,
            "match_hired_on_or_after": "2015-01-01",
            "match_min_hours_annual": 1000,
            "core_enabled": True,
            "core_status": "flat",
            "core_contribution_rate_percent": 2.0,
            "core_hired_on_or_after": "2014-01-01",
            "core_min_hours_annual": 1000,
        },
        "plan_design_assignment": {
            "default_plan_design_id": "existing",
            "rules": [{"cutoff": "2020-01-01", "plan_design_id": "new_hires"}],
        },
        "plan_design_parameters": {
            "existing": {},
            "new_hires": {
                "match": {"family": "none"},
                "employer_core": {"family": "none"},
            },
        },
    }
    design = describe_plan_design(config)
    assert design.match.count("Requires 1,000 hours in the year.") == 1
    assert (
        design.match.count("Applies only to employees hired on or after 2015-01-01.")
        == 1
    )
    assert design.core.count("Requires 1,000 hours in the year.") == 1
    assert (
        design.core.count("Applies only to employees hired on or after 2014-01-01.")
        == 1
    )


@pytest.mark.parametrize(
    "bad_config",
    [
        {
            "plan_design_assignment": {
                "default_plan_design_id": "a",
                "rules": [{"cutoff": "2020-01-01", "plan_design_id": "b"}],
            },
            "plan_design_parameters": {
                "a": {
                    "match": {"family": "deferral_based", "tiers": [None]},
                    "employer_core": {
                        "family": "points_based",
                        "points_schedule": [None],
                    },
                },
                "b": {
                    "match": {"family": "graded_by_service", "graded_schedule": 1},
                    "employer_core": {"family": "age_banded", "age_schedule": "bad"},
                },
            },
        },
        {
            "plan_design_assignment": {
                "default_plan_design_id": "a",
                "rules": [{"cutoff": "2020-01-01", "plan_design_id": "b"}],
            },
            "plan_design_parameters": {
                "a": {
                    "match": {
                        "family": "deferral_based",
                        "tiers": [
                            {
                                "employee_min": 0,
                                "employee_max": 0.05,
                                "match_rate": "5%",
                            }
                        ],
                    },
                    "employer_core": {"family": "flat", "contribution_rate": "5%"},
                },
                "b": {
                    "match": {"family": "tenure_graded", "tenure_graded_bands": [None]},
                    "employer_core": {
                        "family": "flat",
                        "contribution_rate": 0.03,
                        "integration_enabled": True,
                        "integration_disparity_rate": "2%",
                    },
                },
            },
        },
        {
            "plan_design_assignment": {
                "default_plan_design_id": "a",
                "rules": [
                    {"cutoff": None, "plan_design_id": "b"},
                    {"cutoff": "not-a-date", "plan_design_id": "c"},
                ],
            },
            "plan_design_parameters": ["not", "a", "mapping"],
        },
        {
            "plan_design_assignment": {
                "default_plan_design_id": "a",
                "rules": [{"cutoff": "2020-01-01", "plan_design_id": "missing"}],
            },
            "plan_design_parameters": {
                "a": {
                    "match": {"family": "none"},
                    "employer_core": {"family": "none"},
                }
            },
        },
    ],
)
def test_malformed_plan_design_configs_do_not_crash_and_report_not_recorded(
    bad_config: dict[str, Any],
) -> None:
    design = describe_plan_design(bad_config)
    assert "Not recorded" in design.match or "Not recorded" in design.core


# --- single-design wording must follow what the engine applies (#1430 review) ---


def test_non_whole_settings_are_truncated_like_the_engine_export():
    """The export applies `int()`, so 1.5 years is 1 year, not a dropped rule."""
    design = describe_plan_design(
        {
            "dc_plan": {
                "eligibility_months": 1.5,
                "auto_escalation": True,
                "escalation_delay_years": 1.5,
                "match_enabled": True,
                "match_tiers": [
                    {"employee_min": 0, "employee_max": 0.06, "match_rate": 0.5}
                ],
                "match_min_tenure_years": 1.5,
                "core_enabled": True,
                "core_contribution_rate_percent": 3,
                "core_min_hours_annual": 1000.5,
            }
        }
    )
    assert design.eligibility == "Eligible to defer after 1 month of service."
    assert "starting 1 year after enrollment" in design.escalation
    assert design.match.endswith("Requires 1 year of service.")
    assert design.core.endswith("Requires 1,000 hours in the year.")


@pytest.mark.parametrize(
    "fields",
    [
        {"core_integration_enabled": 1, "core_integration_disparity_rate": 0.03},
        {
            "core_integration_enabled": True,
            "core_integration_disparity_rate_percent": None,
        },
    ],
)
def test_integration_that_is_on_is_never_silently_dropped(fields: dict[str, Any]):
    design = describe_plan_design(
        {
            "dc_plan": {
                "core_enabled": True,
                "core_contribution_rate_percent": 3,
                **fields,
            }
        }
    )
    assert "pay above the Social Security wage base" in design.core


def test_a_tenure_band_with_no_tiers_reads_as_no_match():
    """The loader accepts an empty band; it must not read as unrecorded."""
    design = describe_plan_design(
        {
            "dc_plan": {
                "match_enabled": True,
                "match_status": "tenure_graded",
                "match_cap_percent": 0.04,
                "tenure_graded_bands": [
                    {"min_years": 0, "max_years": 2, "tiers": []},
                    {
                        "min_years": 2,
                        "tiers": [
                            {"employee_min": 0, "employee_max": 0.04, "match_rate": 1}
                        ],
                    },
                ],
            }
        }
    )
    assert design.match.startswith(
        "By years of service. 0–2 years: no match; 2+ years: 100% of the first 4%"
    )
