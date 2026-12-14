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
from datetime import date
from typing import Any

from planalign_api.models.report import ReportPlanDesign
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


def _num(value: Any) -> float | None:
    """A recorded number, or None when the setting is absent or blank."""
    if value is None or isinstance(value, bool) or value == "":
        return None
    return float(value)


def _pct(fraction: float) -> str:
    """0.035 -> '3.5%'. For rates stored as fractions."""
    return f"{round(fraction * 100, 2):g}%"


def _pct_points(percent: float) -> str:
    """3.0 -> '3%'. For rates stored as whole percentages."""
    return f"{round(percent, 2):g}%"


def _plural(count: int, unit: str) -> str:
    return f"{count} {unit}" if count == 1 else f"{count} {unit}s"


def _range(low: Any, high: Any, unit: str) -> str:
    if high is None:
        return f"{low}+ {unit}"
    return f"{low}–{high} {unit}"


# --------------------------------------------------------------------------
# Eligibility, auto-enrollment, escalation
# --------------------------------------------------------------------------
def _eligibility(dc: Config) -> str:
    months = dc.get("eligibility_months")
    if months is None:
        return NOT_RECORDED
    if int(months) == 0:
        return "Eligible to defer immediately on hire."
    return f"Eligible to defer after {_plural(int(months), 'month')} of service."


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
        f"who are not yet enrolled are auto-enrolled{rate}; after that, only "
        "each year's new hires are. Employees may opt out."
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
    delay = int(dc.get("escalation_delay_years") or 0)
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
    return ", then ".join(parts) + " deferred"


def _deferral_match(dc: Config) -> str:
    tiers = list(dc.get("match_tiers") or [])
    text = _deferral_tiers(tiers) if tiers else None
    if text is None:
        return NOT_RECORDED
    cap = _num(dc.get("match_cap_percent"))
    if cap is None:
        return f"{text}; the cap on the match is not recorded."
    total = sum(
        float(t["match_rate"]) * (float(t["employee_max"]) - float(t["employee_min"]))
        for t in tiers
    )
    return f"{text} (up to {_pct(min(total, cap))} of pay)."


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


def _banded_match(bands: list[Band], low: str, high: str, unit: str) -> str:
    parts = []
    for band in bands:
        percents = _band_percents(band)
        if percents is None:
            return NOT_RECORDED
        rate, limit = percents
        lo = band.get(low, band.get(f"min_{unit}"))
        hi = band.get(high, band.get(f"max_{unit}"))
        parts.append(
            f"{_range(lo, hi, unit)}: {_pct_points(rate)} "
            f"of up to {_pct_points(limit)} deferred"
        )
    return "; ".join(parts) + "." if parts else NOT_RECORDED


def _tenure_graded_match(dc: Config) -> str:
    bands = list(dc.get("tenure_graded_bands") or [])
    parts = []
    for band in bands:
        tiers = _deferral_tiers(list(band.get("tiers") or []))
        if tiers is None:
            return NOT_RECORDED
        years = _range(band.get("min_years"), band.get("max_years"), "years")
        parts.append(f"{years}: {tiers}")
    if not parts:
        return NOT_RECORDED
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
            list(dc.get("tenure_match_tiers") or []), "min_years", "max_years", "years"
        ),
    ),
    # Only dc_plan.match_graded_schedule reaches the engine; a legacy
    # employer_match.graded_schedule is not exported, so it is not stated.
    "graded_by_service": _by(
        "By years of service. ",
        lambda dc: _banded_match(
            list(dc.get("match_graded_schedule") or []),
            "service_years_min",
            "service_years_max",
            "years",
        ),
    ),
    "points_based": _by(
        "By points (age plus years of service). ",
        lambda dc: _banded_match(
            list(dc.get("points_match_tiers") or []),
            "min_points",
            "max_points",
            "points",
        ),
    ),
    "tenure_graded": _tenure_graded_match,
}


def _match(dc: Config, config: Config) -> str:
    if dc.get("match_enabled") is False or _status_is_none(config, dc, "match"):
        return "No employer match."
    cutoff = _hire_cutoff(config, dc, "match")
    mode = str(dc.get("match_status") or "deferral_based")
    describe = _MATCH_MODES.get(mode)
    if describe is None:
        return f"{mode.replace('_', ' ').capitalize()} match." + _hire_date_sentence(
            cutoff
        )
    text = describe(dc)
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


