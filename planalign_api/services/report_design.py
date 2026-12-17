"""Describe a scenario's plan design in plain words for the client report.

Reads the Studio ``dc_plan`` block and states what the engine does with it:
units and fallbacks mirror ``planalign_orchestrator.config.export`` (how each
setting reaches dbt) and the dbt macros that apply it. A setting the config
does not carry is said to be "not recorded" rather than assumed, unless the
engine applies a fixed default that is read from the engine itself, because a
wrong plan design in a client brief reads as fact.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
import math
import re
from typing import Any

from planalign_api.models.report import ReportPlanDesign, ReportPlanDesignSummary
from planalign_orchestrator.config.loader import (
    core_integration_config,
    resolve_design_core_payload,
)
from planalign_orchestrator.config.permitted_disparity import (
    normalize_dc_plan_integration,
)
from planalign_orchestrator.config.workforce import (
    validate_core_hired_on_or_after,
    validate_match_hired_on_or_after,
)

NOT_RECORDED = "Not recorded in this scenario's plan design."

# Defaults of the dbt vars in dbt/macros/enrollment_eligibility.sql, applied
# when neither dc_plan nor enrollment.auto_enrollment sets the value. A test
# reads the macro so these cannot drift from the engine.
ENGINE_AUTO_ENROLL_SCOPE = "all_eligible_employees"
ENGINE_AUTO_ENROLL_CUTOFF = "2020-01-01"
# export._SCOPE_MAP: the Studio value -> the engine's scope.
_SCOPES = {
    "new_hires_only": "new_hires_only",
    "all_eligible": "all_eligible_employees",
    "all_eligible_employees": "all_eligible_employees",
}

Config = Mapping[str, Any]
Band = Mapping[str, Any]


@dataclass(frozen=True)
class AssignedDesignDescription:
    """Plain-language summary of one design in a multi-design (grandfathered) run."""

    plan_design_id: str
    cohort: str
    match: str
    core: str
    match_is_none: bool
    core_is_none: bool


def describe_plan_design(config: Config | None) -> ReportPlanDesign:
    """Plain-language eligibility, enrollment, escalation, match and core."""
    cfg = config or {}
    dc = cfg.get("dc_plan")
    assigned = describe_assigned_designs(cfg)
    if assigned is not None:
        dc_map = dc if isinstance(dc, Mapping) else {}
        return _describe_grandfathered_plan_design(dc_map, cfg, assigned)
    if not isinstance(dc, Mapping) or not dc:
        return ReportPlanDesign(
            eligibility=NOT_RECORDED,
            auto_enrollment=NOT_RECORDED,
            escalation=NOT_RECORDED,
            match=_formula_not_recorded_with_cutoff(_hire_cutoff(cfg, {}, "match")),
            core=_formula_not_recorded_with_cutoff(_hire_cutoff(cfg, {}, "core")),
        )
    return ReportPlanDesign(
        eligibility=_eligibility(dc),
        auto_enrollment=_auto_enrollment(dc, cfg),
        escalation=_escalation(dc),
        match=_match(dc, cfg),
        core=_core(dc, cfg),
    )


_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _num(value: Any) -> float | None:
    """A recorded finite number, or None when absent, blank, or malformed."""
    if value is None or isinstance(value, bool) or value == "":
        return None
    if not isinstance(value, (int, float, str)):
        return None
    try:
        number = float(value)
    except (ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _whole_int(value: Any) -> int | None:
    """A recorded whole integer, rejecting booleans and non-integral floats."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    number = _num(value)
    return int(number) if number is not None and number.is_integer() else None


def _engine_int(value: Any) -> int | None:
    """The whole number the engine applies: truncated, as its export does with `int()`.

    Absent, blank and zero settings are 0; text that is not a whole number is None.
    """
    if not value:
        return 0
    if isinstance(value, (bool, int)):
        return int(value)
    if isinstance(value, float):
        return int(value) if math.isfinite(value) else None
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return None
    return None


def _mapping_list(value: Any) -> list[Band] | None:
    """Return a list of mappings, or None if not a list or any item is invalid."""
    if not isinstance(value, list) or not all(
        isinstance(item, Mapping) for item in value
    ):
        return None
    return value


