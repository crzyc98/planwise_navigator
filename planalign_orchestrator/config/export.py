"""dbt variable export functions.

E073: Config Module Refactoring - export module.
"""

from __future__ import annotations

import logging
import math
from pathlib import Path
from types import SimpleNamespace
import typing
from typing import TYPE_CHECKING, Any, Dict, List, Literal, Optional

from planalign_orchestrator.config.permitted_disparity import (
    normalize_dc_plan_integration,
)
from planalign_orchestrator.config.tenure_graded_match import (
    migrate_legacy_tenure_based_config,
)

from .participant_behavior import escalation_settings
from .workforce import (
    validate_core_hired_on_or_after,
    validate_match_hired_on_or_after,
)

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from .loader import SimulationConfig

# Sentinel value to indicate a key should be removed from dbt_vars
# Used when UI explicitly clears a value to override a legacy default
_REMOVE_KEY = object()

# Normative Tier 1 disposition for exported plan-related vars. Any exported var
# not listed here is a run-global simulation/workforce/orchestration control.
DBT_VAR_PER_DESIGN = frozenset(
    {
        "match_tiers",
        "employer_match_status",
        "match_template",
        "match_cap_percent",
        "employer_match_graded_schedule",
        "tenure_graded_bands",
        "points_match_tiers",
        "employer_match_max_deferral_rate",
        "employer_core_contribution_rate",
        "employer_core_graded_schedule",
        "employer_core_status",
        "employer_core_points_schedule",
        "employer_core_points_min_service_years",
        "employer_core_points_pre_service_rate",
        "employer_core_age_schedule",
        "employer_core_integration_enabled",
        "employer_core_integration_level_mode",
        "employer_core_integration_level_value",
        "employer_core_integration_disparity_rate",
        "auto_enrollment_default_deferral_rate",
        "auto_enrollment_window_days",
        "auto_enrollment_scope",
        "reenrollment_sweep_enabled",
        "reenrollment_sweep_interval_years",
        "reenrollment_sweep_first_year",
        "reenrollment_sweep_method",
        "reenrollment_sweep_include_non_contributors",
        "reenrollment_sweep_include_below_default",
        "reenrollment_sweep_include_below_aip_cap",
        "reenrollment_sweep_decline_probability",
        "deferral_escalation_increment",
        "deferral_escalation_cap",
        "eligibility_waiting_period_days",
        "plan_eligibility_waiting_period_days",
    }
)
DBT_VAR_DEFERRED: frozenset[str] = frozenset()


def dbt_var_disposition(
    name: str,
) -> Literal["per_design", "global", "deferred"]:
    """Return the documented Tier 1 ownership boundary for an exported var."""
    if name in DBT_VAR_PER_DESIGN:
        return "per_design"
    if name in DBT_VAR_DEFERRED:
        return "deferred"
    return "global"


# Epic #986 D5: these behavior controls are run-global, including AIP mode.
_PARTICIPANT_BEHAVIOR_FIELDS = {
    "escalation_mode": ("deferral_escalation_mode", "deferral_auto_escalation.mode"),
    "escalation_participant_elected_signup_probability": (
        "deferral_escalation_participant_elected_signup_probability",
        "deferral_auto_escalation.participant_elected_signup_probability",
    ),
    "match_magnet_downward_enabled": (
        "enrollment_match_magnet_downward_enabled",
        "enrollment.match_magnet.downward_enabled",
    ),
    "below_default_share_tiers": (
        "below_default_share_tiers",
        "enrollment.below_default.share_tiers",
    ),
    "below_default_steps": (
        "below_default_steps",
        "enrollment.below_default.steps",
    ),
}
for _dimension in ("age", "income"):
    _PARTICIPANT_BEHAVIOR_FIELDS[f"below_default_multipliers_{_dimension}"] = (
        f"below_default_multipliers_{_dimension}",
        f"enrollment.below_default.multipliers.{_dimension}",
    )
for _field in (
    "enabled",
    "channel_share_without_auto_enrollment",
    "channel_share_with_auto_enrollment",
    "packages",
    "escalation_cap",
):
    _PARTICIPANT_BEHAVIOR_FIELDS[f"easy_enroll_{_field}"] = (
        f"easy_enroll_{_field}",
        f"easy_enroll.{_field}",
    )
for _field in (
    "enabled",
    "with_escalation.increase_probability",
    "with_escalation.decrease_probability",
    "without_escalation.increase_probability",
    "without_escalation.decrease_probability",
    "increase_steps",
    "decrease_shares",
    "post_escalation_decrease_window_days",
    "post_escalation_decrease_leaves_escalation",
    "stop_probability",
    "restart_probability",
    "multipliers.increase.age",
    "multipliers.increase.income",
    "multipliers.increase.tenure",
    "multipliers.decrease.age",
    "multipliers.decrease.income",
    "multipliers.decrease.tenure",
    "multipliers.decrease.rate",
):
    _name = f"deferral_rate_changes_{_field.replace('.', '_')}"
    _PARTICIPANT_BEHAVIOR_FIELDS[_name] = (_name, f"deferral_rate_changes.{_field}")

PARTICIPANT_BEHAVIOR_VARS = frozenset(
    target for target, _path in _PARTICIPANT_BEHAVIOR_FIELDS.values()
)


def _export_participant_behavior_vars(cfg: "SimulationConfig") -> Dict[str, Any]:
    """Export ordered JSON lists and decimal rates, with Studio taking precedence."""
    data = {
        "deferral_auto_escalation": escalation_settings(
            cfg.deferral_auto_escalation
        ).model_dump(mode="json"),
        "easy_enroll": cfg.easy_enroll.model_dump(mode="json"),
        "deferral_rate_changes": cfg.deferral_rate_changes.model_dump(mode="json"),
        "enrollment": {
            "match_magnet": cfg.enrollment.match_magnet.model_dump(mode="json"),
            "below_default": cfg.enrollment.below_default.model_dump(mode="json"),
        },
    }
    result: Dict[str, Any] = {}
    for target, path in _PARTICIPANT_BEHAVIOR_FIELDS.values():
        value: Any = data
        for part in path.split("."):
            value = value[part]
        result[target] = value
    _apply_dc_plan_participant_behavior_overrides(_resolve_dc_plan_dict(cfg), result)
    return result


def _apply_dc_plan_participant_behavior_overrides(
    overrides: Dict[str, Any], dbt_vars: Dict[str, Any]
) -> None:
    """Map new Studio keys without percent conversion."""
    for source, (target, _path) in _PARTICIPANT_BEHAVIOR_FIELDS.items():
        if overrides.get(source) is not None:
            dbt_vars[target] = overrides[source]


def _export_minimum_wage(cfg: "SimulationConfig", dbt_vars: Dict[str, Any]) -> None:
    """Export minimum wage steps (#1229).

    Omitted when empty so configs without a minimum wage keep their fingerprint.
    """
    if cfg.compensation.minimum_wage:
        dbt_vars["minimum_wage_steps"] = [
            step.model_dump(mode="json") for step in cfg.compensation.minimum_wage
        ]


def _export_simulation_vars(cfg: "SimulationConfig") -> Dict[str, Any]:
    """Export simulation, compensation, and eligibility settings to dbt vars.

    Handles: enterprise identifiers, simulation bounds, compensation rates,
    and eligibility settings.
    """
    dbt_vars: Dict[str, Any] = {}

    # Enterprise identifiers (CRITICAL: Must match Python event factory queries)
    dbt_vars["scenario_id"] = cfg.scenario_id if cfg.scenario_id else "default"
    dbt_vars["plan_design_id"] = cfg.plan_design_id if cfg.plan_design_id else "default"
    assignment = cfg.plan_design_assignment
    if assignment is not None:
        dbt_vars["plan_design_assignment"] = assignment.model_dump(mode="json")
    parameters = cfg.plan_design_parameters
    if parameters is not None:
        dbt_vars["plan_design_parameters"] = (
            cfg.validated_plan_design_parameters().to_dbt_payload()
        )
    # Audit-trail scenario tag (#510): several data-quality/contribution models tag
    # rows with both scenario_id and parameter_scenario_id; the latter had no
    # exporter and always fell back to its SQL literal "default".
    dbt_vars["parameter_scenario_id"] = dbt_vars["scenario_id"]

    # Simulation bounds
    if cfg.simulation.start_year is not None:
        dbt_vars["start_year"] = int(cfg.simulation.start_year)
        dbt_vars["simulation_start_year"] = int(cfg.simulation.start_year)
    if cfg.simulation.end_year is not None:
        dbt_vars["end_year"] = int(cfg.simulation.end_year)

    # Compensation
    if cfg.compensation.cola_rate is not None:
        dbt_vars["cola_rate"] = cfg.compensation.cola_rate
    if cfg.compensation.merit_budget is not None:
        dbt_vars["merit_budget"] = cfg.compensation.merit_budget
    if cfg.compensation.raise_budget is not None:
        dbt_vars["raise_budget"] = cfg.compensation.raise_budget
        dbt_vars["raise_flat_share"] = cfg.compensation.raise_flat_share
        if cfg.compensation.raise_coverage < 1:
            dbt_vars["raise_coverage"] = cfg.compensation.raise_coverage
    _export_minimum_wage(cfg, dbt_vars)

    logger.info(
        "Compensation dbt vars: cola_rate=%s, merit_budget=%s",
        dbt_vars.get("cola_rate"),
        dbt_vars.get("merit_budget"),
    )

    # Eligibility and plan eligibility
    if cfg.eligibility.waiting_period_days is not None:
        # Ongoing plan eligibility; setup.eligibility_waiting_period_days stages census.
        dbt_vars["plan_eligibility_waiting_period_days"] = (
            cfg.eligibility.waiting_period_days
        )
    if (
        getattr(cfg.eligibility, "entry_date_frequency", "immediate")
        and cfg.eligibility.entry_date_frequency != "immediate"
    ):
        dbt_vars["plan_eligibility_entry_date_frequency"] = (
            cfg.eligibility.entry_date_frequency
        )
    if cfg.plan_eligibility.minimum_age is not None:
        dbt_vars["minimum_age"] = cfg.plan_eligibility.minimum_age
        dbt_vars["plan_eligibility_minimum_age"] = cfg.plan_eligibility.minimum_age
    # Feature 103: configurable new-hire plan ineligibility (no-op defaults).
    dbt_vars["new_hire_ineligible_pct"] = cfg.eligibility.new_hire_ineligible_pct
    dbt_vars["new_hire_eligibility_match_census"] = (
        cfg.eligibility.new_hire_eligibility_match_census
    )

    # Random seed
    if cfg.simulation.random_seed is not None:
        dbt_vars["random_seed"] = cfg.simulation.random_seed

    # Growth and workforce parameters
    if cfg.simulation.target_growth_rate is not None:
        dbt_vars["target_growth_rate"] = cfg.simulation.target_growth_rate

    # Termination rates
    if hasattr(cfg, "workforce") and cfg.workforce:
        if cfg.workforce.total_termination_rate is not None:
            dbt_vars["total_termination_rate"] = cfg.workforce.total_termination_rate
        if cfg.workforce.new_hire_termination_rate is not None:
            dbt_vars["new_hire_termination_rate"] = (
                cfg.workforce.new_hire_termination_rate
            )
        if getattr(cfg.workforce, "part_time_new_hire_pct", None):
            dbt_vars["part_time_new_hire_pct"] = cfg.workforce.part_time_new_hire_pct
        hours_dist = getattr(cfg.workforce, "new_hire_hours_distribution", None)
        if hours_dist:
            # Preserve zero-weight rows and labels so Studio editor row indexes stay
            # aligned with saved config; int_hiring_events filters weight > 0 on draw.
            dbt_vars["new_hire_hours_distribution"] = [
                {
                    "annual_hours": float(band.annual_hours),
                    "weight": float(band.weight),
                    **(
                        {"pay_factor": float(band.pay_factor)}
                        if band.pay_factor is not None
                        else {}
                    ),
                    **({"label": str(band.label)} if band.label is not None else {}),
                }
                for band in hours_dist
            ]
        if getattr(cfg.workforce, "match_replacement_hours", False):
            dbt_vars["match_replacement_hours"] = True
        if getattr(cfg.workforce, "scale_new_hire_pay_by_hours", False):
            dbt_vars["scale_new_hire_pay_by_hours"] = True
        # Omitted when empty so configs without acquisitions keep their fingerprint.
        if cfg.workforce.acquisitions:
            dbt_vars["acquisitions"] = [
                # Plan settings go out resolved (#1227), so dbt never restates
                # their defaults; unset starting rates are left out. The hours
                # credit (#1329) goes out only when set, so configs written
                # before it keep their fingerprint.
                item.model_dump(
                    mode="json",
                    exclude=(
                        {"name", "join_year_hours_credit"}
                        if item.join_year_hours_credit == "none"
                        else {"name"}
                    ),
                    exclude_none=True,
                )
                for item in cfg.workforce.acquisitions
            ]

    return dbt_vars