def _core_bands(bands: list[Band], low: str, high: str, unit: str) -> str:
    parts = []
    for band in bands:
        rate = _core_rate(band)
        if rate is None:
            return NOT_RECORDED
        lo = band.get(low, band.get(f"min_{unit}"))
        hi = band.get(high, band.get(f"max_{unit}"))
        parts.append(f"{_pct_points(rate)} ({_range(lo, hi, unit)})")
    return ", ".join(parts) if parts else NOT_RECORDED


_CORE_MODES: dict[str, Callable[[Config], str]] = {
    "graded_by_service": _by(
        "By years of service: ",
        lambda dc: _core_bands(
            list(dc.get("core_graded_schedule") or []),
            "service_years_min",
            "service_years_max",
            "years",
        ),
    ),
    "points_based": _by(
        "By points (age plus years of service): ",
        lambda dc: _core_bands(
            list(dc.get("core_points_schedule") or []),
            "min_points",
            "max_points",
            "points",
        ),
    ),
    "age_banded": _by(
        "By age: ",
        lambda dc: _core_bands(
            list(dc.get("core_age_schedule") or []), "min_age", "max_age", "age"
        ),
    ),
}


def _core(dc: Config, config: Config) -> str:
    if dc.get("core_enabled") is False or _status_is_none(config, dc, "core"):
        return "No core contribution."
    cutoff = _hire_cutoff(config, dc, "core")
    status = str(dc.get("core_status") or "flat")
    describe = _CORE_MODES.get(status)
    if describe is not None:
        base = describe(dc)
    else:
        rate = _num(dc.get("core_contribution_rate_percent"))
        base = NOT_RECORDED if rate is None else f"{_pct_points(rate)} of pay"
    if base == NOT_RECORDED:
        return _formula_not_recorded_with_cutoff(cutoff)
    text = base.rstrip(".") + _integration(dc, config)
    return (
        f"{text}, whether or not the employee defers."
        + _hire_date_sentence(cutoff)
        + _conditions(dc, "core")
    )


def _integration_settings(dc: Config, config: Config) -> dict[str, Any]:
    """Integration in the engine's decimal shape, or {} when not recorded."""
    if "core_integration_enabled" in dc:
        has_rate = (
            "core_integration_disparity_rate_percent" in dc
            or "core_integration_disparity_rate" in dc
        )
        settings = normalize_dc_plan_integration(dc)
        if not has_rate:
            settings["disparity_rate"] = None
        return settings
    raw = (config.get("employer_core_contribution") or {}).get("integration") or {}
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
    hours = int(dc.get(f"{prefix}_min_hours_annual") or 0)
    if hours > 0:
        needs.append(f"{hours:,} hours in the year")
    tenure = int(dc.get(f"{prefix}_min_tenure_years") or 0)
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
def _iso_cutoff(value: Any) -> str | None:
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _assigned_cohorts(config: Config) -> list[tuple[str, str]] | None:
    """Return ``[(plan_design_id, cohort_label), ...]`` for multi-design runs only."""
    assignment = config.get("plan_design_assignment")
    if not isinstance(assignment, Mapping):
        return None
    default_id = assignment.get("default_plan_design_id")
    raw_rules = assignment.get("rules")
    if (
        not isinstance(default_id, str)
        or not default_id.strip()
        or not isinstance(raw_rules, list)
        or not raw_rules
    ):
        return None
    rules: list[tuple[str, str]] = []
    for item in raw_rules:
        if not isinstance(item, Mapping):
            continue
        cutoff = _iso_cutoff(item.get("cutoff"))
        design_id = item.get("plan_design_id")
        if cutoff and isinstance(design_id, str) and design_id.strip():
            rules.append((cutoff, design_id.strip()))
    if not rules or len({default_id.strip(), *(d for _, d in rules)}) <= 1:
        return None
    return _format_rule_cohorts(default_id.strip(), rules)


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


def _inherited_design_core_family(config: Config, dc: Config) -> str:
    if "core_integration_enabled" in dc:
        raw = dc.get("core_status")
    else:
        section = config.get("employer_core_contribution")
        raw = section.get("status") if isinstance(section, Mapping) else None
    if not isinstance(raw, str) or not raw or raw == "none":
        return "flat"
    return raw