def _non_empty_str(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _pct(fraction: float) -> str:
    """0.035 -> '3.5%'. For rates stored as fractions."""
    return f"{round(fraction * 100, 2):g}%"


def _pct_points(percent: float) -> str:
    """3.0 -> '3%'. For rates stored as whole percentages."""
    return f"{round(percent, 2):g}%"


def _plural(count: int, unit: str) -> str:
    return f"{count} {unit}" if count == 1 else f"{count} {unit}s"


def _bound_text(value: Any) -> str | None:
    number = _num(value)
    if number is None:
        return None
    return str(int(number)) if number.is_integer() else f"{number:g}"


def _range(low: Any, high: Any, unit: str) -> str | None:
    low_text = _bound_text(low)
    if low_text is None:
        return None
    if high is None:
        return f"{low_text}+ {unit}"
    high_text = _bound_text(high)
    return None if high_text is None else f"{low_text}–{high_text} {unit}"


# --------------------------------------------------------------------------
# Eligibility, auto-enrollment, escalation
# --------------------------------------------------------------------------
def _eligibility(dc: Config) -> str:
    raw = dc.get("eligibility_months")
    months = None if raw is None or raw == "" else _engine_int(raw)
    if months is None:
        return NOT_RECORDED
    if months == 0:
        return "Eligible to defer immediately on hire."
    return f"Eligible to defer after {_plural(months, 'month')} of service."


def _auto_settings(config: Config) -> Config:
    enrollment = config.get("enrollment")
    auto = (
        enrollment.get("auto_enrollment") if isinstance(enrollment, Mapping) else None
    )
    return auto if isinstance(auto, Mapping) else {}


def _auto_cutoff(dc: Config, auto: Config) -> str:
    """Hire-date cutoff as export resolves it; a blank dc_plan value removes it."""
    if "auto_enroll_hire_date_cutoff" in dc:
        cutoff = str(dc.get("auto_enroll_hire_date_cutoff") or "").strip()
    else:
        cutoff = str(auto.get("hire_date_cutoff") or "").strip()
    return cutoff or f"{ENGINE_AUTO_ENROLL_CUTOFF} (the engine default)"


def _auto_rate(dc: Config, auto: Config) -> str:
    percent = _num(dc.get("default_deferral_percent"))
    if percent is not None:
        return f" at {_pct_points(percent)} of pay"
    fraction = _num(auto.get("default_deferral_rate"))
    return f" at {_pct(fraction)} of pay" if fraction is not None else ""


def _auto_enrollment(dc: Config, config: Config) -> str:
    auto = _auto_settings(config)
    enabled = dc.get("auto_enroll", auto.get("enabled"))
    if enabled is None:
        return NOT_RECORDED
    if not enabled:
        return "No auto-enrollment; employees enroll themselves."
    raw_scope = dc.get("auto_enroll_scope") or auto.get("scope")
    scope = _SCOPES.get(str(raw_scope)) if raw_scope else ENGINE_AUTO_ENROLL_SCOPE
    if scope is None:
        return NOT_RECORDED
    cutoff = _auto_cutoff(dc, auto)
    rate = _auto_rate(dc, auto)
    if scope == "all_eligible_employees":
        return (
            f"Eligible employees hired on or after {cutoff} who are not yet "
            f"enrolled are auto-enrolled{rate} and may opt out."
        )
    return (
        f"In the first plan year, eligible employees hired on or after {cutoff} "
        f"who are not yet enrolled are auto-enrolled{rate}; after that, the "
        "same hire date applies, but only to employees hired or first eligible "
        "that year. Employees may opt out."
    )


def _escalation(dc: Config) -> str:
    enabled = dc.get("auto_escalation")
    if enabled is None:
        return NOT_RECORDED
    if not enabled:
        return "No automatic escalation."
    step = _num(dc.get("escalation_rate_percent"))
    cap = _num(dc.get("escalation_cap_percent"))
    rise = f"rise {_pct_points(step)} a year" if step is not None else "rise each year"
    limit = (
        f", up to {_pct_points(cap)} of pay"
        if cap is not None
        else " (cap not recorded)"
    )
    text = f"Deferrals {rise}{limit}"
    if step is None:
        text += "; the yearly increase is not recorded"
    if dc.get("escalation_mode") == "participant_elected":
        text = "Opt-in: participants who sign up " + text[len("Deferrals ") :]
    delay = _engine_int(dc.get("escalation_delay_years")) or 0
    if delay > 0:
        text += f", starting {_plural(delay, 'year')} after enrollment"
    return text + "."


# --------------------------------------------------------------------------
# Employer match
# --------------------------------------------------------------------------
def _deferral_tiers(tiers: list[Band]) -> str | None:
    """'100% of the first 3%, then 50% of the next 2% deferred'.

    Tiers reach the engine unconverted, so their rates are fractions. A tier
    missing a bound or rate is not stated at all.
    """
    parts = []
    for index, tier in enumerate(tiers):
        low, high = _num(tier.get("employee_min")), _num(tier.get("employee_max"))
        rate = _num(tier.get("match_rate"))
        if low is None or high is None or rate is None:
            return None
        word = "the first" if index == 0 else "the next"
        parts.append(f"{_pct(rate)} of {word} {_pct(high - low)}")
    return ", then ".join(parts) + " deferred" if parts else None


def _tiers_total_match(tiers: list[Band]) -> float:
    total = 0.0
    for tier in tiers:
        low = _num(tier.get("employee_min")) or 0.0
        high = _num(tier.get("employee_max")) or 0.0
        rate = _num(tier.get("match_rate")) or 0.0
        total += rate * (high - low)
    return total


def _deferral_match(dc: Config) -> str:
    tiers = _mapping_list(dc.get("match_tiers"))
    text = _deferral_tiers(tiers) if tiers else None
    if not tiers or text is None:
        return NOT_RECORDED
    raw_cap = dc.get("match_cap_percent")
    cap = _num(raw_cap)
    if raw_cap is not None and raw_cap != "" and cap is None:
        return NOT_RECORDED
    if cap is None:
        return f"{text}; the cap on the match is not recorded."
    return f"{text} (up to {_pct(min(_tiers_total_match(tiers), cap))} of pay)."


def _band_percents(band: Band) -> tuple[float, float] | None:
    """(match rate %, deferral limit %) as export converts service/points tiers.

    Mirrors ``_export_employer_match_vars``: a ``match_rate`` of 2 or less is a
    fraction (x100), otherwise a whole percent, falling back to ``rate``; a
    ``max_deferral_pct`` of 1 or less is a fraction. Absent values are not
    recorded rather than the export's fallbacks.
    """
    match_rate = _num(band.get("match_rate"))
    if match_rate is not None and match_rate <= 2:
        rate: float | None = match_rate * 100
    else:
        rate = _num(band.get("rate")) if "rate" in band else match_rate
    limit = _num(band.get("max_deferral_pct"))
    if rate is None or limit is None:
        return None
    return rate, (limit * 100 if limit <= 1 else limit)


def _banded_match(bands: list[Band] | None, low: str, high: str, unit: str) -> str:
    if not bands:
        return NOT_RECORDED
    parts = []
    for band in bands:
        percents = _band_percents(band)
        if percents is None:
            return NOT_RECORDED
        rate, limit = percents
        lo = band.get(low, band.get(f"min_{unit}"))
        hi = band.get(high, band.get(f"max_{unit}"))
        span = _range(lo, hi, unit)
        if span is None:
            return NOT_RECORDED
        parts.append(
            f"{span}: {_pct_points(rate)} of up to {_pct_points(limit)} deferred"
        )
    return "; ".join(parts) + "." if parts else NOT_RECORDED


def _tenure_graded_match(dc: Config) -> str:
    bands = _mapping_list(dc.get("tenure_graded_bands"))
    if not bands:
        return NOT_RECORDED
    parts = []
    for band in bands:
        # A band with no tiers is rejected at load run-wide and aborts the run
        # per design, so it is not a formula to state.
        tier_rows = _mapping_list(band.get("tiers"))
        tiers = _deferral_tiers(tier_rows) if tier_rows else None
        years = _range(band.get("min_years"), band.get("max_years"), "years")
        if tiers is None or years is None:
            return NOT_RECORDED
        parts.append(f"{years}: {tiers}")
    return "By years of service. " + "; ".join(parts) + "."


def _by(prefix: str, describe: Callable[[Config], str]) -> Callable[[Config], str]:
    def wrapped(dc: Config) -> str:
        text = describe(dc)
        return text if text == NOT_RECORDED else prefix + text

    return wrapped


_MATCH_MODES: dict[str, Callable[[Config], str]] = {
    "deferral_based": _deferral_match,
    "tenure_based": _by(
        "By years of service. ",
        lambda dc: _banded_match(
            _mapping_list(dc.get("tenure_match_tiers")),
            "min_years",
            "max_years",
            "years",
        ),
    ),
    # Only dc_plan.match_graded_schedule reaches the engine; a legacy
    # employer_match.graded_schedule is not exported, so it is not stated.
    "graded_by_service": _by(
        "By years of service. ",
        lambda dc: _banded_match(
            _mapping_list(dc.get("match_graded_schedule")),
            "service_years_min",
            "service_years_max",
            "years",
        ),
    ),
    "points_based": _by(
        "By points (age plus years of service). ",
        lambda dc: _banded_match(
            _mapping_list(dc.get("points_match_tiers")),
            "min_points",
            "max_points",
            "points",
        ),
    ),
    "tenure_graded": _tenure_graded_match,
}


def _match_formula(dc: Config) -> tuple[str, bool]:
    """Match formula sentence without hire-date cutoff or conditions.

    Returns ``(text, known_mode)``.
    """
    mode = str(dc.get("match_status") or "deferral_based")
    describe = _MATCH_MODES.get(mode)
    if describe is None:
        return f"{mode.replace('_', ' ').capitalize()} match.", False
    return describe(dc), True


def _match(dc: Config, config: Config) -> str:
    if dc.get("match_enabled") is False or _status_is_none(config, dc, "match"):
        return "No employer match."
    cutoff = _hire_cutoff(config, dc, "match")
    text, known_mode = _match_formula(dc)
    if not known_mode:
        return text + _hire_date_sentence(cutoff)
    if text == NOT_RECORDED:
        return _formula_not_recorded_with_cutoff(cutoff)
    return text + _hire_date_sentence(cutoff) + _conditions(dc, "match")


# --------------------------------------------------------------------------
# Employer core (nonelective)
# --------------------------------------------------------------------------
def _core_rate(band: Band) -> float | None:
    """Percent of pay as export converts core tiers.

    ``contribution_rate`` is a fraction; a bare ``rate`` is already a percent.
    """
    fraction = _num(band.get("contribution_rate"))
    if fraction is not None:
        return fraction * 100
    return _num(band.get("rate"))


def _core_bands(bands: list[Band] | None, low: str, high: str, unit: str) -> str:
    if not bands:
        return NOT_RECORDED
    parts = []
    for band in bands:
        rate = _core_rate(band)
        lo = band.get(low, band.get(f"min_{unit}"))
        hi = band.get(high, band.get(f"max_{unit}"))
        span = _range(lo, hi, unit)
        if rate is None or span is None:
            return NOT_RECORDED
        parts.append(f"{_pct_points(rate)} ({span})")
    return ", ".join(parts) if parts else NOT_RECORDED


_CORE_MODES: dict[str, Callable[[Config], str]] = {
    "graded_by_service": _by(
        "By years of service: ",
        lambda dc: _core_bands(
            _mapping_list(dc.get("core_graded_schedule")),
            "service_years_min",
            "service_years_max",
            "years",
        ),
    ),
    "points_based": _by(
        "By points (age plus years of service): ",
        lambda dc: _core_bands(
            _mapping_list(dc.get("core_points_schedule")),
            "min_points",
            "max_points",
            "points",
        ),
    ),
    "age_banded": _by(
        "By age: ",
        lambda dc: _core_bands(
            _mapping_list(dc.get("core_age_schedule")), "min_age", "max_age", "age"
        ),
    ),
}


def _core_formula(dc: Config, config: Config) -> str:
    """Core formula sentence without hire-date cutoff or conditions."""
    status = str(dc.get("core_status") or "flat")
    describe = _CORE_MODES.get(status)
    if describe is not None:
        base = describe(dc)
    else:
        rate = _num(dc.get("core_contribution_rate_percent"))
        base = NOT_RECORDED if rate is None else f"{_pct_points(rate)} of pay"
    if base == NOT_RECORDED:
        return NOT_RECORDED
    text = base.rstrip(".") + _integration(dc, config)
    return f"{text}, whether or not the employee defers."


def _core(dc: Config, config: Config) -> str:
    if dc.get("core_enabled") is False or _status_is_none(config, dc, "core"):
        return "No core contribution."
    cutoff = _hire_cutoff(config, dc, "core")
    formula = _core_formula(dc, config)
    if formula == NOT_RECORDED:
        return _formula_not_recorded_with_cutoff(cutoff)
    return formula + _hire_date_sentence(cutoff) + _conditions(dc, "core")


def _dc_integration_fields_valid(dc: Config) -> bool:
    enabled = dc.get("core_integration_enabled")
    if enabled is not None and not isinstance(enabled, bool):
        return False
    if "core_integration_disparity_rate_percent" in dc:
        if _num(dc.get("core_integration_disparity_rate_percent")) is None:
            return False
    elif dc.get("core_integration_disparity_rate") not in (None, ""):
        if _num(dc.get("core_integration_disparity_rate")) is None:
            return False
    level = dc.get("core_integration_level_value")
    return level is None or _num(level) is not None


def _integration_settings(dc: Config, config: Config) -> dict[str, Any]:
    """Integration in the engine's decimal shape, or {} when not recorded."""
    if "core_integration_enabled" in dc:
        has_rate = (
            "core_integration_disparity_rate_percent" in dc
            or "core_integration_disparity_rate" in dc
        )
        try:
            settings = normalize_dc_plan_integration(dc)
        except (TypeError, ValueError):
            # Unreadable fields: integration is still on, so say what is missing.
            return {"enabled": bool(dc.get("core_integration_enabled"))}
        if not has_rate:
            settings["disparity_rate"] = None
        return settings
    section = config.get("employer_core_contribution")
    raw = section.get("integration") if isinstance(section, Mapping) else None
    if not isinstance(raw, Mapping):
        return {}
    return {
        "enabled": raw.get("enabled"),
        "level_mode": raw.get("level_mode"),
        "level_value": raw.get("level_value"),
        "disparity_rate": _num(raw.get("disparity_rate")),
    }


def _format_integration_suffix(
    level_mode: Any, level_value: float | None, disparity_rate: float | None
) -> str:
    """Social Security integration suffix from normalized decimal settings."""
    level = "the Social Security wage base"
    if level_mode in ("percent_of_ss_wage_base", "fixed_dollar", "explicit"):
        if level_value is None:
            level = "an integration level that is not recorded"
        elif level_mode == "percent_of_ss_wage_base":
            level = f"{_pct_points(level_value)} of the Social Security wage base"
        else:
            level = f"${level_value:,.0f}"
    if disparity_rate is None:
        return f", plus an extra contribution on pay above {level} (rate not recorded)"
    return f", plus {_pct(disparity_rate)} of pay above {level}"


def _integration(dc: Config, config: Config) -> str:
    """Social Security integration suffix, or '' when integration is off."""
    settings = _integration_settings(dc, config)
    if not settings.get("enabled"):
        return ""
    return _format_integration_suffix(
        settings.get("level_mode"),
        _num(settings.get("level_value")),
        settings.get("disparity_rate"),
    )


def _hire_date_sentence(cutoff: str | None) -> str:
    """' Applies only to employees hired on or after 2013-01-01.' or ''."""
    if not cutoff:
        return ""
    return f" Applies only to employees hired on or after {cutoff}."


def _formula_not_recorded_with_cutoff(cutoff: str | None) -> str:
    if not cutoff:
        return NOT_RECORDED
    return (
        f"Applies only to employees hired on or after {cutoff} "
        "(formula not recorded)."
    )


_HIRE_CUTOFFS: dict[str, tuple[str, Callable[[Any, Any], str | None]]] = {
    "match": ("employer_match", validate_match_hired_on_or_after),
    "core": ("employer_core_contribution", validate_core_hired_on_or_after),
}


_ENGINE_STATUS_KEYS = {
    "match": ("employer_match", "employer_match_status"),
    "core": ("employer_core_contribution", "status"),
}


def _status_is_none(config: Config, dc: Config, kind: str) -> bool:
    """Whether the run-wide status is `none`; `dc_plan` wins over the engine section."""
    status = dc.get(f"{kind}_status")
    if status is None:
        section_key, status_key = _ENGINE_STATUS_KEYS[kind]
        section = config.get(section_key)
        status = section.get(status_key) if isinstance(section, Mapping) else None
    return status == "none"


def _hire_cutoff(config: Config, dc: Config, kind: str) -> str | None:
    """The hire-date limit to state, or None when unset, unreadable or switched off.

    A config that sets no `dc_plan` switch for the contribution can still turn it
    off in the engine section, and a malformed date must not stop the report.
    """
    section_key, resolve = _HIRE_CUTOFFS[kind]
    section = config.get(section_key)
    # Besides a `none` status, the engine sections add an off switch only for core.
    off_in_engine = (
        kind == "core"
        and isinstance(section, Mapping)
        and section.get("enabled") is False
    )
    if (dc.get("core_enabled") is None and off_in_engine) or _status_is_none(
        config, dc, kind
    ):
        return None
    try:
        return resolve(section, dc or None)
    except ValueError:
        return None


def _conditions(dc: Config, prefix: str) -> str:
    """' Requires 1,000 hours and employment on the last day of the year.'"""
    needs = []
    hours = _engine_int(dc.get(f"{prefix}_min_hours_annual")) or 0
    if hours > 0:
        needs.append(f"{hours:,} hours in the year")
    tenure = _engine_int(dc.get(f"{prefix}_min_tenure_years")) or 0
    if tenure > 0:
        needs.append(f"{_plural(tenure, 'year')} of service")
    if dc.get(f"{prefix}_require_year_end_active"):
        needs.append("employment on the last day of the year")
    if not needs:
        return ""
    return " Requires " + " and ".join(needs) + "."


# --------------------------------------------------------------------------
# Multi-design (grandfathered) plan assignment descriptions (#1430)
# --------------------------------------------------------------------------
PlanDesignIssue = tuple[str, str]


@dataclass(frozen=True)
class _CoreInheritanceContext:
    inherited_core: dict[str, Any]
    core_family: str
    integration: dict[str, Any]
    integration_malformed: bool
    bad_schedules: frozenset[str]


def _iso_cutoff(value: Any) -> str | None:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, str):
        text = value.strip()
        if _ISO_DATE.fullmatch(text):
            try:
                return date.fromisoformat(text).isoformat()
            except ValueError:
                return None
    return None