def _resolve_dc_plan_dict(cfg: "SimulationConfig") -> Dict[str, Any]:
    """Resolve dc_plan config to a plain dict, regardless of source format."""
    dc_plan = getattr(cfg, "dc_plan", None)
    if dc_plan is None and hasattr(cfg, "__dict__"):
        raw_config = cfg.__dict__.get("_raw_config", {})
        dc_plan = raw_config.get("dc_plan", {})

    if not dc_plan:
        return {}
    if isinstance(dc_plan, dict):
        return dc_plan
    if hasattr(dc_plan, "model_dump"):
        return dc_plan.model_dump()
    return {}


def _set_if_not_none(
    dbt_vars: Dict[str, Any], key: str, value: Any, cast: type
) -> None:
    """Set a dbt var if the value is not None, applying the given cast."""
    if value is not None:
        dbt_vars[key] = cast(value)


def _export_auto_enrollment_fields(auto: Any, dbt_vars: Dict[str, Any]) -> None:
    """Export typed auto-enrollment config fields to dbt vars."""
    for field, value in auto.reenrollment_sweep.model_dump().items():
        dbt_vars[f"reenrollment_sweep_{field}"] = value
    _set_if_not_none(dbt_vars, "auto_enrollment_enabled", auto.enabled, bool)
    _set_if_not_none(dbt_vars, "auto_enrollment_scope", auto.scope, str)
    cutoff = str(auto.hire_date_cutoff or "").strip()
    if cutoff:
        dbt_vars["auto_enrollment_hire_date_cutoff"] = cutoff
    _set_if_not_none(dbt_vars, "auto_enrollment_window_days", auto.window_days, int)
    _set_if_not_none(
        dbt_vars,
        "auto_enrollment_default_deferral_rate",
        auto.default_deferral_rate,
        float,
    )
    _set_if_not_none(
        dbt_vars, "auto_enrollment_opt_out_grace_period", auto.opt_out_grace_period, int
    )
    _set_if_not_none(
        dbt_vars, "voluntary_enrollment_rate", auto.voluntary_enrollment_rate, float
    )
    _set_if_not_none(
        dbt_vars, "new_hire_opt_out_rate", auto.new_hire_opt_out_rate, float
    )
    _set_if_not_none(
        dbt_vars, "deferral_spread_max_lift", auto.deferral_spread_max_lift, int
    )


def _export_opt_out_rates(auto: Any, dbt_vars: Dict[str, Any]) -> None:
    """Export the target and normalized demographic propensity bands."""
    dbt_vars["opt_out_rate_target"] = float(auto.opt_out_rates.target)
    for dimension in ("age", "income"):
        dbt_vars[f"opt_out_multipliers_{dimension}"] = [
            band.model_dump()
            for band in getattr(auto.opt_out_rates.multipliers, dimension)
        ]


_AGE_SEGMENTS = ("young", "mid_career", "mature", "senior")
_DEFERRAL_INCOME_SEGMENTS = ("low", "moderate", "high", "executive")

# Segment-keyed config mappings and the segments dbt reads for each. The config
# accepts any key; only these become vars (see _export_segments).
_SEGMENT_RATE_FIELDS: Dict[str, tuple[str, frozenset[str]]] = {
    "voluntary_enrollment_base_rates_by_age": (
        "enrollment.voluntary_enrollment.base_rates_by_age",
        frozenset(_AGE_SEGMENTS),
    ),
    "voluntary_enrollment_deferral_rates_demographic_base_rates": (
        "enrollment.voluntary_enrollment.deferral_rates.demographic_base_rates",
        frozenset(
            f"{age}_{income}"
            for age in _AGE_SEGMENTS
            for income in _DEFERRAL_INCOME_SEGMENTS
        ),
    ),
    "year_over_year_conversion_base_rates_by_age": (
        "enrollment.year_over_year_conversion.base_rates_by_age",
        frozenset(_AGE_SEGMENTS),
    ),
}
_SEGMENT_MULTIPLIER_FIELDS: Dict[str, tuple[str, frozenset[str]]] = {
    "voluntary_enrollment_income_multipliers": (
        "enrollment.voluntary_enrollment.income_multipliers",
        frozenset(_DEFERRAL_INCOME_SEGMENTS),
    ),
    "voluntary_enrollment_job_level_multipliers": (
        "enrollment.voluntary_enrollment.job_level_multipliers",
        frozenset({"individual", "manager", "senior", "executive"}),
    ),
    "year_over_year_conversion_income_multipliers": (
        "enrollment.year_over_year_conversion.income_multipliers",
        frozenset({"low_income", "moderate", "high", "executive"}),
    ),
    "year_over_year_conversion_tenure_multipliers": (
        "enrollment.year_over_year_conversion.tenure_multipliers",
        frozenset({"new_employee", "established", "veteran"}),
    ),
}


def _segment_var_names(fields: Dict[str, tuple[str, frozenset[str]]]) -> frozenset[str]:
    return frozenset(
        f"{prefix}_{segment}"
        for prefix, (_path, segments) in fields.items()
        for segment in segments
    )


# Every segment-keyed var to_dbt_vars can export, by the check its value needs.
SEGMENT_RATE_VARS = _segment_var_names(_SEGMENT_RATE_FIELDS) | frozenset(
    f"year_over_year_conversion_deferral_rates_{age}" for age in _AGE_SEGMENTS
)
SEGMENT_MULTIPLIER_VARS = _segment_var_names(_SEGMENT_MULTIPLIER_FIELDS)


def _export_segments(
    prefix: str,
    mapping: Optional[Dict[str, Any]],
    dbt_vars: Dict[str, Any],
) -> None:
    """Export the segments dbt reads; warn about and skip any other key.

    Only segments the config actually names are exported; the SQL keeps its own
    default for anything omitted, so configs that predate these keys are
    unaffected.
    """
    path, segments = {**_SEGMENT_RATE_FIELDS, **_SEGMENT_MULTIPLIER_FIELDS}[prefix]
    for segment, value in (mapping or {}).items():
        if segment not in segments:
            logger.warning(
                "Ignoring %s.%s: the engine only reads %s",
                path,
                segment,
                ", ".join(sorted(segments)),
            )
            continue
        dbt_vars[f"{prefix}_{segment}"] = float(value)


def _export_voluntary_enrollment(
    cfg: "SimulationConfig", dbt_vars: Dict[str, Any]
) -> None:
    """Export the voluntary enrollment decision's demographic drivers.

    A fitted parameter pack (issue #458) writes them.
    """
    voluntary = cfg.enrollment.voluntary_enrollment
    for prefix, mapping in (
        ("voluntary_enrollment_base_rates_by_age", voluntary.base_rates_by_age),
        ("voluntary_enrollment_income_multipliers", voluntary.income_multipliers),
        ("voluntary_enrollment_job_level_multipliers", voluntary.job_level_multipliers),
        (
            "voluntary_enrollment_deferral_rates_demographic_base_rates",
            voluntary.deferral_rates.demographic_base_rates,
        ),
    ):
        _export_segments(prefix, mapping, dbt_vars)


def _export_year_over_year_conversion(
    cfg: "SimulationConfig", dbt_vars: Dict[str, Any]
) -> None:
    """Export year-over-year voluntary conversion settings (Epic E053)."""
    yoy = cfg.enrollment.year_over_year_conversion
    _set_if_not_none(dbt_vars, "year_over_year_conversion_enabled", yoy.enabled, bool)
    for prefix, mapping in (
        ("year_over_year_conversion_base_rates_by_age", yoy.base_rates_by_age),
        ("year_over_year_conversion_income_multipliers", yoy.income_multipliers),
        ("year_over_year_conversion_tenure_multipliers", yoy.tenure_multipliers),
    ):
        _export_segments(prefix, mapping, dbt_vars)

    deferral_rates = yoy.deferral_rates
    for segment in _AGE_SEGMENTS:
        value = getattr(deferral_rates, segment)
        if value is not None:
            dbt_vars[f"year_over_year_conversion_deferral_rates_{segment}"] = float(
                value
            )


def _export_proactive_enrollment(
    cfg: "SimulationConfig", dbt_vars: Dict[str, Any]
) -> None:
    """Export proactive enrollment and timing settings to dbt vars."""
    pro = cfg.enrollment.proactive_enrollment
    _set_if_not_none(
        dbt_vars, "proactive_enrollment_min_days", pro.timing_window.min_days, int
    )
    _set_if_not_none(
        dbt_vars, "proactive_enrollment_max_days", pro.timing_window.max_days, int
    )


# Mapping: dc_plan source key -> (dbt_vars target key, cast function)
_DC_PLAN_AUTO_ENROLL_FIELDS: Dict[str, tuple] = {
    "auto_enroll": ("auto_enrollment_enabled", bool),
    "auto_enroll_window_days": ("auto_enrollment_window_days", int),
    "auto_enroll_opt_out_grace_period": ("auto_enrollment_opt_out_grace_period", int),
}