def _design_service_match_bands(bands: list[Band], unit: str) -> str:
    parts = []
    for band in bands:
        rate = _num(band.get("match_rate"))
        limit = _num(band.get("max_deferral_pct"))
        lo = band.get("min_value")
        if rate is None or limit is None or lo is None:
            return NOT_RECORDED
        parts.append(
            f"{_range(lo, band.get('max_value'), unit)}: {_pct(rate)} "
            f"of up to {_pct(limit)} deferred"
        )
    return "; ".join(parts) + "." if parts else NOT_RECORDED


def _design_deferral_match(match: Config) -> str:
    tiers = list(match.get("tiers") or [])
    text = _deferral_tiers(tiers) if tiers else None
    if text is None:
        return NOT_RECORDED
    cap = _num(match.get("cap_percent"))
    if cap is None:
        return f"{text}."
    total = sum(
        float(t["match_rate"]) * (float(t["employee_max"]) - float(t["employee_min"]))
        for t in tiers
    )
    return f"{text} (up to {_pct(min(total, cap))} of pay)."


def _describe_design_match(match: Config, config: Config) -> tuple[str, bool]:
    raw_family = match.get("family") or _inherited_design_match_family(config)
    family = "tenure_graded" if raw_family == "tenure_based" else str(raw_family)
    if family == "none":
        return "No match.", True
    if family == "deferral_based":
        return _design_deferral_match(match), False
    if family == "graded_by_service":
        body = _design_service_match_bands(
            list(match.get("graded_schedule") or []), "years"
        )
        return (body if body == NOT_RECORDED else f"By years of service. {body}"), False
    if family == "points_based":
        body = _design_service_match_bands(
            list(match.get("points_tiers") or []), "points"
        )
        return (
            body
            if body == NOT_RECORDED
            else f"By points (age plus years of service). {body}"
        ), False
    if family == "tenure_graded":
        return _tenure_graded_match(match), False
    return f"{family.replace('_', ' ').capitalize()} match.", False


def _design_core_bands(
    bands: list[Band], low: str, high: str, unit: str, *, rate_is_fraction: bool
) -> str:
    parts = []
    for band in bands:
        rate = _num(band.get("rate"))
        lo = band.get(low)
        if rate is None or lo is None:
            return NOT_RECORDED
        shown = _pct(rate) if rate_is_fraction else _pct_points(rate)
        parts.append(f"{shown} ({_range(lo, band.get(high), unit)})")
    return ", ".join(parts) if parts else NOT_RECORDED


def _design_core_integration(core: Config, dc: Config, config: Config) -> str:
    enabled = core.get("integration_enabled")
    if enabled is False:
        return ""
    if enabled is None:
        return _integration(dc, config)
    return _format_integration_suffix(
        core.get("integration_level_mode"),
        _num(core.get("integration_level_value")),
        _num(core.get("integration_disparity_rate")),
    )


def _design_points_core(core: Config) -> str:
    body = _design_core_bands(
        list(core.get("points_schedule") or []),
        "min_points",
        "max_points",
        "points",
        rate_is_fraction=False,
    )
    if body == NOT_RECORDED:
        return NOT_RECORDED
    min_years = core.get("points_min_service_years")
    pre_rate = _num(core.get("points_pre_service_rate"))
    prefix = (
        f"{_pct_points(pre_rate)} until {_plural(int(min_years), 'year')} "
        "of service, then "
        if isinstance(min_years, int) and pre_rate is not None
        else ""
    )
    return f"By points (age plus years of service): {prefix}{body}"


def _design_core_base(core: Config, family: str) -> str:
    if family == "flat":
        rate = _num(core.get("contribution_rate"))
        return NOT_RECORDED if rate is None else f"{_pct(rate)} of pay"
    if family == "graded_by_service":
        body = _design_core_bands(
            list(core.get("graded_schedule") or []),
            "min_years",
            "max_years",
            "years",
            rate_is_fraction=True,
        )
        return body if body == NOT_RECORDED else f"By years of service: {body}"
    if family == "age_banded":
        body = _design_core_bands(
            list(core.get("age_schedule") or []),
            "min_age",
            "max_age",
            "age",
            rate_is_fraction=False,
        )
        return body if body == NOT_RECORDED else f"By age: {body}"
    if family == "points_based":
        return _design_points_core(core)
    return f"{family.replace('_', ' ').capitalize()} core"