def _parse_assignment_rules(
    raw_rules: Any, issues: list[PlanDesignIssue]
) -> list[tuple[str, str]]:
    if raw_rules is None:
        return []
    if not isinstance(raw_rules, list):
        issues.append(
            (
                "evidence.configuration.effective.plan_design_assignment.rules",
                "plan_design_assignment.rules must be a list",
            )
        )
        return []
    rules: list[tuple[str, str]] = []
    for index, item in enumerate(raw_rules):
        base = f"evidence.configuration.effective.plan_design_assignment.rules[{index}]"
        if not isinstance(item, Mapping):
            issues.append((base, "assignment rule must be a mapping"))
            continue
        cutoff = _iso_cutoff(item.get("cutoff"))
        design_id = _non_empty_str(item.get("plan_design_id"))
        if cutoff is None:
            issues.append(
                (f"{base}.cutoff", "assignment rule cutoff is not a valid ISO date")
            )
        if design_id is None:
            issues.append(
                (f"{base}.plan_design_id", "assignment rule plan_design_id is invalid")
            )
        if cutoff is not None and design_id is not None:
            rules.append((cutoff, design_id))
    return rules


def _validate_assignment(
    config: Config,
) -> tuple[str | None, list[tuple[str, str]], list[PlanDesignIssue]]:
    if (
        "plan_design_assignment" not in config
        or config.get("plan_design_assignment") is None
    ):
        return None, [], []
    assignment = config.get("plan_design_assignment")
    if not isinstance(assignment, Mapping):
        return (
            None,
            [],
            [
                (
                    "evidence.configuration.effective.plan_design_assignment",
                    "plan_design_assignment must be a mapping",
                )
            ],
        )
    issues: list[PlanDesignIssue] = []
    default_id = _non_empty_str(assignment.get("default_plan_design_id"))
    if default_id is None:
        issues.append(
            (
                "evidence.configuration.effective.plan_design_assignment.default_plan_design_id",
                "default_plan_design_id must be a non-empty string",
            )
        )
    rules = _parse_assignment_rules(assignment.get("rules"), issues)
    return default_id, rules, issues