# Escalation fields: dc_plan source key -> (dbt_vars target key, cast, percent_divide)
_DC_PLAN_ESCALATION_FIELDS: Dict[str, tuple] = {
    "auto_escalation": ("deferral_escalation_enabled", bool, False),
    "escalation_rate_percent": ("deferral_escalation_increment", float, True),
    "escalation_cap_percent": ("deferral_escalation_cap", float, True),
    "escalation_effective_day": ("deferral_escalation_effective_mmdd", str, False),
    "escalation_delay_years": ("deferral_escalation_first_delay_years", int, False),
}

_SCOPE_MAP = {
    "new_hires_only": "new_hires_only",
    "all_eligible": "all_eligible_employees",
}


def _export_dc_plan_scope(
    dc_plan_dict: Optional[Dict[str, Any]], dbt_vars: Dict[str, Any]
) -> None:
    """Map the Studio auto-enrollment scope to its dbt value.

    dbt reads the scope through a quoted SQL string literal and only branches
    on the two known values, so anything else is rejected.
    """
    scope = (dc_plan_dict or {}).get("auto_enroll_scope")
    if scope is None:
        return
    dbt_scope = _SCOPE_MAP.get(scope) or (
        scope if scope in _SCOPE_MAP.values() else None
    )
    if dbt_scope is None:
        raise ValueError(
            f"dc_plan.auto_enroll_scope must be one of {sorted(_SCOPE_MAP)}"
        )
    dbt_vars["auto_enrollment_scope"] = dbt_scope


def _apply_hire_date_cutoff(
    dc_plan_dict: Dict[str, Any],
    dbt_vars: Dict[str, Any],
    src_key: str,
    tgt_key: str,
) -> None:
    """Apply a hire date cutoff; empty/None means "remove legacy value".

    Removing the var lets dbt fall back to its default instead of rendering
    an invalid ``''::DATE``.
    """
    if src_key not in dc_plan_dict:
        return
    cutoff_value = dc_plan_dict[src_key]
    if cutoff_value and str(cutoff_value).strip():
        dbt_vars[tgt_key] = str(cutoff_value).strip()
    else:
        dbt_vars[tgt_key] = _REMOVE_KEY


def _apply_escalation_overrides(
    dc_plan_dict: Dict[str, Any],
    dbt_vars: Dict[str, Any],
) -> None:
    """Apply escalation settings and hire date cutoff from dc_plan to dbt vars."""
    for src_key, (tgt_key, cast, pct_divide) in _DC_PLAN_ESCALATION_FIELDS.items():
        val = dc_plan_dict.get(src_key)
        if val is not None:
            converted = cast(val)
            dbt_vars[tgt_key] = converted / 100.0 if pct_divide else converted

    _apply_hire_date_cutoff(
        dc_plan_dict,
        dbt_vars,
        "escalation_hire_date_cutoff",
        "deferral_escalation_hire_date_cutoff",
    )


_VOLUNTARY_DEFERRAL_VAR_PREFIX = (
    "voluntary_enrollment_deferral_rates_demographic_base_rates"
)
# The 16 age x income segments `int_voluntary_enrollment_decision.sql` reads.
_VOLUNTARY_DEFERRAL_SEGMENTS = _SEGMENT_RATE_FIELDS[_VOLUNTARY_DEFERRAL_VAR_PREFIX][1]


def _apply_voluntary_deferral_base_rate_overrides(
    dc_plan_dict: Dict[str, Any],
    dbt_vars: Dict[str, Any],
) -> None:
    """Apply per-segment voluntary deferral base rates from dc_plan (UI) to dbt vars.

    The UI sends decimals keyed by segment. Segments the payload omits keep whatever
    `_export_voluntary_enrollment` already resolved from the base config, so a partial
    payload never blanks a segment.
    """
    rates = dc_plan_dict.get("voluntary_deferral_base_rates")
    if not isinstance(rates, dict):
        return

    # A bad entry is skipped rather than raised: the caller logs and continues on any
    # exception here, so raising would drop every other enrollment override (scope,
    # escalation, opt-out rates) along with it. Skipping leaves the segment on its
    # base-config value and keeps the rest of the payload intact.
    for segment, value in rates.items():
        if value is None:
            continue
        if segment not in _VOLUNTARY_DEFERRAL_SEGMENTS:
            logger.warning(
                "Ignoring unknown voluntary deferral segment '%s'; expected one of: %s",
                segment,
                ", ".join(sorted(_VOLUNTARY_DEFERRAL_SEGMENTS)),
            )
            continue
        try:
            rate = float(value)
        except (TypeError, ValueError):
            logger.warning(
                "Ignoring non-numeric voluntary deferral base rate for '%s': %r",
                segment,
                value,
            )
            continue
        if not 0.0 <= rate <= 1.0:
            logger.warning(
                "Ignoring voluntary deferral base rate for '%s': %s is outside the "
                "0-1 decimal range",
                segment,
                rate,
            )
            continue
        dbt_vars[f"{_VOLUNTARY_DEFERRAL_VAR_PREFIX}_{segment}"] = rate


def _apply_dc_plan_enrollment_overrides(
    dc_plan_dict: Dict[str, Any],
    dbt_vars: Dict[str, Any],
) -> None:
    """Apply dc_plan (UI) enrollment overrides to dbt vars."""
    # Simple field mappings
    for src_key, (tgt_key, cast) in _DC_PLAN_AUTO_ENROLL_FIELDS.items():
        _set_if_not_none(dbt_vars, tgt_key, dc_plan_dict.get(src_key), cast)
    _apply_hire_date_cutoff(
        dc_plan_dict,
        dbt_vars,
        "auto_enroll_hire_date_cutoff",
        "auto_enrollment_hire_date_cutoff",
    )

    # Deferral percent: UI sends percentage, convert to decimal
    if dc_plan_dict.get("default_deferral_percent") is not None:
        dbt_vars["auto_enrollment_default_deferral_rate"] = (
            float(dc_plan_dict["default_deferral_percent"]) / 100.0
        )

    # Legacy segment rates are ignored; the target and bands are authoritative.
    _set_if_not_none(
        dbt_vars, "opt_out_rate_target", dc_plan_dict.get("opt_out_rate_target"), float
    )
    for dimension in ("age", "income"):
        key = f"opt_out_multipliers_{dimension}"
        if dc_plan_dict.get(key) is not None:
            dbt_vars[key] = dc_plan_dict[key]

    for field in (
        "enabled",
        "interval_years",
        "first_year",
        "method",
        "include_non_contributors",
        "include_below_default",
        "include_below_aip_cap",
        "decline_probability",
    ):
        key = f"reenrollment_sweep_{field}"
        if key in dc_plan_dict and (
            field == "first_year" or dc_plan_dict[key] is not None
        ):
            dbt_vars[key] = dc_plan_dict[key]

    _apply_escalation_overrides(dc_plan_dict, dbt_vars)

    # Missing inherits; explicit null selects demographic behavior, including
    # when the legacy enrollment block supplies a flat rate. Zero stays zero.
    for key in ("voluntary_enrollment_rate", "new_hire_opt_out_rate"):
        if key in dc_plan_dict:
            value = dc_plan_dict[key]
            dbt_vars[key] = _REMOVE_KEY if value is None else float(value)
    _set_if_not_none(
        dbt_vars,
        "deferral_spread_max_lift",
        dc_plan_dict.get("deferral_spread_max_lift"),
        int,
    )

    _apply_voluntary_deferral_base_rate_overrides(dc_plan_dict, dbt_vars)

    # Feature 102: match-magnet dial overrides (UI sends decimals for the rate fields)
    _set_if_not_none(
        dbt_vars,
        "enrollment_match_magnet_enabled",
        dc_plan_dict.get("match_magnet_enabled"),
        bool,
    )
    _set_if_not_none(
        dbt_vars,
        "enrollment_match_magnet_probability",
        dc_plan_dict.get("match_magnet_probability"),
        float,
    )
    _set_if_not_none(
        dbt_vars,
        "voluntary_max_deferral_rate",
        dc_plan_dict.get("max_voluntary_deferral_percent"),
        float,
    )

    # Plan eligibility waiting period (UI sends months, dbt expects days)
    if dc_plan_dict.get("eligibility_months") is not None:
        days = int(dc_plan_dict["eligibility_months"]) * 30
        dbt_vars["eligibility_waiting_period_days"] = days
        dbt_vars["plan_eligibility_waiting_period_days"] = days
    if "eligibility_entry_date_frequency" in dc_plan_dict:
        freq = dc_plan_dict.get("eligibility_entry_date_frequency")
        if freq and str(freq) != "immediate":
            dbt_vars["plan_eligibility_entry_date_frequency"] = str(freq)
        else:
            dbt_vars["plan_eligibility_entry_date_frequency"] = _REMOVE_KEY


def _export_match_magnet(cfg: "SimulationConfig", dbt_vars: Dict[str, Any]) -> None:
    """Export match-magnet dial settings to dbt vars (Feature 102).

    Defaults reproduce prior behavior; dc_plan (UI) overrides applied later.
    """
    mm = cfg.enrollment.match_magnet
    dbt_vars["enrollment_match_magnet_enabled"] = bool(mm.enabled)
    dbt_vars["enrollment_match_magnet_probability"] = float(mm.snap_probability)
    dbt_vars["voluntary_max_deferral_rate"] = float(mm.max_deferral_rate)


def _export_enrollment_vars(cfg: "SimulationConfig") -> Dict[str, Any]:
    """Export enrollment settings to dbt vars.

    Handles: auto-enrollment, opt-out rates, proactive enrollment, timing, match magnet.
    """
    dbt_vars: Dict[str, Any] = {}

    auto = cfg.enrollment.auto_enrollment
    _export_auto_enrollment_fields(auto, dbt_vars)
    _export_opt_out_rates(auto, dbt_vars)
    _export_voluntary_enrollment(cfg, dbt_vars)
    _export_year_over_year_conversion(cfg, dbt_vars)
    _export_proactive_enrollment(cfg, dbt_vars)
    _export_match_magnet(cfg, dbt_vars)

    try:
        dc_plan_dict = _resolve_dc_plan_dict(cfg)
        if dc_plan_dict:
            _apply_dc_plan_enrollment_overrides(dc_plan_dict, dbt_vars)
    except Exception as e:
        logger.warning(
            "Error processing dc_plan enrollment/escalation configuration: %s",
            e,
            exc_info=True,
        )
    # Outside the try above: an invalid scope must fail the export, not warn.
    _export_dc_plan_scope(_resolve_dc_plan_dict(cfg), dbt_vars)

    return dbt_vars


def _census_parquet_path(configured: Any) -> str:
    """Return the census path made absolute against the repo root."""
    path = Path(configured)
    if not path.is_absolute():
        path = (Path(__file__).resolve().parent.parent.parent / path).resolve()
    # dbt reads the census through a quoted SQL string literal.
    if "'" in str(path):
        raise ValueError("setup.census_parquet_path must not contain a single quote")
    return str(path)