def _describe_design_core(core: Config, dc: Config, config: Config) -> tuple[str, bool]:
    family = str(core.get("family") or _inherited_design_core_family(config, dc))
    if family == "none":
        return "No core contribution.", True
    base = _design_core_base(core, family)
    if base == NOT_RECORDED:
        return NOT_RECORDED, False
    suffix = _design_core_integration(core, dc, config)
    return f"{base.rstrip('.')}{suffix}, whether or not the employee defers.", False


def _run_wide_off(config: Config, dc: Config) -> tuple[bool, bool]:
    match_off = dc.get("match_enabled") is False or _status_is_none(config, dc, "match")
    core_off = (
        dc.get("core_enabled") is False
        or _status_is_none(config, dc, "core")
        or (dc.get("core_enabled") is None and _engine_core_disabled(config))
    )
    return match_off, core_off


def _describe_one_assigned_design(
    design_id: str,
    cohort: str,
    design_params: Any,
    dc: Config,
    config: Config,
    *,
    match_off: bool,
    core_off: bool,
) -> AssignedDesignDescription:
    design_map = design_params if isinstance(design_params, Mapping) else {}
    match_block = design_map.get("match")
    core_block = design_map.get("employer_core")
    if match_off:
        match_text, match_none = "No match (off for everyone).", True
    elif isinstance(match_block, Mapping):
        match_text, match_none = _describe_design_match(match_block, config)
    else:
        match_text, match_none = (_match(dc, config) if dc else NOT_RECORDED), False
    if core_off:
        core_text, core_none = "No core contribution (off for everyone).", True
    elif isinstance(core_block, Mapping):
        core_text, core_none = _describe_design_core(core_block, dc, config)
    else:
        core_text, core_none = (_core(dc, config) if dc else NOT_RECORDED), False
    return AssignedDesignDescription(
        plan_design_id=design_id,
        cohort=cohort,
        match=match_text,
        core=core_text,
        match_is_none=match_none,
        core_is_none=core_none,
    )


def describe_assigned_designs(
    config: Config | None,
) -> list[AssignedDesignDescription] | None:
    """Describe each assigned design when ``plan_design_assignment`` selects >1 design.

    Returns ``None`` for single-design configs so their reports stay unchanged.
    """
    cfg = config or {}
    cohorts = _assigned_cohorts(cfg)
    if cohorts is None:
        return None
    dc = cfg.get("dc_plan")
    dc_map = dc if isinstance(dc, Mapping) else {}
    params = cfg.get("plan_design_parameters")
    params_map = params if isinstance(params, Mapping) else {}
    match_off, core_off = _run_wide_off(cfg, dc_map)
    return [
        _describe_one_assigned_design(
            design_id,
            cohort,
            params_map.get(design_id),
            dc_map,
            cfg,
            match_off=match_off,
            core_off=core_off,
        )
        for design_id, cohort in cohorts
    ]


def _describe_grandfathered_plan_design(
    dc: Config, config: Config, assigned: list[AssignedDesignDescription]
) -> ReportPlanDesign:
    match_off, core_off = _run_wide_off(config, dc)
    if match_off:
        match_summary = "No employer match."
    else:
        match_summary = " ".join(
            f"{d.cohort} ({d.plan_design_id}): {d.match}" for d in assigned
        )
        if not all(d.match_is_none for d in assigned):
            match_summary += _hire_date_sentence(
                _hire_cutoff(config, dc, "match")
            ) + _conditions(dc, "match")
    if core_off:
        core_summary = "No core contribution."
    else:
        core_summary = " ".join(
            f"{d.cohort} ({d.plan_design_id}): {d.core}" for d in assigned
        )
        if not all(d.core_is_none for d in assigned):
            core_summary += _hire_date_sentence(
                _hire_cutoff(config, dc, "core")
            ) + _conditions(dc, "core")
    return ReportPlanDesign(
        eligibility=_eligibility(dc) if dc else NOT_RECORDED,
        auto_enrollment=_auto_enrollment(dc, config) if dc else NOT_RECORDED,
        escalation=_escalation(dc) if dc else NOT_RECORDED,
        match=match_summary,
        core=core_summary,
    )