def _single_design_cohort(
    config: Config, default_id: str | None, params: Any
) -> list[tuple[str, str]] | None:
    single_id = default_id or _non_empty_str(config.get("plan_design_id")) or "default"
    if not isinstance(params, Mapping):
        return [(single_id, "All employees")]
    if single_id in params or len(params) > 0 or default_id is not None:
        return [(single_id, "All employees")]
    return None


def _cohorts_and_assignment_issues(
    config: Config,
) -> tuple[list[tuple[str, str]] | None, list[PlanDesignIssue]]:
    default_id, rules, issues = _validate_assignment(config)
    has_params = (
        "plan_design_parameters" in config
        and config.get("plan_design_parameters") is not None
    )
    params = config.get("plan_design_parameters")
    if has_params and not isinstance(params, Mapping):
        issues.append(
            (
                "evidence.configuration.effective.plan_design_parameters",
                "plan_design_parameters must be a mapping",
            )
        )
    if (
        default_id is not None
        and rules
        and len({default_id, *(d for _, d in rules)}) > 1
    ):
        return _format_rule_cohorts(default_id, rules), issues
    if has_params:
        return _single_design_cohort(config, default_id, params), issues
    return None, issues


def _format_rule_cohorts(
    default_id: str, rules: list[tuple[str, str]]
) -> list[tuple[str, str]]:
    """Turn ordered hire-date rules into plain-language cohort labels."""
    descending = all(rules[i][0] < rules[i - 1][0] for i in range(1, len(rules)))
    if descending:
        cohorts: list[tuple[str, str]] = [(default_id, f"Hired before {rules[-1][0]}")]
        for idx in range(len(rules) - 1, 0, -1):
            cohorts.append(
                (
                    rules[idx][1],
                    f"Hired {rules[idx][0]} to before {rules[idx - 1][0]}",
                )
            )
        cohorts.append((rules[0][1], f"Hired on or after {rules[0][0]}"))
        return cohorts

    earliest: str | None = None
    cohorts = []
    for cutoff, design_id in rules:
        if earliest is None:
            cohorts.append((design_id, f"Hired on or after {cutoff}"))
            earliest = cutoff
        elif cutoff < earliest:
            cohorts.append((design_id, f"Hired {cutoff} to before {earliest}"))
            earliest = cutoff
        else:
            cohorts.append(
                (design_id, f"Hired on or after {cutoff} (shadowed by earlier rule)")
            )
    cohorts.append((default_id, f"Hired before {earliest}"))
    return cohorts