def _export_legacy_vars(cfg: "SimulationConfig") -> Dict[str, Any]:
    """Export legacy extra-field configuration to dbt vars.

    Handles typed deferral_auto_escalation plus legacy deferral_baseline/setup extras.
    """
    dbt_vars: Dict[str, Any] = {}

    dae = escalation_settings(cfg.deferral_auto_escalation)
    legacy = dae.model_dump(exclude_unset=True)
    for source, target, cast in (
        ("enabled", "deferral_escalation_enabled", bool),
        ("increment_amount", "deferral_escalation_increment", float),
        ("maximum_rate", "deferral_escalation_cap", float),
        ("require_active_enrollment", "deferral_escalation_require_enrollment", bool),
        ("first_escalation_delay_years", "deferral_escalation_first_delay_years", int),
    ):
        _set_if_not_none(dbt_vars, target, legacy.get(source), cast)
    for source, target in (
        ("effective_day", "deferral_escalation_effective_mmdd"),
        ("hire_date_cutoff", "deferral_escalation_hire_date_cutoff"),
    ):
        text = str(legacy.get(source) or "").strip()
        if text:
            dbt_vars[target] = text

    # Staging/setup parameters
    setup = getattr(cfg, "setup", None)
    if isinstance(setup, dict) and setup.get("census_parquet_path"):
        dbt_vars["census_parquet_path"] = _census_parquet_path(
            setup["census_parquet_path"]
        )
    try:
        if isinstance(setup, dict):
            census_pay_basis = setup.get("census_pay_basis", "earnings")
            if census_pay_basis != "earnings":
                dbt_vars["census_pay_basis"] = census_pay_basis

            # Optional plan-year & eligibility vars
            pysd = setup.get("plan_year_start_date")
            pyed = setup.get("plan_year_end_date")
            ew = setup.get("eligibility_waiting_period_days")
            if pysd:
                dbt_vars["plan_year_start_date"] = str(pysd)
            if pyed:
                dbt_vars["plan_year_end_date"] = str(pyed)
            # Confirmed at census import; unset means the engine infers it.
            as_of = setup.get("census_as_of_date")
            if as_of:
                dbt_vars["census_as_of_date"] = str(as_of)
            if ew is not None:
                dbt_vars["eligibility_waiting_period_days"] = int(ew)

            # Optional contract enforcement toggle
            enf = setup.get("enforce_contracts")
            if enf is not None:
                dbt_vars["enforce_contracts"] = bool(enf)
    except Exception:
        pass

    return dbt_vars


def _compute_match_max_deferral_rate(emv: Dict[str, Any]) -> Optional[float]:
    """Return the highest configured dc_plan match tier boundary."""
    try:
        # UI-driven tiers (dc_plan.match_tiers) take precedence when present.
        tiers = emv.get("match_tiers")
        if tiers:
            maxes = [
                float(t["employee_max"])
                for t in tiers
                if t.get("employee_max") is not None
            ]
            if maxes:
                return max(maxes)

    except (KeyError, TypeError, ValueError) as e:
        logger.warning("Could not compute match-max deferral rate: %s", e)
    return None


_ENTRY_GATE_SUFFIXES: tuple[str, ...] = (
    "waiting_period_months",
    "minimum_age",
    "entry_hours_threshold",
    "entry_hours_period",
    "entry_date_frequency",
    "prorate_comp_from_entry_date",
)
_VALID_ENTRY_DATE_FREQUENCIES = frozenset(
    {"immediate", "monthly", "quarterly", "semi_annual", "annual"}
)
_VALID_ENTRY_HOURS_PERIODS = frozenset({"annual", "cumulative"})


def _has_entry_gate_keys(source: Dict[str, Any], *, prefix: str = "") -> bool:
    return any(f"{prefix}{suffix}" in source for suffix in _ENTRY_GATE_SUFFIXES)


def _export_entry_gate_fields(
    source: Dict[str, Any], target: Dict[str, Any], *, prefix: str = ""
) -> None:
    """Validate and copy non-default entry-gate eligibility fields into a dbt dict."""
    int_bounds = (
        (f"{prefix}waiting_period_months", "waiting_period_months", 120),
        (f"{prefix}entry_hours_threshold", "entry_hours_threshold", 3120),
    )
    for src_key, dst_key, max_val in int_bounds:
        if src_key not in source or source[src_key] is None:
            continue
        raw = source[src_key]
        if (
            isinstance(raw, bool)
            or not isinstance(raw, (int, float))
            or int(raw) != raw
        ):
            raise ValueError(f"{src_key} must be an integer between 0 and {max_val}")
        val = int(raw)
        if not 0 <= val <= max_val:
            raise ValueError(f"{src_key} must be between 0 and {max_val}")
        if val > 0:
            target[dst_key] = val

    age_key = f"{prefix}minimum_age"
    if (
        age_key in source
        and source[age_key] is not None
        and (not isinstance(source[age_key], str) or source[age_key].strip() != "")
    ):
        raw_age = source[age_key]
        if isinstance(raw_age, bool) or not isinstance(raw_age, (int, float, str)):
            raise ValueError(f"{age_key} must be a number between 0 and 65")
        try:
            age = float(raw_age)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{age_key} must be a number between 0 and 65") from exc
        if not math.isfinite(age) or not 0.0 <= age <= 65.0:
            raise ValueError(f"{age_key} must be between 0 and 65")
        target["minimum_age"] = age

    period_key = f"{prefix}entry_hours_period"
    if period_key in source and source[period_key] is not None:
        period = str(source[period_key])
        if period not in _VALID_ENTRY_HOURS_PERIODS:
            raise ValueError(f"{period_key} must be 'annual' or 'cumulative'")
        if period != "annual":
            target["entry_hours_period"] = period

    freq_key = f"{prefix}entry_date_frequency"
    if freq_key in source and source[freq_key] is not None:
        freq = str(source[freq_key])
        if freq not in _VALID_ENTRY_DATE_FREQUENCIES:
            raise ValueError(
                f"{freq_key} must be immediate, monthly, quarterly, semi_annual, or annual"
            )
        if freq != "immediate":
            target["entry_date_frequency"] = freq

    prorate_key = f"{prefix}prorate_comp_from_entry_date"
    if prorate_key in source and source[prorate_key] is not None:
        if not isinstance(source[prorate_key], bool):
            raise ValueError(f"{prorate_key} must be a boolean")
        if source[prorate_key] is False:
            target["prorate_comp_from_entry_date"] = False


def _clear_reset_entry_gate_fields(
    source: Dict[str, Any], target: Dict[str, Any], *, prefix: str
) -> None:
    """Remove inherited entry-gate keys when Studio explicitly resets them to default."""
    if source.get(f"{prefix}waiting_period_months") == 0:
        target.pop("waiting_period_months", None)
    if source.get(f"{prefix}entry_hours_threshold") == 0:
        target.pop("entry_hours_threshold", None)
    if f"{prefix}minimum_age" in source and (
        source.get(f"{prefix}minimum_age") is None
        or str(source.get(f"{prefix}minimum_age")).strip() == ""
    ):
        target.pop("minimum_age", None)
    if source.get(f"{prefix}entry_hours_period") == "annual":
        target.pop("entry_hours_period", None)
    if source.get(f"{prefix}entry_date_frequency") == "immediate":
        target.pop("entry_date_frequency", None)
    if source.get(f"{prefix}prorate_comp_from_entry_date") is True:
        target.pop("prorate_comp_from_entry_date", None)