def _engine_core_disabled(config: Config) -> bool:
    section = config.get("employer_core_contribution")
    return isinstance(section, Mapping) and section.get("enabled") is False


def _inherited_design_match_family(config: Config) -> str:
    section = config.get("employer_match")
    raw = section.get("employer_match_status") if isinstance(section, Mapping) else None
    if not isinstance(raw, str) or not raw or raw == "none":
        return "deferral_based"
    return "tenure_graded" if raw == "tenure_based" else raw


def _design_service_match_bands(bands: list[Band] | None, unit: str) -> str:
    if not bands:
        return NOT_RECORDED
    parts = []
    for band in bands:
        rate = _num(band.get("match_rate"))
        limit = _num(band.get("max_deferral_pct"))
        span = _range(band.get("min_value"), band.get("max_value"), unit)
        if rate is None or limit is None or span is None:
            return NOT_RECORDED
        parts.append(f"{span}: {_pct(rate)} of up to {_pct(limit)} deferred")
    return "; ".join(parts) + "." if parts else NOT_RECORDED


def _design_deferral_match(match: Config) -> str:
    tiers = _mapping_list(match.get("tiers"))
    text = _deferral_tiers(tiers) if tiers else None
    if not tiers or text is None:
        return NOT_RECORDED
    raw_cap = match.get("cap_percent")
    cap = _num(raw_cap)
    if raw_cap is not None and raw_cap != "" and cap is None:
        return NOT_RECORDED
    if cap is None:
        return f"{text}."
    return f"{text} (up to {_pct(min(_tiers_total_match(tiers), cap))} of pay)."


def _describe_design_match(match: Config, config: Config) -> tuple[str, bool, bool]:
    """Return ``(description, is_none, is_malformed)`` for one design's match block."""
    raw_family = match.get("family")
    if raw_family is not None and _non_empty_str(raw_family) is None:
        return NOT_RECORDED, False, True
    resolved_family = _non_empty_str(raw_family) or _inherited_design_match_family(
        config
    )
    family = "tenure_graded" if resolved_family == "tenure_based" else resolved_family
    if family == "none":
        return "No match.", True, False
    if family == "deferral_based":
        text = _design_deferral_match(match)
        return text, False, text == NOT_RECORDED
    if family == "graded_by_service":
        body = _design_service_match_bands(
            _mapping_list(match.get("graded_schedule")), "years"
        )
        return (
            (body if body == NOT_RECORDED else f"By years of service. {body}"),
            False,
            body == NOT_RECORDED,
        )
    if family == "points_based":
        body = _design_service_match_bands(
            _mapping_list(match.get("points_tiers")), "points"
        )
        return (
            (
                body
                if body == NOT_RECORDED
                else f"By points (age plus years of service). {body}"
            ),
            False,
            body == NOT_RECORDED,
        )
    if family == "tenure_graded":
        text = _tenure_graded_match(match)
        return text, False, text == NOT_RECORDED
    return f"{family.replace('_', ' ').capitalize()} match.", False, False


def _valid_inherited_schedule(raw: Any) -> bool:
    rows = _mapping_list(raw)
    if rows is None:
        return False
    return all(
        row.get("contribution_rate") is None
        or _num(row.get("contribution_rate")) is not None
        for row in rows
    )


def _clean_engine_integration(raw: Any) -> tuple[dict[str, Any], bool]:
    if raw is None:
        return {}, False
    if not isinstance(raw, Mapping):
        return {}, True
    enabled = raw.get("enabled")
    mode = raw.get("level_mode")
    level = raw.get("level_value")
    disparity = raw.get("disparity_rate")
    invalid = (
        (enabled is not None and not isinstance(enabled, bool))
        or (mode is not None and not isinstance(mode, str))
        or (level is not None and _num(level) is None)
        or (disparity is not None and _num(disparity) is None)
    )
    if invalid:
        return {}, True
    cleaned = dict(raw)
    if cleaned.get("disparity_rate") is None:
        cleaned.pop("disparity_rate", None)
    return cleaned, False


def _inherited_core_from_dc(dc: Config) -> tuple[dict[str, Any], bool]:
    dc_dict = dict(dc)
    if (
        "core_contribution_rate_percent" in dc_dict
        and _num(dc_dict.get("core_contribution_rate_percent")) is None
    ):
        dc_dict.pop("core_contribution_rate_percent", None)
    if _dc_integration_fields_valid(dc_dict):
        return core_integration_config({}, dc_dict) or {}, False
    return (
        {
            "status": dc_dict.get("core_status", "flat"),
            "graded_schedule": dc_dict.get("core_graded_schedule", []),
            "points_schedule": dc_dict.get("core_points_schedule", []),
            "age_schedule": dc_dict.get("core_age_schedule", []),
            "points_min_service_years": dc_dict.get("core_points_min_service_years"),
            "points_pre_service_rate": dc_dict.get("core_points_pre_service_rate"),
            "integration": {},
        },
        True,
    )