def _export_employer_match_vars(cfg: "SimulationConfig") -> Dict[str, Any]:
    """Export employer match configuration to dbt vars.

    Epic E058: Enhanced employer match configuration with eligibility.
    Epic E084 Phase B: Custom match tiers configuration.
    """
    dbt_vars: Dict[str, Any] = {}

    employer_match_defaults = {
        "apply_eligibility": False,
        "eligibility": {
            "minimum_tenure_years": 0,
            "require_active_at_year_end": True,
            "minimum_hours_annual": 1000,
            "allow_new_hires": True,  # Safe: minimum_tenure_years is 0
            "allow_terminated_new_hires": False,
            "allow_experienced_terminations": False,
        },
    }

    try:
        employer_match = cfg.employer_match
        if employer_match is not None:
            # Convert Pydantic model to dict if needed
            if hasattr(employer_match, "model_dump"):
                employer_data = employer_match.model_dump()
            else:
                employer_data = (
                    employer_match if isinstance(employer_match, dict) else {}
                )

            # Generate nested employer_match variable structure
            elig = employer_data.get("eligibility", {})
            min_tenure = elig.get("minimum_tenure_years", 0)
            dbt_employer_match = {
                "apply_eligibility": employer_data.get("apply_eligibility", False),
                "eligibility": {
                    "minimum_tenure_years": min_tenure,
                    "require_active_at_year_end": elig.get(
                        "require_active_at_year_end", True
                    ),
                    "minimum_hours_annual": elig.get("minimum_hours_annual", 1000),
                    "allow_new_hires": elig.get("allow_new_hires", min_tenure == 0),
                    "allow_terminated_new_hires": elig.get(
                        "allow_terminated_new_hires", False
                    ),
                    "allow_experienced_terminations": elig.get(
                        "allow_experienced_terminations", False
                    ),
                },
            }
            _export_entry_gate_fields(elig, dbt_employer_match["eligibility"])
            dbt_vars["employer_match"] = dbt_employer_match

            # E046: Export match mode and tier configurations from Pydantic model
            match_status = employer_data.get("employer_match_status")
            if match_status is not None:
                dbt_vars["employer_match_status"] = str(match_status)

            # E046: Export tenure_match_tiers from Pydantic model
            tenure_tiers = employer_data.get("tenure_match_tiers")
            if tenure_tiers and len(tenure_tiers) > 0:
                dbt_vars["tenure_match_tiers"] = [
                    {
                        "min_years": t.get("min_years", 0),
                        "max_years": t.get("max_years"),
                        "rate": t.get("match_rate", 0),
                        "max_deferral_pct": t.get("max_deferral_pct", 6),
                    }
                    for t in tenure_tiers
                ]

            # Feature 099: Export tenure_graded_bands from Pydantic model.
            # Legacy employer_match_status='tenure_based' configs are auto-migrated
            # to the superseding 'tenure_graded' shape on export.
            tenure_graded_bands = employer_data.get("tenure_graded_bands") or []
            # Only migrate legacy tiers when no native bands exist, so a properly
            # configured tenure_graded scenario with leftover tenure_match_tiers
            # is never clobbered.
            if not tenure_graded_bands:
                migrated_status, migrated_bands = migrate_legacy_tenure_based_config(
                    str(match_status) if match_status is not None else "",
                    tenure_tiers or [],
                )
                if migrated_bands:
                    dbt_vars["employer_match_status"] = migrated_status
                    tenure_graded_bands = migrated_bands

            if tenure_graded_bands:
                dbt_vars["tenure_graded_bands"] = [
                    {
                        "min_years": b.get("min_years", 0),
                        "max_years": b.get("max_years"),
                        "tiers": [
                            {
                                "employee_min": t.get("employee_min", 0.0),
                                "employee_max": t.get("employee_max", 0.0),
                                "match_rate": t.get("match_rate", 0.0),
                            }
                            for t in b.get("tiers", [])
                        ],
                    }
                    for b in tenure_graded_bands
                ]

            # E046: Export points_match_tiers from Pydantic model
            points_tiers = employer_data.get("points_match_tiers")
            if points_tiers and len(points_tiers) > 0:
                dbt_vars["points_match_tiers"] = [
                    {
                        "min_points": t.get("min_points", 0),
                        "max_points": t.get("max_points"),
                        "rate": t.get("match_rate", 0),
                        "max_deferral_pct": t.get("max_deferral_pct", 6),
                    }
                    for t in points_tiers
                ]

        else:
            # Try legacy configuration from extra fields
            employer_legacy = getattr(cfg, "employer_match", None)
            if employer_legacy and isinstance(employer_legacy, dict):
                legacy_elig = employer_legacy.get("eligibility", {})
                legacy_min_tenure = legacy_elig.get("minimum_tenure_years", 0)
                dbt_employer_match = {
                    "apply_eligibility": employer_legacy.get(
                        "apply_eligibility", False
                    ),
                    "eligibility": {
                        "minimum_tenure_years": legacy_min_tenure,
                        "require_active_at_year_end": legacy_elig.get(
                            "require_active_at_year_end", True
                        ),
                        "minimum_hours_annual": legacy_elig.get(
                            "minimum_hours_annual", 1000
                        ),
                        "allow_new_hires": legacy_elig.get(
                            "allow_new_hires", legacy_min_tenure == 0
                        ),
                        "allow_terminated_new_hires": legacy_elig.get(
                            "allow_terminated_new_hires", False
                        ),
                        "allow_experienced_terminations": legacy_elig.get(
                            "allow_experienced_terminations", False
                        ),
                    },
                }
                dbt_vars["employer_match"] = dbt_employer_match

            else:
                dbt_vars["employer_match"] = employer_match_defaults

    except Exception as e:
        logger.warning(
            "Error processing employer_match configuration: %s", e, exc_info=True
        )
        dbt_vars["employer_match"] = employer_match_defaults

    # E084 Phase B: Export custom match tiers from dc_plan config
    # These are set via PlanAlign Studio UI and saved in scenario's config_overrides
    try:
        dc_plan = getattr(cfg, "dc_plan", None)
        if dc_plan is None and hasattr(cfg, "__dict__"):
            raw_config = cfg.__dict__.get("_raw_config", {})
            dc_plan = raw_config.get("dc_plan", {})

        if dc_plan:
            if isinstance(dc_plan, dict):
                dc_plan_dict = dc_plan
            elif hasattr(dc_plan, "model_dump"):
                dc_plan_dict = dc_plan.model_dump()
            else:
                dc_plan_dict = {}

            # Export match_enabled flag (mirrors employer_core_enabled pattern)
            match_enabled = dc_plan_dict.get("match_enabled")
            if match_enabled is not None:
                dbt_vars["employer_match_enabled"] = bool(match_enabled)

            # Export match_template (e.g., 'simple', 'tiered', 'safe_harbor', 'qaca')
            match_template = dc_plan_dict.get("match_template")
            if match_template:
                dbt_vars["match_template"] = str(match_template)

            # Export match_tiers (array of {employee_min, employee_max, match_rate})
            match_tiers = dc_plan_dict.get("match_tiers")
            if match_tiers and len(match_tiers) > 0:
                dbt_vars["match_tiers"] = match_tiers

            # Export match_cap_percent (decimal, e.g., 0.04 for 4%)
            match_cap_percent = dc_plan_dict.get("match_cap_percent")
            if match_cap_percent is not None:
                dbt_vars["match_cap_percent"] = float(match_cap_percent)

            # E010: Service-based match configuration
            # Match status: 'deferral_based' (default) or 'graded_by_service'
            match_status = dc_plan_dict.get("match_status")
            if match_status is not None:
                dbt_vars["employer_match_status"] = str(match_status)

            # E010: Service-based match graded schedule (for graded_by_service mode)
            # Each tier: {min_years, max_years (null for infinity), rate (percentage), max_deferral_pct (percentage)}
            match_graded_schedule = dc_plan_dict.get("match_graded_schedule")
            if match_graded_schedule is not None:
                if (
                    isinstance(match_graded_schedule, list)
                    and len(match_graded_schedule) > 0
                ):
                    # Transform field names for dbt macro compatibility:
                    # UI uses: service_years_min, service_years_max, match_rate, max_deferral_pct
                    # Macro expects: min_years, max_years, rate (as percentage), max_deferral_pct (as percentage)
                    transformed_schedule = []
                    for tier in match_graded_schedule:
                        transformed_tier = {
                            "min_years": tier.get(
                                "service_years_min", tier.get("min_years", 0)
                            ),
                            "max_years": tier.get(
                                "service_years_max", tier.get("max_years")
                            ),
                            # Convert decimal rate (0.50 or 2.0 for 200%) to percentage (50.0, 200.0) for macro if needed
                            "rate": (
                                (tier.get("match_rate", tier.get("rate", 0)) * 100)
                                if tier.get("match_rate") is not None
                                and tier.get("match_rate") <= 2
                                else tier.get("rate", tier.get("match_rate", 0))
                            ),
                            # Convert decimal max_deferral_pct (0.06) to percentage (6.0) for macro if needed
                            "max_deferral_pct": (
                                (tier.get("max_deferral_pct", 0) * 100)
                                if tier.get("max_deferral_pct") is not None
                                and tier.get("max_deferral_pct") <= 1
                                else tier.get("max_deferral_pct", 6)
                            ),
                        }
                        transformed_schedule.append(transformed_tier)
                    dbt_vars["employer_match_graded_schedule"] = transformed_schedule

            # E046: Tenure-based match tiers (for tenure_based mode)
            tenure_tiers = dc_plan_dict.get("tenure_match_tiers")
            tenure_tiers_pct: List[Dict[str, Any]] = []
            if tenure_tiers is not None:
                if isinstance(tenure_tiers, list) and len(tenure_tiers) > 0:
                    for tier in tenure_tiers:
                        transformed_tier = {
                            "min_years": tier.get("min_years", 0),
                            "max_years": tier.get("max_years"),
                            # Convert decimal rate (0.50 or 2.0 for 200%) to percentage (50.0, 200.0) if needed
                            "rate": (
                                (tier.get("match_rate", tier.get("rate", 0)) * 100)
                                if tier.get("match_rate") is not None
                                and tier.get("match_rate") <= 2
                                else tier.get("rate", tier.get("match_rate", 0))
                            ),
                            "max_deferral_pct": (
                                (tier.get("max_deferral_pct", 0) * 100)
                                if tier.get("max_deferral_pct") is not None
                                and tier.get("max_deferral_pct") <= 1
                                else tier.get("max_deferral_pct", 6)
                            ),
                        }
                        tenure_tiers_pct.append(transformed_tier)
                    dbt_vars["tenure_match_tiers"] = tenure_tiers_pct

            # E046: Points-based match tiers (for points_based mode)
            points_tiers = dc_plan_dict.get("points_match_tiers")
            if points_tiers is not None:
                if isinstance(points_tiers, list) and len(points_tiers) > 0:
                    transformed_tiers = []
                    for tier in points_tiers:
                        transformed_tier = {
                            "min_points": tier.get("min_points", 0),
                            "max_points": tier.get("max_points"),
                            # Convert decimal rate (0.50 or 2.0 for 200%) to percentage (50.0, 200.0) if needed
                            "rate": (
                                (tier.get("match_rate", tier.get("rate", 0)) * 100)
                                if tier.get("match_rate") is not None
                                and tier.get("match_rate") <= 2
                                else tier.get("rate", tier.get("match_rate", 0))
                            ),
                            "max_deferral_pct": (
                                (tier.get("max_deferral_pct", 0) * 100)
                                if tier.get("max_deferral_pct") is not None
                                and tier.get("max_deferral_pct") <= 1
                                else tier.get("max_deferral_pct", 6)
                            ),
                        }
                        transformed_tiers.append(transformed_tier)
                    dbt_vars["points_match_tiers"] = transformed_tiers

            # Feature 099: Tenure-graded multi-tier match bands (for tenure_graded mode).
            # Unlike tenure_match_tiers/points_match_tiers above, these are saved by the
            # Studio UI already in decimal form (employee_min/employee_max/match_rate as
            # 0.02/0.08/1.00, not percentages) to match the macro's expected shape.
            tenure_graded_bands = dc_plan_dict.get("tenure_graded_bands")
            # Only migrate legacy tiers when no native bands were saved. This covers
            # scenarios saved before band persistence existed (status=tenure_graded
            # but no tenure_graded_bands, only leftover tenure_match_tiers), which
            # would otherwise compute zero match. A properly configured scenario with
            # real bands is never clobbered.
            # migrate_legacy_tenure_based_config expects whole-number-percent
            # match_rate/max_deferral_pct (the Pydantic TenureMatchTier convention),
            # so use tenure_tiers_pct (already converted above), not the raw
            # decimal-or-percent dc_plan input.
            if not tenure_graded_bands:
                migrated_status, migrated_bands = migrate_legacy_tenure_based_config(
                    str(match_status) if match_status is not None else "",
                    [
                        {
                            "min_years": t["min_years"],
                            "max_years": t["max_years"],
                            "match_rate": t["rate"],
                            "max_deferral_pct": t["max_deferral_pct"],
                        }
                        for t in tenure_tiers_pct
                    ],
                )
                if migrated_bands:
                    dbt_vars["employer_match_status"] = migrated_status
                    tenure_graded_bands = migrated_bands

            if tenure_graded_bands and len(tenure_graded_bands) > 0:
                dbt_vars["tenure_graded_bands"] = [
                    {
                        "min_years": b.get("min_years", 0),
                        "max_years": b.get("max_years"),
                        "tiers": [
                            {
                                "employee_min": t.get("employee_min", 0.0),
                                "employee_max": t.get("employee_max", 0.0),
                                "match_rate": t.get("match_rate", 0.0),
                            }
                            for t in b.get("tiers", [])
                        ],
                    }
                    for b in tenure_graded_bands
                ]

            # E095: Export match eligibility from dc_plan (UI format) to employer_match structure
            # The UI sends flat fields like match_min_hours_annual, we need to merge into employer_match
            match_eligibility_overrides = {}
            if dc_plan_dict.get("match_min_tenure_years") is not None:
                match_eligibility_overrides["minimum_tenure_years"] = int(
                    dc_plan_dict["match_min_tenure_years"]
                )
            if dc_plan_dict.get("match_require_year_end_active") is not None:
                match_eligibility_overrides["require_active_at_year_end"] = (
                    dc_plan_dict["match_require_year_end_active"]
                )
            if dc_plan_dict.get("match_min_hours_annual") is not None:
                match_eligibility_overrides["minimum_hours_annual"] = int(
                    dc_plan_dict["match_min_hours_annual"]
                )
            if dc_plan_dict.get("match_allow_terminated_new_hires") is not None:
                match_eligibility_overrides["allow_terminated_new_hires"] = (
                    dc_plan_dict["match_allow_terminated_new_hires"]
                )
            if dc_plan_dict.get("match_allow_experienced_terminations") is not None:
                match_eligibility_overrides["allow_experienced_terminations"] = (
                    dc_plan_dict["match_allow_experienced_terminations"]
                )
            # E047: Export match_allow_new_hires from dc_plan (UI path)
            if dc_plan_dict.get("match_allow_new_hires") is not None:
                match_eligibility_overrides["allow_new_hires"] = dc_plan_dict[
                    "match_allow_new_hires"
                ]
            has_match_allocation_overrides = bool(match_eligibility_overrides)
            has_match_entry_keys = _has_entry_gate_keys(dc_plan_dict, prefix="match_")
            _export_entry_gate_fields(
                dc_plan_dict, match_eligibility_overrides, prefix="match_"
            )

            # Merge dc_plan eligibility overrides (and explicit entry-gate resets) into employer_match.
            # Entry-gate-only edits do NOT flip apply_eligibility=False to True, avoiding
            # resurrecting dormant annual allocation rules from legacy match configs.
            if match_eligibility_overrides or has_match_entry_keys:
                if "employer_match" not in dbt_vars:
                    dbt_vars["employer_match"] = employer_match_defaults.copy()
                # Deep merge eligibility
                current_eligibility = (
                    dbt_vars["employer_match"].get("eligibility", {}).copy()
                )
                current_eligibility.update(match_eligibility_overrides)
                _clear_reset_entry_gate_fields(
                    dc_plan_dict, current_eligibility, prefix="match_"
                )
                # If UI changed minimum_tenure_years but didn't explicitly set
                # allow_new_hires, re-derive it from the new tenure value to
                # avoid a stale True surviving from the original config
                if (
                    "minimum_tenure_years" in match_eligibility_overrides
                    and "allow_new_hires" not in match_eligibility_overrides
                ):
                    current_eligibility["allow_new_hires"] = (
                        current_eligibility["minimum_tenure_years"] == 0
                    )
                dbt_vars["employer_match"]["eligibility"] = current_eligibility
                if has_match_allocation_overrides:
                    dbt_vars["employer_match"]["apply_eligibility"] = True

    except Exception as e:
        raise ValueError(f"Invalid dc_plan match configuration: {e}") from e

    employer = cfg.employer_match
    legacy_fields = employer.model_fields_set if employer is not None else set()
    if "match_tiers" not in dbt_vars and legacy_fields & {"active_formula", "formulas"}:
        logger.warning(
            "Legacy employer_match formulas are ignored; the match uses "
            "dc_plan.match_tiers (default 100% of first 3% + 50% of next 2%)."
        )

    _apply_match_hired_on_or_after(cfg, dbt_vars)

    match_max = _compute_match_max_deferral_rate(dbt_vars)
    if match_max is not None:
        dbt_vars["employer_match_max_deferral_rate"] = match_max

    return dbt_vars