def _core_inheritance_context(dc: Config, config: Config) -> _CoreInheritanceContext:
    """Build a loader-compatible inherited core source without crashing on bad shapes."""
    if "core_integration_enabled" in dc:
        inherited, integration_malformed = _inherited_core_from_dc(dc)
    else:
        raw_core = config.get("employer_core_contribution")
        core_dict = dict(raw_core) if isinstance(raw_core, Mapping) else {}
        clean_integ, integration_malformed = _clean_engine_integration(
            core_dict.get("integration")
        )
        if "integration" in core_dict:
            core_dict["integration"] = clean_integ
        inherited = dict(core_integration_config(core_dict, None) or core_dict)

    bad_schedules: set[str] = set()
    for field in ("graded_schedule", "points_schedule", "age_schedule"):
        if inherited.get(field) is not None and not _valid_inherited_schedule(
            inherited[field]
        ):
            bad_schedules.add(field)
            inherited.pop(field, None)
    raw_status = _non_empty_str(inherited.get("status"))
    core_family = "flat" if not raw_status or raw_status == "none" else raw_status
    integ = inherited.get("integration")
    return _CoreInheritanceContext(
        inherited_core=inherited,
        core_family=core_family,
        integration=dict(integ) if isinstance(integ, Mapping) else {},
        integration_malformed=integration_malformed,
        bad_schedules=frozenset(bad_schedules),
    )


def _design_core_fields_valid(core: Config) -> bool:
    enabled = core.get("integration_enabled")
    if enabled is not None and not isinstance(enabled, bool):
        return False
    mode = core.get("integration_level_mode")
    if mode is not None and not isinstance(mode, str):
        return False
    level = core.get("integration_level_value")
    if level is not None and _num(level) is None:
        return False
    disparity = core.get("integration_disparity_rate")
    if disparity is not None and _num(disparity) is None:
        return False
    min_years = core.get("points_min_service_years")
    if min_years is not None:
        whole = _whole_int(min_years)
        if whole is None or whole < 1:
            return False
    pre_rate = core.get("points_pre_service_rate")
    return pre_rate is None or _num(pre_rate) is not None


def _design_core_bands(
    bands: list[Band] | None,
    low: str,
    high: str,
    unit: str,
    *,
    rate_is_fraction: bool,
) -> str:
    if not bands:
        return NOT_RECORDED
    parts = []
    for band in bands:
        rate = _num(band.get("rate"))
        span = _range(band.get(low), band.get(high), unit)
        if rate is None or span is None:
            return NOT_RECORDED
        shown = _pct(rate) if rate_is_fraction else _pct_points(rate)
        parts.append(f"{shown} ({span})")
    return ", ".join(parts) if parts else NOT_RECORDED


def _design_points_core(core: Config) -> str:
    body = _design_core_bands(
        _mapping_list(core.get("points_schedule")),
        "min_points",
        "max_points",
        "points",
        rate_is_fraction=False,
    )
    if body == NOT_RECORDED:
        return NOT_RECORDED
    raw_years = core.get("points_min_service_years")
    raw_pre = core.get("points_pre_service_rate")
    if raw_years is None and raw_pre is None:
        return f"By points (age plus years of service): {body}"
    min_years = _whole_int(raw_years)
    pre_rate = _num(raw_pre)
    if min_years is None or min_years < 1 or pre_rate is None:
        return NOT_RECORDED
    prefix = (
        f"{_pct_points(pre_rate)} until {_plural(min_years, 'year')} of service, then "
    )
    return f"By points (age plus years of service): {prefix}{body}"


def _design_core_base(core: Config, family: str) -> str:
    if family == "flat":
        rate = _num(core.get("contribution_rate"))
        return NOT_RECORDED if rate is None else f"{_pct(rate)} of pay"
    if family == "graded_by_service":
        body = _design_core_bands(
            _mapping_list(core.get("graded_schedule")),
            "min_years",
            "max_years",
            "years",
            rate_is_fraction=True,
        )
        return body if body == NOT_RECORDED else f"By years of service: {body}"
    if family == "age_banded":
        body = _design_core_bands(
            _mapping_list(core.get("age_schedule")),
            "min_age",
            "max_age",
            "age",
            rate_is_fraction=False,
        )
        return body if body == NOT_RECORDED else f"By age: {body}"
    if family == "points_based":
        return _design_points_core(core)
    return f"{family.replace('_', ' ').capitalize()} core"


def _design_core_integration(resolved_core: Config) -> str:
    if resolved_core.get("integration_enabled") is not True:
        return ""
    return _format_integration_suffix(
        resolved_core.get("integration_level_mode"),
        _num(resolved_core.get("integration_level_value")),
        _num(resolved_core.get("integration_disparity_rate")),
    )


_CORE_SCHEDULE_KEYS = {
    "graded_by_service": "graded_schedule",
    "points_based": "points_schedule",
    "age_banded": "age_schedule",
}
_PARAMS_PATH = "evidence.configuration.effective.plan_design_parameters"


def _describe_design_core(
    core: Config, dc: Config, config: Config
) -> tuple[str, bool, bool]:
    """Return ``(description, is_none, is_malformed)`` for one resolved design core."""
    raw_family = core.get("family")
    if raw_family is not None and _non_empty_str(raw_family) is None:
        return NOT_RECORDED, False, True
    if raw_family == "none":
        return "No core contribution.", True, False
    if not _design_core_fields_valid(core):
        return NOT_RECORDED, False, True

    ctx = _core_inheritance_context(dc, config)
    resolved = dict(core)
    resolve_design_core_payload(
        resolved, ctx.core_family, ctx.inherited_core, ctx.integration
    )
    family = str(resolved["family"])
    if family == "none":
        return "No core contribution.", True, False
    schedule_key = _CORE_SCHEDULE_KEYS.get(family)
    if (
        schedule_key is not None
        and not core.get(schedule_key)
        and schedule_key in ctx.bad_schedules
    ) or (ctx.integration_malformed and core.get("integration_enabled") is not False):
        return NOT_RECORDED, False, True

    base = _design_core_base(resolved, family)
    if base == NOT_RECORDED:
        return NOT_RECORDED, False, True
    suffix = _design_core_integration(resolved)
    return (
        f"{base.rstrip('.')}{suffix}, whether or not the employee defers.",
        False,
        False,
    )