def _export_compensation_vars(cfg: "SimulationConfig") -> Dict[str, Any]:
    """Export promotion compensation and job level settings to dbt vars.

    Handles: Epic E059 (promotion compensation), E082 (job level compensation).
    """
    dbt_vars: Dict[str, Any] = {}

    # Epic E059: Promotion compensation configuration
    promotion = cfg.compensation.promotion_compensation
    # Flat promotion fields are legacy; their default values defer to nested settings.
    if cfg.compensation.promotion_increase != 0.125:
        dbt_vars["promotion_base_increase_pct"] = cfg.compensation.promotion_increase
    else:
        dbt_vars["promotion_base_increase_pct"] = promotion.base_increase_pct

    if cfg.compensation.promotion_distribution_range != 0.05:
        dbt_vars["promotion_distribution_range"] = (
            cfg.compensation.promotion_distribution_range
        )
    else:
        dbt_vars["promotion_distribution_range"] = promotion.distribution_range

    dbt_vars["promotion_max_cap_pct"] = promotion.max_cap_pct
    dbt_vars["promotion_max_cap_amount"] = promotion.max_cap_amount
    dbt_vars["promotion_distribution_type"] = promotion.distribution_type
    dbt_vars["promotion_level_overrides"] = promotion.level_overrides or {}
    dbt_vars["promotion_normal_std_dev"] = promotion.advanced.normal_std_dev

    # E082: Promotion rate multiplier
    dbt_vars["promotion_rate_multiplier"] = cfg.compensation.promotion_rate_multiplier

    # Market adjustments
    if promotion.advanced.market_adjustments:
        dbt_vars["promotion_market_adjustments"] = promotion.advanced.market_adjustments

    # Omit the default so existing configs keep their fingerprints.
    salary_growth_rate = cfg.new_hire.get("salary_growth_rate", 0.0)
    if salary_growth_rate:
        dbt_vars["new_hire_salary_growth_rate"] = salary_growth_rate
    if cfg.new_hire.get("shared_pay_scale"):
        dbt_vars["shared_pay_scale"] = True
    hire_pay_ratio = cfg.new_hire.get("hire_pay_ratio")
    if hire_pay_ratio is not None:
        dbt_vars["hire_pay_ratio"] = hire_pay_ratio

    # E082: Job level compensation from new_hire config
    try:
        new_hire_config = getattr(cfg, "new_hire", None)
        if new_hire_config is None and hasattr(cfg, "__dict__"):
            raw_config = cfg.__dict__.get("_raw_config", {})
            new_hire_config = raw_config.get("new_hire", {})

        if new_hire_config:
            job_level_comp = (
                new_hire_config.get("job_level_compensation")
                if isinstance(new_hire_config, dict)
                else getattr(new_hire_config, "job_level_compensation", None)
            )
            if job_level_comp and len(job_level_comp) > 0:
                dbt_vars["job_level_compensation"] = job_level_comp

            # New-hire age distribution: list of {"age": int, "weight": float}.
            # Overrides the config_new_hire_age_distribution seed in
            # int_hiring_events, so a distribution set in the UI (or tuned in
            # calibration) actually reaches the run.
            age_distribution = (
                new_hire_config.get("age_distribution")
                if isinstance(new_hire_config, dict)
                else getattr(new_hire_config, "age_distribution", None)
            )
            if age_distribution and len(age_distribution) > 0:
                dbt_vars["new_hire_age_distribution"] = age_distribution

            market_scenario = (
                new_hire_config.get("market_scenario")
                if isinstance(new_hire_config, dict)
                else getattr(new_hire_config, "market_scenario", None)
            )
            if market_scenario:
                market_adjustments = {
                    "conservative": -5,
                    "baseline": 0,
                    "competitive": 5,
                    "aggressive": 10,
                }
                dbt_vars["market_scenario_adjustment"] = market_adjustments.get(
                    market_scenario, 0
                )

    except Exception as e:
        logger.warning("Error processing new_hire configuration: %s", e, exc_info=True)

    return dbt_vars


def _export_threading_vars(cfg: "SimulationConfig") -> Dict[str, Any]:
    """Export threading and event generation mode settings to dbt vars.

    Handles: E068C threading, E068G event generation mode, E077 cohort engine.
    """
    dbt_vars: Dict[str, Any] = {}

    # E068C Threading configuration
    e068c_config = cfg.get_e068c_threading_config()
    dbt_vars["dbt_threads"] = e068c_config.dbt_threads
    dbt_vars["event_shards"] = e068c_config.event_shards
    dbt_vars["max_parallel_years"] = e068c_config.max_parallel_years

    # E068G Event generation mode (SQL-only after E024)
    dbt_vars["event_generation_mode"] = "sql"

    return dbt_vars


def _transform_age_tiers(age_schedule: list) -> list:
    """Map age tiers to the macro shape (rate as a percentage, e.g. 0.06 -> 6.0)."""
    return [
        {
            "min_age": tier.get("min_age", 0),
            "max_age": tier.get("max_age"),
            "rate": (
                (tier.get("contribution_rate", tier.get("rate", 0)) * 100)
                if tier.get("contribution_rate") is not None
                else tier.get("rate", 0)
            ),
        }
        for tier in age_schedule
    ]


POINTS_MIN_SERVICE_DBT_VARS = (
    "employer_core_points_min_service_years",
    "employer_core_points_pre_service_rate",
)


def _points_min_service_vars(source: Dict[str, Any], prefix: str) -> Dict[str, Any]:
    """Export the optional points-core service minimum; empty when unset (#1222).

    Both keys are validated together at load, so a half-set pair never reaches here.
    """
    min_years = source.get(f"{prefix}points_min_service_years")
    pre_service_rate = source.get(f"{prefix}points_pre_service_rate")
    if min_years is None or pre_service_rate is None:
        return {}
    return {
        "employer_core_points_min_service_years": int(min_years),
        "employer_core_points_pre_service_rate": float(pre_service_rate),
    }


def _dc_plan_from_cfg(cfg: "SimulationConfig") -> Any:
    dc_plan = getattr(cfg, "dc_plan", None)
    if dc_plan is None and hasattr(cfg, "__dict__"):
        raw_config = cfg.__dict__.get("_raw_config", {})
        if isinstance(raw_config, dict):
            dc_plan = raw_config.get("dc_plan")
    return dc_plan


def resolve_core_hired_on_or_after(cfg: "SimulationConfig") -> Optional[str]:
    """Resolve the effective core hire-date cutoff from YAML and Studio config."""
    core_contrib = getattr(cfg, "employer_core_contribution", None)
    return validate_core_hired_on_or_after(core_contrib, _dc_plan_from_cfg(cfg))


def resolve_match_hired_on_or_after(cfg: "SimulationConfig") -> Optional[str]:
    """Resolve the effective match hire-date cutoff from YAML and Studio config."""
    employer_match = getattr(cfg, "employer_match", None)
    return validate_match_hired_on_or_after(employer_match, _dc_plan_from_cfg(cfg))


def _apply_hired_on_or_after(
    dbt_vars: Dict[str, Any],
    *,
    block_key: str,
    cutoff: Optional[str],
) -> None:
    """Export ``<block_key>.eligibility.hired_on_or_after`` only when set.

    When cleared by Studio (explicit ``None`` or blank string), removes any
    inherited cutoff so ``to_dbt_vars`` and config fingerprints match an omitted
    setting.
    """
    if cutoff is not None:
        block = dbt_vars.setdefault(block_key, {})
        current_eligibility = block.get("eligibility")
        eligibility = (
            current_eligibility.copy() if isinstance(current_eligibility, dict) else {}
        )
        eligibility["hired_on_or_after"] = cutoff
        block["eligibility"] = eligibility
        return

    block = dbt_vars.get(block_key)
    if isinstance(block, dict) and isinstance(block.get("eligibility"), dict):
        block["eligibility"].pop("hired_on_or_after", None)


def _apply_core_hired_on_or_after(
    cfg: "SimulationConfig", dbt_vars: Dict[str, Any]
) -> None:
    _apply_hired_on_or_after(
        dbt_vars,
        block_key="employer_core_contribution",
        cutoff=resolve_core_hired_on_or_after(cfg),
    )