def _run_wide_off(config: Config, dc: Config) -> tuple[bool, bool]:
    match_off = dc.get("match_enabled") is False or _status_is_none(config, dc, "match")
    core_off = (
        dc.get("core_enabled") is False
        or _status_is_none(config, dc, "core")
        or (dc.get("core_enabled") is None and _engine_core_disabled(config))
    )
    return match_off, core_off


def _design_params_entry(
    design_id: str, params: Any, has_params: bool, issues: list[PlanDesignIssue]
) -> tuple[Mapping[str, Any], bool]:
    """Return ``(design_map, missing_or_invalid)`` for one assigned design id."""
    if not has_params:
        return {}, False
    if not isinstance(params, Mapping):
        return {}, True
    if design_id not in params:
        issues.append(
            (
                f"{_PARAMS_PATH}.{design_id}",
                f"assigned plan design '{design_id}' is missing from plan_design_parameters",
            )
        )
        return {}, True
    entry = params[design_id]
    if not isinstance(entry, Mapping):
        issues.append(
            (
                f"{_PARAMS_PATH}.{design_id}",
                f"plan design '{design_id}' parameters must be a mapping",
            )
        )
        return {}, True
    return entry, False


def _describe_design_benefit(
    block: Any,
    *,
    kind: str,
    design_id: str,
    off: bool,
    missing_design: bool,
    dc: Config,
    config: Config,
    issues: list[PlanDesignIssue],
) -> tuple[str, bool]:
    if off:
        label = (
            "No match (off for everyone)."
            if kind == "match"
            else "No core contribution (off for everyone)."
        )
        return label, True
    if missing_design:
        return NOT_RECORDED, False
    if block is None:
        if not dc:
            return NOT_RECORDED, False
        text = _match_formula(dc)[0] if kind == "match" else _core_formula(dc, config)
        return text, False
    path = f"{_PARAMS_PATH}.{design_id}.{kind}"
    if not isinstance(block, Mapping):
        issues.append((path, f"plan design {kind} parameters must be a mapping"))
        return NOT_RECORDED, False
    text, is_none, malformed = (
        _describe_design_match(block, config)
        if kind == "match"
        else _describe_design_core(block, dc, config)
    )
    if malformed:
        issues.append((path, f"plan design {kind} parameters are malformed"))
    return text, is_none


def _describe_one_assigned_design(
    design_id: str,
    cohort: str,
    params: Any,
    has_params: bool,
    dc: Config,
    config: Config,
    *,
    match_off: bool,
    core_off: bool,
    issues: list[PlanDesignIssue],
) -> AssignedDesignDescription:
    design_map, missing = _design_params_entry(design_id, params, has_params, issues)
    match_text, match_none = _describe_design_benefit(
        design_map.get("match"),
        kind="match",
        design_id=design_id,
        off=match_off,
        missing_design=missing,
        dc=dc,
        config=config,
        issues=issues,
    )
    core_text, core_none = _describe_design_benefit(
        design_map.get("employer_core"),
        kind="employer_core",
        design_id=design_id,
        off=core_off,
        missing_design=missing,
        dc=dc,
        config=config,
        issues=issues,
    )
    return AssignedDesignDescription(
        plan_design_id=design_id,
        cohort=cohort,
        match=match_text,
        core=core_text,
        match_is_none=match_none,
        core_is_none=core_none,
    )


def describe_assigned_designs_with_issues(
    config: Config | None,
) -> tuple[list[AssignedDesignDescription] | None, list[PlanDesignIssue]]:
    """Describe assigned designs and collect any malformed config issues.

    Returns ``(None, issues)`` for single-design configs without
    ``plan_design_parameters`` so their reports stay unchanged.
    """
    cfg = config if isinstance(config, Mapping) else {}
    cohorts, issues = _cohorts_and_assignment_issues(cfg)
    if cohorts is None:
        return None, issues
    dc = cfg.get("dc_plan")
    dc_map = dc if isinstance(dc, Mapping) else {}
    has_params = (
        "plan_design_parameters" in cfg
        and cfg.get("plan_design_parameters") is not None
    )
    params = cfg.get("plan_design_parameters")
    match_off, core_off = _run_wide_off(cfg, dc_map)
    descriptions = [
        _describe_one_assigned_design(
            design_id,
            cohort,
            params,
            has_params,
            dc_map,
            cfg,
            match_off=match_off,
            core_off=core_off,
            issues=issues,
        )
        for design_id, cohort in cohorts
    ]
    return descriptions, issues


def describe_assigned_designs(
    config: Config | None,
) -> list[AssignedDesignDescription] | None:
    """Describe each assigned design for multi-design or parameterized runs.

    Returns ``None`` for single-design configs without ``plan_design_parameters``
    so their reports stay unchanged.
    """
    descriptions, _ = describe_assigned_designs_with_issues(config)
    return descriptions


def _format_assigned_summary(
    assigned: list[AssignedDesignDescription],
    *,
    kind: str,
    off: bool,
    dc: Config,
    config: Config,
) -> str:
    if off:
        return "No employer match." if kind == "match" else "No core contribution."
    text_attr = "match" if kind == "match" else "core"
    none_attr = "match_is_none" if kind == "match" else "core_is_none"
    summary = (
        getattr(assigned[0], text_attr)
        if len(assigned) == 1
        else " ".join(
            f"{d.cohort} ({d.plan_design_id}): {getattr(d, text_attr)}"
            for d in assigned
        )
    )
    if not all(
        getattr(d, none_attr) or getattr(d, text_attr) == NOT_RECORDED for d in assigned
    ):
        summary += _hire_date_sentence(_hire_cutoff(config, dc, kind)) + _conditions(
            dc, kind
        )
    return summary


def _describe_grandfathered_plan_design(
    dc: Config, config: Config, assigned: list[AssignedDesignDescription]
) -> ReportPlanDesign:
    match_off, core_off = _run_wide_off(config, dc)
    return ReportPlanDesign(
        eligibility=_eligibility(dc) if dc else NOT_RECORDED,
        auto_enrollment=_auto_enrollment(dc, config) if dc else NOT_RECORDED,
        escalation=_escalation(dc) if dc else NOT_RECORDED,
        match=_format_assigned_summary(
            assigned, kind="match", off=match_off, dc=dc, config=config
        ),
        core=_format_assigned_summary(
            assigned, kind="core", off=core_off, dc=dc, config=config
        ),
    )