def _apply_match_hired_on_or_after(
    cfg: "SimulationConfig", dbt_vars: Dict[str, Any]
) -> None:
    _apply_hired_on_or_after(
        dbt_vars,
        block_key="employer_match",
        cutoff=resolve_match_hired_on_or_after(cfg),
    )


def _export_core_contribution_vars(cfg: "SimulationConfig") -> Dict[str, Any]:
    """Export employer core contribution settings to dbt vars.

    Handles nested employer_core_contribution configuration.
    """
    dbt_vars: Dict[str, Any] = {}

    try:
        core_contrib = getattr(cfg, "employer_core_contribution", None)
        if core_contrib:
            enabled = core_contrib.get("enabled")
            rate = core_contrib.get("contribution_rate")
            eligibility = core_contrib.get("eligibility") or {}

            # Flat vars (backward compatibility)
            if enabled is not None:
                dbt_vars["employer_core_enabled"] = bool(enabled)
            if rate is not None:
                dbt_vars["employer_core_contribution_rate"] = float(rate)

            # Export status and graded/points schedules from direct YAML path
            # (previously only exported from dc_plan UI path, causing cold-start bug)
            status = core_contrib.get("status")
            if status is not None:
                dbt_vars["employer_core_status"] = str(status)

            integration = core_contrib.get("integration")
            if isinstance(integration, dict):
                dbt_vars["employer_core_integration_enabled"] = bool(
                    integration.get("enabled", False)
                )
                dbt_vars["employer_core_integration_level_mode"] = str(
                    integration.get("level_mode", "ss_wage_base")
                )
                dbt_vars["employer_core_integration_level_value"] = integration.get(
                    "level_value"
                )
                dbt_vars["employer_core_integration_disparity_rate"] = float(
                    integration.get("disparity_rate", 0.0)
                )

            graded_schedule = core_contrib.get("graded_schedule")
            if isinstance(graded_schedule, list) and len(graded_schedule) > 0:
                transformed_schedule = []
                for tier in graded_schedule:
                    transformed_tier = {
                        "min_years": tier.get(
                            "service_years_min", tier.get("min_years", 0)
                        ),
                        "max_years": tier.get(
                            "service_years_max", tier.get("max_years")
                        ),
                        # Convert decimal rate (0.06) to percentage (6.0) for macro
                        "rate": (
                            (tier.get("contribution_rate", tier.get("rate", 0)) * 100)
                            if tier.get("contribution_rate") is not None
                            else tier.get("rate", 0)
                        ),
                    }
                    transformed_schedule.append(transformed_tier)
                dbt_vars["employer_core_graded_schedule"] = transformed_schedule

            points_schedule = core_contrib.get("points_schedule")
            if isinstance(points_schedule, list) and len(points_schedule) > 0:
                transformed_points = []
                for tier in points_schedule:
                    transformed_tier = {
                        "min_points": tier.get("min_points", 0),
                        "max_points": tier.get("max_points"),
                        "rate": (
                            (tier.get("contribution_rate", tier.get("rate", 0)) * 100)
                            if tier.get("contribution_rate") is not None
                            else tier.get("rate", 0)
                        ),
                    }
                    transformed_points.append(transformed_tier)
                dbt_vars["employer_core_points_schedule"] = transformed_points
            dbt_vars.update(_points_min_service_vars(core_contrib, ""))

            age_schedule = core_contrib.get("age_schedule")
            if isinstance(age_schedule, list) and len(age_schedule) > 0:
                dbt_vars["employer_core_age_schedule"] = _transform_age_tiers(
                    age_schedule
                )

            if eligibility:
                require_active = eligibility.get("require_active_at_year_end")
                allow_terminated_new_hires = eligibility.get(
                    "allow_terminated_new_hires"
                )
                allow_experienced_terminations = eligibility.get(
                    "allow_experienced_terminations"
                )

                if require_active is not None:
                    dbt_vars["core_require_active_eoy"] = bool(require_active)
                if allow_terminated_new_hires is not None:
                    dbt_vars["core_allow_terminated_new_hires"] = bool(
                        allow_terminated_new_hires
                    )
                if allow_experienced_terminations is not None:
                    dbt_vars["core_allow_experienced_terminations"] = bool(
                        allow_experienced_terminations
                    )

            # Nested var (required by int_employer_eligibility.sql)
            dbt_core_nested: Dict[str, Any] = {}
            if enabled is not None:
                dbt_core_nested["enabled"] = bool(enabled)
            if rate is not None:
                dbt_core_nested["contribution_rate"] = float(rate)

            nested_elig: Dict[str, Any] = {}
            for key in (
                "minimum_tenure_years",
                "require_active_at_year_end",
                "minimum_hours_annual",
                "allow_new_hires",
                "allow_terminated_new_hires",
                "allow_experienced_terminations",
            ):
                if key in eligibility and eligibility.get(key) is not None:
                    nested_elig[key] = eligibility.get(key)
            _export_entry_gate_fields(eligibility, nested_elig)

            # E047: Apply conditional allow_new_hires default when not explicitly set
            # Default tenure to 1 to match dbt's int_employer_eligibility.sql default
            if "allow_new_hires" not in nested_elig:
                core_min_tenure = nested_elig.get("minimum_tenure_years", 1)
                nested_elig["allow_new_hires"] = core_min_tenure == 0

            if nested_elig:
                dbt_core_nested["eligibility"] = nested_elig

            if dbt_core_nested:
                dbt_vars["employer_core_contribution"] = dbt_core_nested
    except ValueError:
        raise
    except Exception:
        pass

    # E095: Export core eligibility from dc_plan (UI format) to employer_core_contribution structure
    # The UI sends flat fields like core_min_hours_annual, we need to merge into employer_core_contribution
    try:
        dc_plan = getattr(cfg, "dc_plan", None)
        if dc_plan is None and hasattr(cfg, "__dict__"):
            raw_config = cfg.__dict__.get("_raw_config", {})
            dc_plan = raw_config.get("dc_plan", {})

        if dc_plan:
            if isinstance(dc_plan, dict):
                dc_plan_dict = dc_plan
            elif hasattr(dc_plan, "model_dump"):
                dc_plan_dict = dc_plan.model_dump()
            else:
                dc_plan_dict = {}

            core_eligibility_overrides = {}
            if dc_plan_dict.get("core_min_tenure_years") is not None:
                core_eligibility_overrides["minimum_tenure_years"] = int(
                    dc_plan_dict["core_min_tenure_years"]
                )
            if dc_plan_dict.get("core_require_year_end_active") is not None:
                core_eligibility_overrides["require_active_at_year_end"] = bool(
                    dc_plan_dict["core_require_year_end_active"]
                )
            if dc_plan_dict.get("core_min_hours_annual") is not None:
                core_eligibility_overrides["minimum_hours_annual"] = int(
                    dc_plan_dict["core_min_hours_annual"]
                )
            if dc_plan_dict.get("core_allow_terminated_new_hires") is not None:
                core_eligibility_overrides["allow_terminated_new_hires"] = bool(
                    dc_plan_dict["core_allow_terminated_new_hires"]
                )
            if dc_plan_dict.get("core_allow_experienced_terminations") is not None:
                core_eligibility_overrides["allow_experienced_terminations"] = bool(
                    dc_plan_dict["core_allow_experienced_terminations"]
                )
            # E047: Export core_allow_new_hires from dc_plan (UI path)
            if dc_plan_dict.get("core_allow_new_hires") is not None:
                core_eligibility_overrides["allow_new_hires"] = bool(
                    dc_plan_dict["core_allow_new_hires"]
                )
            _export_entry_gate_fields(
                dc_plan_dict, core_eligibility_overrides, prefix="core_"
            )

            # Also handle core enabled, contribution rate, status and graded schedule from dc_plan
            core_top_level: Dict[str, Any] = {}
            if dc_plan_dict.get("core_enabled") is not None:
                core_top_level["enabled"] = bool(dc_plan_dict["core_enabled"])
                dbt_vars["employer_core_enabled"] = bool(dc_plan_dict["core_enabled"])
            if dc_plan_dict.get("core_contribution_rate_percent") is not None:
                # UI sends as percentage (e.g., 1.0 for 1%), convert to decimal (0.01)
                rate_decimal = (
                    float(dc_plan_dict["core_contribution_rate_percent"]) / 100.0
                )
                core_top_level["contribution_rate"] = rate_decimal
                dbt_vars["employer_core_contribution_rate"] = rate_decimal

            # Core status: 'none', 'flat', or 'graded_by_service'
            if dc_plan_dict.get("core_status") is not None:
                core_top_level["status"] = str(dc_plan_dict["core_status"])
                dbt_vars["employer_core_status"] = str(dc_plan_dict["core_status"])

            # Core graded schedule (for graded_by_service mode)
            if dc_plan_dict.get("core_graded_schedule") is not None:
                graded_schedule = dc_plan_dict["core_graded_schedule"]
                if isinstance(graded_schedule, list) and len(graded_schedule) > 0:
                    core_top_level["graded_schedule"] = graded_schedule
                    # Transform field names for dbt macro compatibility:
                    # UI uses: service_years_min, service_years_max, contribution_rate
                    # Macro expects: min_years, max_years, rate (as percentage)
                    transformed_schedule = []
                    for tier in graded_schedule:
                        transformed_tier = {
                            "min_years": tier.get(
                                "service_years_min", tier.get("min_years", 0)
                            ),
                            "max_years": tier.get(
                                "service_years_max", tier.get("max_years")
                            ),
                            # Convert decimal rate (0.06) to percentage (6.0) for macro
                            "rate": (
                                (
                                    tier.get("contribution_rate", tier.get("rate", 0))
                                    * 100
                                )
                                if tier.get("contribution_rate") is not None
                                else tier.get("rate", 0)
                            ),
                        }
                        transformed_schedule.append(transformed_tier)
                    dbt_vars["employer_core_graded_schedule"] = transformed_schedule

            # E053: Core points schedule (for points_based mode)
            if dc_plan_dict.get("core_points_schedule") is not None:
                points_schedule = dc_plan_dict["core_points_schedule"]
                if isinstance(points_schedule, list) and len(points_schedule) > 0:
                    core_top_level["points_schedule"] = points_schedule
                    # Transform field names for dbt macro compatibility:
                    # API uses: min_points, max_points, contribution_rate (decimal)
                    # Macro expects: min_points, max_points, rate (percentage)
                    transformed_points = []
                    for tier in points_schedule:
                        transformed_tier = {
                            "min_points": tier.get("min_points", 0),
                            "max_points": tier.get("max_points"),
                            # Convert decimal rate (0.03) to percentage (3.0) for macro
                            "rate": (
                                (
                                    tier.get("contribution_rate", tier.get("rate", 0))
                                    * 100
                                )
                                if tier.get("contribution_rate") is not None
                                else tier.get("rate", 0)
                            ),
                        }
                        transformed_points.append(transformed_tier)
                    dbt_vars["employer_core_points_schedule"] = transformed_points
            min_service_vars = _points_min_service_vars(dc_plan_dict, "core_")
            if "core_points_min_service_years" in dc_plan_dict:
                # Studio's explicit null turns off a minimum set in the YAML core block.
                for key in POINTS_MIN_SERVICE_DBT_VARS:
                    dbt_vars.pop(key, None)
            dbt_vars.update(min_service_vars)
            core_top_level.update(
                {
                    key.removeprefix("employer_core_"): value
                    for key, value in min_service_vars.items()
                }
            )

            # Age-banded core schedule (for age_banded mode)
            if dc_plan_dict.get("core_age_schedule") is not None:
                age_schedule = dc_plan_dict["core_age_schedule"]
                if isinstance(age_schedule, list) and len(age_schedule) > 0:
                    core_top_level["age_schedule"] = age_schedule
                    dbt_vars["employer_core_age_schedule"] = _transform_age_tiers(
                        age_schedule
                    )

            # Social Security integration (permitted disparity). Composes with any
            # core status, so it is exported independently of the schedules above.
            # Without this the Studio shape validates but never reaches dbt, and
            # integration silently never activates.
            if dc_plan_dict.get("core_integration_enabled") is not None:
                integration_settings = normalize_dc_plan_integration(dc_plan_dict)
                core_top_level["integration"] = integration_settings
                dbt_vars["employer_core_integration_enabled"] = integration_settings[
                    "enabled"
                ]
                dbt_vars["employer_core_integration_level_mode"] = integration_settings[
                    "level_mode"
                ]
                dbt_vars["employer_core_integration_level_value"] = (
                    integration_settings["level_value"]
                )
                dbt_vars["employer_core_integration_disparity_rate"] = (
                    integration_settings["disparity_rate"]
                )

            has_core_entry_keys = _has_entry_gate_keys(dc_plan_dict, prefix="core_")
            # Merge dc_plan eligibility overrides (and explicit entry-gate resets) into employer_core_contribution
            if core_eligibility_overrides or core_top_level or has_core_entry_keys:
                if "employer_core_contribution" not in dbt_vars:
                    dbt_vars["employer_core_contribution"] = {}
                # Merge top-level fields
                dbt_vars["employer_core_contribution"].update(core_top_level)
                if (
                    "core_points_min_service_years" in dc_plan_dict
                    and not min_service_vars
                ):
                    for key in POINTS_MIN_SERVICE_DBT_VARS:
                        dbt_vars["employer_core_contribution"].pop(
                            key.removeprefix("employer_core_"), None
                        )
                # Deep merge eligibility
                if core_eligibility_overrides or has_core_entry_keys:
                    current_eligibility = dbt_vars["employer_core_contribution"].get(
                        "eligibility", {}
                    )
                    if isinstance(current_eligibility, dict):
                        current_eligibility = current_eligibility.copy()
                    else:
                        current_eligibility = {}
                    current_eligibility.update(core_eligibility_overrides)
                    _clear_reset_entry_gate_fields(
                        dc_plan_dict, current_eligibility, prefix="core_"
                    )
                    # If UI changed minimum_tenure_years but didn't explicitly set
                    # allow_new_hires, re-derive it from the new tenure value
                    if (
                        "minimum_tenure_years" in core_eligibility_overrides
                        and "allow_new_hires" not in core_eligibility_overrides
                    ):
                        current_eligibility["allow_new_hires"] = (
                            current_eligibility["minimum_tenure_years"] == 0
                        )
                    dbt_vars["employer_core_contribution"][
                        "eligibility"
                    ] = current_eligibility

    except ValueError:
        raise
    except Exception as e:
        logger.warning(
            "Error processing dc_plan core configuration: %s", e, exc_info=True
        )

    _apply_core_hired_on_or_after(cfg, dbt_vars)

    return dbt_vars