# --------------------------------------------------------------------------
# Concise presentation labels for executive slides
# --------------------------------------------------------------------------
def _short_eligibility_months(dc: Config) -> str | None:
    raw = dc.get("eligibility_months")
    months = None if raw is None or raw == "" else _engine_int(raw)
    if months is None:
        return None
    return "Immediate" if months == 0 else _plural(months, "month")


def _short_contribution_eligibility(dc: Config, prefix: str) -> str | None:
    if not dc:
        return None
    parts: list[str] = []
    tenure = _engine_int(dc.get(f"{prefix}_min_tenure_years")) or 0
    hours = _engine_int(dc.get(f"{prefix}_min_hours_annual")) or 0
    if tenure > 0:
        parts.append(_plural(tenure, "year"))
    if hours > 0:
        parts.append(f"{hours:,} hours")
    base = " & ".join(parts) if parts else "Immediate"
    if dc.get(f"{prefix}_require_year_end_active"):
        suffix = "last day rule"
        return f"{base} ({suffix})" if parts else "Last day of year"
    return base


def _short_ae(dc: Config, config: Config) -> tuple[str | None, str | None]:
    auto = _auto_settings(config)
    enabled = dc.get("auto_enroll", auto.get("enabled"))
    if enabled is None:
        return None, None
    if not enabled:
        return "Not Enabled", "Not Enabled"
    raw_scope = dc.get("auto_enroll_scope") or auto.get("scope")
    scope = _SCOPES.get(str(raw_scope)) if raw_scope else ENGINE_AUTO_ENROLL_SCOPE
    ae_type = "New Hires" if scope == "new_hires_only" else "All Eligible"
    percent = _num(dc.get("default_deferral_percent"))
    if percent is not None:
        rate: str | None = _pct_points(percent)
    else:
        fraction = _num(auto.get("default_deferral_rate"))
        rate = _pct(fraction) if fraction is not None else None
    return ae_type, rate


def _short_escalation(dc: Config) -> str | None:
    enabled = dc.get("auto_escalation")
    if enabled is None:
        return None
    if not enabled:
        return "Not Enabled"
    cap = _num(dc.get("escalation_cap_percent"))
    step = _num(dc.get("escalation_rate_percent"))
    if cap is not None and step is not None:
        return f"{_pct_points(cap)} (+{_pct_points(step)}/yr)"
    if cap is not None:
        return _pct_points(cap)
    return "Enabled"


def _match_threshold_pct(dc: Config, config: Config) -> float | None:
    if dc.get("match_enabled") is False or _status_is_none(config, dc, "match"):
        return None
    mode = str(dc.get("match_status") or "deferral_based")
    if mode == "deferral_based":
        tiers = _mapping_list(dc.get("match_tiers")) or []
        highs = [_num(t.get("employee_max")) for t in tiers]
        valid = [h for h in highs if h is not None and h > 0]
        return round(max(valid) * 100.0, 2) if valid else None
    key_map = {
        "tenure_based": "tenure_match_tiers",
        "graded_by_service": "match_graded_schedule",
        "points_based": "points_match_tiers",
    }
    bands = _mapping_list(dc.get(key_map.get(mode, ""))) or []
    limits = []
    for band in bands:
        parsed = _band_percents(band)
        if parsed is not None:
            limits.append(parsed[1])
    return round(max(limits), 2) if limits else None


def _short_match(dc: Config, config: Config) -> str | None:
    if not dc:
        return None
    if dc.get("match_enabled") is False or _status_is_none(config, dc, "match"):
        return "None"
    mode = str(dc.get("match_status") or "deferral_based")
    if mode == "deferral_based":
        tiers = _mapping_list(dc.get("match_tiers"))
        if tiers and len(tiers) == 1:
            low = _num(tiers[0].get("employee_min"))
            high = _num(tiers[0].get("employee_max"))
            rate = _num(tiers[0].get("match_rate"))
            if low == 0 and high is not None and rate is not None:
                return f"{_pct(rate)} up to {_pct(high)}"
        text = _deferral_tiers(tiers) if tiers else None
        return text or None
    formula, known = _match_formula(dc)
    if not known or formula == NOT_RECORDED:
        return None
    return formula.replace("; ", "\n").rstrip(".")


def _short_core_bands(
    bands: list[Band] | None, low: str, high: str, unit: str, heading: str
) -> str | None:
    if not bands:
        return None
    lines = [heading]
    for band in bands:
        rate = _core_rate(band)
        span = _range(
            band.get(low, band.get(f"min_{unit}")),
            band.get(high, band.get(f"max_{unit}")),
            unit,
        )
        if rate is None or span is None:
            return None
        lines.append(f"{span}: {_pct_points(rate)}")
    return "\n".join(lines)


def _short_core(dc: Config, config: Config) -> str | None:
    if not dc:
        return None
    if dc.get("core_enabled") is False or _status_is_none(config, dc, "core"):
        return "None"
    status = str(dc.get("core_status") or "flat")
    if status == "flat":
        rate = _num(dc.get("core_contribution_rate_percent"))
        return f"{_pct_points(rate)} NEC" if rate is not None else None
    if status == "graded_by_service":
        return _short_core_bands(
            _mapping_list(dc.get("core_graded_schedule")),
            "service_years_min",
            "service_years_max",
            "years",
            "By Years of Service:",
        )
    if status == "points_based":
        return _short_core_bands(
            _mapping_list(dc.get("core_points_schedule")),
            "min_points",
            "max_points",
            "points",
            "Age + Years of Service:",
        )
    if status == "age_banded":
        return _short_core_bands(
            _mapping_list(dc.get("core_age_schedule")),
            "min_age",
            "max_age",
            "age",
            "By Age:",
        )
    return None


def describe_plan_design_summary(
    config: Config | None,
) -> ReportPlanDesignSummary | None:
    """Concise structured plan design summary for executive presentation slides."""
    cfg = config or {}
    dc = cfg.get("dc_plan")
    if not isinstance(dc, Mapping) or not dc:
        return None
    ae_type, ae_default = _short_ae(dc, cfg)
    summary = ReportPlanDesignSummary(
        ae_type=ae_type,
        ae_default_rate=ae_default,
        aip_cap_rate=_short_escalation(dc),
        match_short=_short_match(dc, cfg),
        core_short=_short_core(dc, cfg),
        participation_eligibility=_short_eligibility_months(dc),
        match_eligibility=_short_contribution_eligibility(dc, "match"),
        core_eligibility=_short_contribution_eligibility(dc, "core"),
        match_threshold_pct=_match_threshold_pct(dc, cfg),
    )
    if all(v is None for v in summary.model_dump().values()):
        return None
    return summary