def resolve_effective_core_contribution(
    config: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """Resolve `dc_plan` core settings into the canonical nested block.

    Studio writes its plan design into `dc_plan`, so a merged config carries two
    representations of the same design and only `to_dbt_vars` knows which one
    wins. This exposes that single precedence rule to callers that need to
    *record* the effective design (#523) rather than run it, so the archived
    artifact and the engine cannot disagree.

    Returns the resolved `employer_core_contribution` block, or None when
    `dc_plan` contributes no core settings (a YAML-configured design), so the
    caller can leave such configs untouched. The None case matters: the YAML
    path of `_export_core_contribution_vars` *derives* `allow_new_hires`, so
    unconditionally overlaying would rewrite configs Studio never touched.
    """
    dc_plan = config.get("dc_plan") or {}
    if not isinstance(dc_plan, dict):
        dc_plan = getattr(dc_plan, "model_dump", dict)() or {}
    if not any(key.startswith("core_") for key in dc_plan):
        return None

    # `_export_core_contribution_vars` reaches its inputs through `getattr`, so a
    # namespace over the merged dict satisfies it without building a validated
    # SimulationConfig — which a Studio config dict may not satisfy anyway.
    core_vars = _export_core_contribution_vars(
        typing.cast("SimulationConfig", SimpleNamespace(**config))
    )
    return core_vars.get("employer_core_contribution")


def _export_deferral_match_response_vars(cfg: "SimulationConfig") -> Dict[str, Any]:
    """Export deferral match response settings to dbt vars.

    E058: Match-responsive deferral adjustments.
    Exports all DeferralMatchResponseSettings fields as flat dbt variables
    prefixed with `deferral_match_response_`.
    """
    dbt_vars: Dict[str, Any] = {}

    try:
        dmr = cfg.deferral_match_response
        dbt_vars["deferral_match_response_enabled"] = bool(dmr.enabled)
        dbt_vars["deferral_match_response_upward_participation_rate"] = float(
            dmr.upward_participation_rate
        )
        dbt_vars["deferral_match_response_upward_maximize_rate"] = float(
            dmr.upward_maximize_rate
        )
        dbt_vars["deferral_match_response_upward_partial_factor"] = float(
            dmr.upward_partial_increase_factor
        )
        dbt_vars["deferral_match_response_downward_enabled"] = bool(
            dmr.downward_enabled
        )
        dbt_vars["deferral_match_response_downward_participation_rate"] = float(
            dmr.downward_participation_rate
        )
        dbt_vars["deferral_match_response_downward_reduce_to_max_rate"] = float(
            dmr.downward_reduce_to_max_rate
        )
        dbt_vars["deferral_match_response_downward_partial_factor"] = float(
            dmr.downward_partial_decrease_factor
        )

        # Feature 102: the match-maximizing ceiling is exported once, always-on, as
        # `employer_match_max_deferral_rate` (see _export_employer_match_vars). The
        # deferral-match-response model reads that canonical var directly, so no
        # separate `deferral_match_response_match_max_rate` alias is needed.
    except Exception:
        # Feature not configured - use defaults (disabled)
        dbt_vars["deferral_match_response_enabled"] = False

    return dbt_vars


def _export_ensemble_freeze_vars(cfg: "SimulationConfig") -> Dict[str, Any]:
    """Export per-subsystem seed overrides only for attribution freeze runs.

    The default empty mapping must produce no variables.  Besides preserving
    ordinary dbt compilation, this keeps ``compute_config_fingerprint`` stable
    for every pre-ensemble configuration.
    """
    ensemble = getattr(cfg, "ensemble", None)
    frozen_seeds = getattr(ensemble, "frozen_subsystem_seeds", {})
    return {
        f"random_seed_{subsystem}": int(seed)
        for subsystem, seed in frozen_seeds.items()
    }


def validate_enrollment_cap(cfg: "SimulationConfig") -> None:
    """Reject an effective voluntary cap that contradicts an active AE floor."""
    enrollment = _export_enrollment_vars(cfg)
    if not enrollment.get("auto_enrollment_enabled", True):
        return
    behavior = _export_participant_behavior_vars(cfg)
    tiers = behavior["below_default_share_tiers"]
    cap = enrollment["voluntary_max_deferral_rate"]
    defaults = [("global", enrollment["auto_enrollment_default_deferral_rate"])]
    if cfg.plan_design_parameters is not None:
        from .plan_design import PlanDesignParametersMap

        parameters = PlanDesignParametersMap.model_validate(cfg.plan_design_parameters)
        defaults.extend(
            (design, terms.auto_enrollment.default_deferral_rate)
            for design, terms in parameters.root.items()
        )
    for design, default in defaults:
        share = next(
            tier["share"]
            for tier in tiers
            if tier["max_auto_enroll_default_rate"] is None
            or default <= tier["max_auto_enroll_default_rate"]
        )
        if share > 0 and cap < default:
            raise ValueError(
                f"voluntary_max_deferral_rate ({cap:g}) must be >= "
                f"auto_enrollment_default_deferral_rate ({default:g}) for {design} "
                "when below-default share is positive"
            )


def to_dbt_vars(
    cfg: "SimulationConfig", *, database_path: Path | None = None
) -> Dict[str, Any]:
    """Map typed config to dbt vars compatible with existing models.

    Mirrors the existing `extract_dbt_vars_from_config` behavior in a typed way.

    This function has been decomposed into focused helper functions for
    maintainability (E073 Config Refactoring). Each helper handles a specific
    domain of configuration export.
    """
    validate_enrollment_cap(cfg)
    # Compose dbt_vars from focused helper functions
    # E101: Order matters! Later exports override earlier ones.
    # Legacy YAML (deferral_auto_escalation) runs first, then UI (dc_plan) settings
    # override via _export_enrollment_vars, ensuring UI takes precedence.
    dbt_vars: Dict[str, Any] = {}
    dbt_vars.update(_export_simulation_vars(cfg))
    dbt_vars.update(_export_legacy_vars(cfg))  # Legacy YAML settings (lowest priority)
    dbt_vars.update(
        _export_enrollment_vars(cfg)
    )  # UI dc_plan settings (override legacy)
    dbt_vars.update(_export_employer_match_vars(cfg))
    dbt_vars.update(_export_compensation_vars(cfg))
    dbt_vars.update(_export_threading_vars(cfg))
    dbt_vars.update(_export_core_contribution_vars(cfg))
    dbt_vars.update(_export_deferral_match_response_vars(cfg))
    dbt_vars.update(_export_ensemble_freeze_vars(cfg))
    dbt_vars.update(_export_participant_behavior_vars(cfg))
    source = cfg.contribution_sources.model_dump(mode="json", exclude={"wage_evidence"})
    dbt_vars["contribution_sources"] = source
    dbt_vars["contribution_wage_evidence_path"] = ""
    if database_path is not None:
        from .wage_evidence import write_wage_evidence

        dbt_vars["contribution_wage_evidence_path"] = str(
            write_wage_evidence(cfg.contribution_sources, database_path)
        )

    # Remove any keys marked with the _REMOVE_KEY sentinel
    # This allows UI to explicitly clear values set by legacy YAML
    keys_to_remove = [k for k, v in dbt_vars.items() if v is _REMOVE_KEY]
    for key in keys_to_remove:
        del dbt_vars[key]

    return dbt_vars
