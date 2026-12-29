"""Workforce, enrollment, eligibility, and employer match settings.

E073: Config Module Refactoring - workforce module.
E046: Tenure-based and points-based employer match modes.
E058: Match-responsive deferral adjustments.
"""

from __future__ import annotations

import re
import warnings
from collections.abc import Mapping
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field, field_validator, model_validator

from .participant_behavior import (
    BelowDefaultSettings,
    DeferralChangeMultiplierBand,
    DeferralChangeMultiplierBands,
)


class AcquisitionSettings(BaseModel):
    """A group that joins on a date, on top of organic hiring (#1226).

    Members are sampled from the sponsor's active staff at the start of the
    join year and get employee ids ``ACQ_<id>_<seq>``, so the id must be safe
    inside an employee id and a SQL string.
    """

    id: str = Field(
        pattern=r"^[A-Za-z0-9][A-Za-z0-9-]{0,31}$",
        description="Short unique id: letters, digits and hyphens, up to 32",
    )
    name: Optional[str] = Field(default=None, description="Display name")
    # 99,999 keeps each acquisition inside its own member SSN block.
    headcount: int = Field(gt=0, le=99_999, strict=True)
    effective_date: date
    # #1227: how the DC plan treats the group. Unset keeps the defaults.
    service_credit: Literal["prior_service", "acquisition_date"] = Field(
        default="prior_service",
        description=(
            "prior_service carries members' service into current_tenure; "
            "acquisition_date starts it at zero on the effective date"
        ),
    )
    plan_entry: Literal["acquisition_date", "waiting_period"] = Field(
        default="acquisition_date",
        description=(
            "acquisition_date enters members on the effective date; "
            "waiting_period applies the plan's waiting period from that date"
        ),
    )
    # #1329: the hours rule for match and core in the year the group joins.
    join_year_hours_credit: Literal["none", "full_year"] = Field(
        default="none",
        description=(
            "none counts only hours worked after the effective date; full_year "
            "treats members as meeting the match and core hours requirement "
            "in the year they join"
        ),
    )
    starting_participation_rate: Optional[float] = Field(
        default=None,
        ge=0,
        le=1,
        description=(
            "Share of members already deferring when they enter the plan. "
            "Unset sends them through auto-enrollment like new entrants"
        ),
    )
    starting_deferral_rate: Optional[float] = Field(
        default=None,
        gt=0,
        le=1,
        description="Deferral rate for members who start as participants",
    )
    # #1228: who the group is. Unset mirrors the sponsor's active staff.
    average_pay: Optional[float] = Field(
        default=None,
        gt=0,
        le=10_000_000,
        description=(
            "Members' average annual pay; every sampled member's pay is scaled "
            "by one factor, so the spread is kept"
        ),
    )
    relative_pay: Optional[float] = Field(
        default=None,
        ge=0.1,
        le=10,
        description="Pay relative to existing staff, e.g. 0.9 for 10% below",
    )
    average_age: Optional[float] = Field(
        default=None,
        ge=18,
        le=80,
        description="Members' average age; every member shifts by the same years",
    )
    average_service: Optional[float] = Field(
        default=None,
        ge=0,
        le=62,
        description=(
            "Members' average years of service; every member shifts by the "
            "same years, kept between 0 and age minus 18"
        ),
    )

    @model_validator(mode="after")
    def validate_starting_participation(self) -> "AcquisitionSettings":
        """Participation and deferral rate are set together or not at all."""
        if (self.starting_participation_rate is None) != (
            self.starting_deferral_rate is None
        ):
            raise ValueError(
                "starting_participation_rate and starting_deferral_rate "
                "must be set together"
            )
        return self

    @model_validator(mode="after")
    def validate_overrides(self) -> "AcquisitionSettings":
        """One way to set pay, and a service average the age average allows."""
        if self.average_pay is not None and self.relative_pay is not None:
            raise ValueError("set average_pay or relative_pay, not both")
        if (
            self.average_age is not None
            and self.average_service is not None
            and self.average_service > self.average_age - 18
        ):
            raise ValueError("average_service cannot exceed average_age minus 18")
        return self


class NewHireHoursBand(BaseModel):
    """One hours-worked bucket in the simulated new-hire hours distribution."""

    annual_hours: float = Field(
        ...,
        ge=0.0,
        le=3120.0,
        description="Representative annual hours for hires in this band (0-3120).",
    )
    weight: float = Field(
        ...,
        ge=0.0,
        le=1.0,
        description="Fraction of simulated new hires assigned to this hours band.",
    )
    pay_factor: Optional[float] = Field(
        default=None,
        gt=0.0,
        le=2.0,
        description=(
            "Optional compensation multiplier relative to full-time level pay when "
            "scale_new_hire_pay_by_hours is enabled. Defaults to min(1.0, annual_hours / 2080)."
        ),
    )
    label: Optional[str] = Field(
        default=None,
        description="Optional display label for Studio (e.g. '600-749 hrs/yr').",
    )


class WorkforceSettings(BaseModel):
    """Workforce termination rate settings."""

    total_termination_rate: float = Field(default=0.12, ge=0, le=1)
    new_hire_termination_rate: float = Field(default=0.25, ge=0, le=1)
    match_replacement_hours: bool = False
    part_time_new_hire_pct: float = Field(
        default=0.0,
        ge=0,
        le=1,
        description="Fraction of new simulation hires assigned a 20 hrs/week part-time schedule",
    )
    new_hire_hours_distribution: Optional[List[NewHireHoursBand]] = Field(
        default=None,
        description=(
            "Optional empirical annual-hours distribution for simulated new hires. "
            "When provided, supersedes part_time_new_hire_pct."
        ),
    )
    scale_new_hire_pay_by_hours: bool = Field(
        default=False,
        description=(
            "When True, scales simulated new-hire compensation by each hours band's "
            "pay_factor (or min(1.0, annual_hours / 2080))."
        ),
    )
    acquisitions: List[AcquisitionSettings] = Field(
        default_factory=list,
        max_length=99,
        description="Acquired groups added on top of organic hiring",
    )

    @field_validator("new_hire_hours_distribution")
    @classmethod
    def validate_hours_distribution(
        cls, value: Optional[List[NewHireHoursBand]]
    ) -> Optional[List[NewHireHoursBand]]:
        """Validate non-empty new-hire hours distributions sum to ~1.0."""
        if not value:
            return value
        total_weight = sum(band.weight for band in value)
        if total_weight <= 0 or abs(total_weight - 1.0) > 0.01:
            raise ValueError(
                f"new_hire_hours_distribution weights must sum to 1.0 (got {total_weight:.4f})"
            )
        return value

    @field_validator("acquisitions")
    @classmethod
    def validate_unique_acquisition_ids(
        cls, value: List[AcquisitionSettings]
    ) -> List[AcquisitionSettings]:
        """Reject duplicate ids, which would produce colliding employee ids."""
        ids = [acquisition.id for acquisition in value]
        duplicates = sorted({item for item in ids if ids.count(item) > 1})
        if duplicates:
            raise ValueError(f"duplicate acquisition ids: {', '.join(duplicates)}")
        return value


# =============================================================================
# Opt-Out Rate Settings
# =============================================================================


class OptOutMultipliers(BaseModel):
    """Relative opt-out propensity, normalized within each candidate cohort."""

    age: DeferralChangeMultiplierBands = Field(
        default_factory=lambda: [
            DeferralChangeMultiplierBand(min=lower, multiplier=factor)
            for lower, factor in [(0, 1.8), (30, 1.1), (45, 0.7), (60, 0.4)]
        ]
    )
    income: DeferralChangeMultiplierBands = Field(
        default_factory=lambda: [
            DeferralChangeMultiplierBand(min=lower, multiplier=factor)
            for lower, factor in [(0, 1.3), (50000, 1.0), (100000, 0.8), (200000, 0.5)]
        ]
    )


class OptOutRatesSettings(BaseModel):
    """Opt-out target and relative age/income propensity bands."""

    multipliers: OptOutMultipliers = Field(default_factory=OptOutMultipliers)

    target: float = Field(
        default=0.09, ge=0, le=1, description="Overall target opt-out rate"
    )


# =============================================================================
# Enrollment Settings
# =============================================================================


class ReenrollmentSweepSettings(BaseModel):
    """Optional periodic rate and AIP elections for selected eligible employees."""

    enabled: bool = False
    interval_years: int = Field(default=3, ge=1, strict=True)
    first_year: int | None = Field(default=None, strict=True)
    method: Literal["enroll_at_default", "into_aip"] = "enroll_at_default"
    include_non_contributors: bool = True
    include_below_default: bool = False
    include_below_aip_cap: bool = False
    decline_probability: float = Field(default=0.10, ge=0, le=1)


class AutoEnrollmentSettings(BaseModel):
    """Auto-enrollment configuration."""

    enabled: bool = True
    scope: Optional[Literal["all_eligible_employees", "new_hires_only"]] = None
    hire_date_cutoff: Optional[str] = None
    window_days: int = 45
    default_deferral_rate: float = Field(default=0.06, ge=0, le=1)
    reenrollment_sweep: ReenrollmentSweepSettings = Field(
        default_factory=ReenrollmentSweepSettings
    )
    opt_out_grace_period: int = 30
    opt_out_rates: OptOutRatesSettings = Field(default_factory=OptOutRatesSettings)
    voluntary_enrollment_rate: Optional[float] = Field(
        default=None,
        ge=0,
        le=1,
        description=(
            "Fraction of eligible new hires who voluntarily enroll in their "
            "hire year (0.0-1.0). None = use demographic enrollment "
            "probabilities unchanged."
        ),
    )
    deferral_spread_max_lift: int = Field(
        default=4,
        ge=0,
        le=10,
        description=(
            "Upward-only deferral-rate spread, in whole percentage points. "
            "The demographic table value becomes a floor and employees are "
            "distributed above it (40/30/15/10/5 across +0 to +4). "
            "Defaults to 4 because the alternative -- every member of a "
            "segment on one exact rate -- is never what a real population "
            "looks like. Set to 0 to disable and reproduce pre-#652 rates."
        ),
    )
    new_hire_opt_out_rate: Optional[float] = Field(
        default=None,
        ge=0,
        le=1,
        description=(
            "Fraction of auto-enrolled new hires who opt out (0.0-1.0). "
            "None = use the demographic opt-out model. Applies to hire-year "
            "new hires only; continuing employees keep opt_out_rates.target."
        ),
    )


class ProactiveEnrollmentSettings(BaseModel):
    """Proactive enrollment configuration."""

    class TimingWindow(BaseModel):
        min_days: int = 7
        max_days: int = 35

    timing_window: TimingWindow = Field(default_factory=TimingWindow)


class VoluntaryEnrollmentDeferralRatesSettings(BaseModel):
    """Deferral rate selected for a new voluntary enrollee, by age x income cell.

    ``int_voluntary_enrollment_decision`` reads
    ``demographic_base_rates_{age}_{income}`` (e.g. ``young_low``). The mapping
    is optional: an omitted cell keeps the model's own default.
    """

    demographic_base_rates: Dict[str, float] = Field(default_factory=dict)


class VoluntaryEnrollmentSettings(BaseModel):
    """Demographic drivers of the voluntary enrollment decision.

    ``int_voluntary_enrollment_decision`` evaluates
    ``base_rates_by_age * income_multipliers * job_level_multipliers``. Each
    mapping is optional: an omitted segment keeps the model's own default, so a
    config that says nothing here behaves exactly as before. A fitted parameter
    pack (issue #458) populates these from the client's own history.
    """

    base_rates_by_age: Dict[str, float] = Field(default_factory=dict)
    income_multipliers: Dict[str, float] = Field(default_factory=dict)
    job_level_multipliers: Dict[str, float] = Field(default_factory=dict)
    deferral_rates: VoluntaryEnrollmentDeferralRatesSettings = Field(
        default_factory=VoluntaryEnrollmentDeferralRatesSettings
    )


class YearOverYearConversionDeferralRatesSettings(BaseModel):
    """Deferral rate a year-over-year converter selects, by age segment.

    ``int_enrollment_events`` reads ``deferral_rates_{age}`` (e.g. ``young``).
    ``conservative`` is a documented-but-unread YAML key (no corresponding
    var()) and is intentionally not modeled here.
    """

    young: Optional[float] = None
    mid_career: Optional[float] = None
    mature: Optional[float] = None
    senior: Optional[float] = None


class YearOverYearConversionSettings(BaseModel):
    """Year-over-year voluntary conversion of prior-year non-participants.

    ``int_enrollment_events`` evaluates
    ``base_rates_by_age * income_multipliers * tenure_multipliers`` to decide
    whether a non-enrolled employee converts, and separately reads
    ``deferral_rates`` for the rate a converter selects. Each mapping is
    optional: an omitted segment keeps the model's own default. Age defaults
    target about 5% population-average probability with income/tenure gradients.
    """

    enabled: Optional[bool] = None
    base_rates_by_age: Dict[str, float] = Field(
        default_factory=lambda: {
            "young": 0.028,
            "mid_career": 0.046,
            "mature": 0.064,
            "senior": 0.074,
        }
    )
    income_multipliers: Dict[str, float] = Field(default_factory=dict)
    tenure_multipliers: Dict[str, float] = Field(default_factory=dict)
    deferral_rates: YearOverYearConversionDeferralRatesSettings = Field(
        default_factory=YearOverYearConversionDeferralRatesSettings
    )


class EnrollmentTimingSettings(BaseModel):
    """Legacy timing block; extra keys are accepted and ignored."""


class MatchMagnetSettings(BaseModel):
    """Voluntary 'defer-to-the-match' behavior controls (Feature 102).

    Defaults let self-directed enrollees seek the full match from either direction.
    """

    enabled: bool = True
    downward_enabled: bool = True

    @field_validator("downward_enabled", mode="before")
    @classmethod
    def normalize_null_downward_enabled(cls, value: Any) -> Any:
        """An omitted or null setting uses the shipped enabled default."""
        return True if value is None else value

    snap_probability: float = Field(
        default=0.45,
        ge=0.0,
        le=1.0,
        description="Fraction of below-ceiling voluntary enrollees who snap to the match ceiling.",
    )
    max_deferral_rate: float = Field(
        default=0.15,
        ge=0.01,
        le=1.0,
        description=(
            "Maximum employee deferral rate for voluntary enrollment (bounds "
            "magnet-snapped rates). Issue #652 (D7): raised 0.10 -> 0.15 so the "
            "higher demographic cells have room to spread. This is the value "
            "that actually reaches dbt -- _export_match_magnet always writes "
            "voluntary_max_deferral_rate, so the dbt_project.yml default never "
            "applies on an orchestrator run."
        ),
    )


class EnrollmentSettings(BaseModel):
    """Combined enrollment settings."""

    auto_enrollment: AutoEnrollmentSettings = Field(
        default_factory=AutoEnrollmentSettings
    )
    proactive_enrollment: ProactiveEnrollmentSettings = Field(
        default_factory=ProactiveEnrollmentSettings
    )
    voluntary_enrollment: VoluntaryEnrollmentSettings = Field(
        default_factory=VoluntaryEnrollmentSettings
    )
    year_over_year_conversion: YearOverYearConversionSettings = Field(
        default_factory=YearOverYearConversionSettings
    )
    timing: EnrollmentTimingSettings = Field(default_factory=EnrollmentTimingSettings)
    match_magnet: MatchMagnetSettings = Field(default_factory=MatchMagnetSettings)
    below_default: BelowDefaultSettings = Field(default_factory=BelowDefaultSettings)

    @field_validator("below_default", mode="before")
    @classmethod
    def normalize_null_below_default(cls, value: Any) -> Any:
        """Treat a null optional behavior section as omitted."""
        return {} if value is None else value


# =============================================================================
# Eligibility Settings
# =============================================================================

EntryDateFrequency = Literal[
    "immediate", "monthly", "quarterly", "semi_annual", "annual"
]
EntryHoursPeriod = Literal["annual", "cumulative"]


class EligibilitySettings(BaseModel):
    """Basic eligibility settings."""

    waiting_period_days: Optional[int] = None
    entry_date_frequency: EntryDateFrequency = Field(
        default="immediate",
        description=(
            "Plan entry date frequency coincident with or next following "
            "satisfaction of the waiting period."
        ),
    )
    # Feature 103: configurable new-hire plan ineligibility.
    new_hire_ineligible_pct: float = Field(
        default=0.0,
        ge=0.0,
        le=1.0,
        description=(
            "Fraction of each year's new-hire cohort marked DC-plan ineligible "
            "(deterministic, reproducible). 0.0 = everyone eligible (default)."
        ),
    )
    new_hire_eligibility_match_census: bool = Field(
        default=False,
        description=(
            "When True, the effective new-hire ineligible rate is the census-observed "
            "ineligible share (ineligible / total census headcount) instead of "
            "new_hire_ineligible_pct."
        ),
    )


class PlanEligibilitySettings(BaseModel):
    """Plan eligibility settings."""

    minimum_age: Optional[int] = None


# =============================================================================
# Employer Match Settings
# =============================================================================


class EmployerMatchEligibilitySettings(BaseModel):
    """Employer match eligibility requirements configuration."""

    minimum_tenure_years: int = Field(
        default=0, ge=0, description="Minimum years of service"
    )
    waiting_period_months: int = Field(
        default=0,
        ge=0,
        le=120,
        description="Initial service waiting period in months (e.g., 6 for 6 months)",
    )
    minimum_age: Optional[float] = Field(
        default=None,
        ge=0.0,
        le=65.0,
        description="Optional minimum age required prior to entry (e.g., 20.5)",
    )
    entry_hours_threshold: int = Field(
        default=0,
        ge=0,
        le=3120,
        description="Hours of service required to qualify for initial entry (e.g., 600)",
    )
    entry_hours_period: EntryHoursPeriod = Field(
        default="annual",
        description="Whether entry_hours_threshold must be achievable in a 12-month period ('annual') or cumulatively ('cumulative')",
    )
    entry_date_frequency: EntryDateFrequency = Field(
        default="immediate",
        description="Entry date frequency once initial eligibility requirements are met",
    )
    prorate_comp_from_entry_date: bool = Field(
        default=True,
        description="Prorate eligible compensation from mid-year entry dates (monthly/quarterly/semi_annual)",
    )
    require_active_at_year_end: bool = Field(
        default=True, description="Must be active on Dec 31"
    )
    minimum_hours_annual: int = Field(
        default=1000, ge=0, description="Minimum hours worked annually"
    )
    allow_new_hires: bool = Field(
        default=True, description="Allow new hires to qualify"
    )
    allow_terminated_new_hires: bool = Field(
        default=False, description="Allow new-hire terminations to qualify"
    )
    allow_experienced_terminations: bool = Field(
        default=False, description="Allow experienced terminations to qualify"
    )
    hired_on_or_after: Optional[str] = Field(
        default=None,
        description=(
            "Optional inclusive ISO hire-date cutoff (YYYY-MM-DD); "
            "omitted or null = everyone"
        ),
    )

    @field_validator("hired_on_or_after", mode="before")
    @classmethod
    def validate_hired_on_or_after(cls, value: Any) -> Optional[str]:
        return parse_optional_iso_date(
            value,
            field="employer_match.eligibility.hired_on_or_after",
            allow_blank=False,
        )

    @model_validator(mode="before")
    @classmethod
    def resolve_allow_new_hires_default(cls, data: Any) -> Any:
        """Conditionally default allow_new_hires based on minimum_tenure_years.

        When allow_new_hires is not explicitly provided:
        - minimum_tenure_years == 0 → allow_new_hires = True (backward compat)
        - minimum_tenure_years > 0  → allow_new_hires = False (enforce tenure)

        When allow_new_hires is explicitly True with minimum_tenure_years > 0,
        emits a warning about contradictory configuration.
        """
        if isinstance(data, dict):
            min_tenure = data.get("minimum_tenure_years", 0)
            if "allow_new_hires" not in data:
                data["allow_new_hires"] = min_tenure == 0
            elif data["allow_new_hires"] is True and min_tenure > 0:
                warnings.warn(
                    f"Contradictory eligibility configuration: allow_new_hires=True "
                    f"with minimum_tenure_years={min_tenure}. New hires (tenure=0) "
                    f"will bypass the tenure requirement. Set allow_new_hires=False "
                    f"or minimum_tenure_years=0 to resolve.",
                    UserWarning,
                    stacklevel=2,
                )
        return data


_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def parse_optional_iso_date(
    value: Any,
    *,
    field: str,
    allow_blank: bool = False,
) -> Optional[str]:
    """Validate an optional ISO calendar date (YYYY-MM-DD) and return its string form.

    Accepts ``None``, a ``datetime.date`` (not ``datetime``), or a strict
    ``YYYY-MM-DD`` string. When ``allow_blank`` is True (Studio payloads),
    an empty or whitespace-only string clears an inherited value and returns
    ``None``. Error messages omit the rejected input value.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        raise ValueError(f"{field} must be a valid ISO date (YYYY-MM-DD)")
    if isinstance(value, date):
        return value.isoformat()
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a valid ISO date (YYYY-MM-DD)")
    if allow_blank and not value.strip():
        return None
    if not _ISO_DATE_RE.fullmatch(value):
        raise ValueError(f"{field} must be a valid ISO date (YYYY-MM-DD)")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{field} must be a valid ISO date (YYYY-MM-DD)") from exc
    if parsed.isoformat() != value:
        raise ValueError(f"{field} must be a valid ISO date (YYYY-MM-DD)")
    return value


def _as_mapping(obj: Any, *, exclude_unset: bool = False) -> Mapping[str, Any] | None:
    if isinstance(obj, Mapping):
        return obj
    if hasattr(obj, "model_dump"):
        dumped = obj.model_dump(exclude_unset=exclude_unset)
        if isinstance(dumped, Mapping):
            return dumped
    return None


def _resolve_hired_on_or_after(
    section: Any,
    dc_plan: Any,
    *,
    section_name: str,
    dc_plan_key: str,
) -> Optional[str]:
    """Validate and resolve an eligibility hire-date cutoff from YAML + Studio.

    An explicit ``None`` or blank string in ``dc_plan.<dc_plan_key>`` clears an
    inherited YAML cutoff.
    """
    resolved: Optional[str] = None
    section_map = _as_mapping(section)
    if section_map is not None:
        eligibility = section_map.get("eligibility")
        if isinstance(eligibility, Mapping) and "hired_on_or_after" in eligibility:
            resolved = parse_optional_iso_date(
                eligibility["hired_on_or_after"],
                field=f"{section_name}.eligibility.hired_on_or_after",
                allow_blank=False,
            )

    dc_plan_map = _as_mapping(dc_plan, exclude_unset=True)
    if dc_plan_map is not None and dc_plan_key in dc_plan_map:
        resolved = parse_optional_iso_date(
            dc_plan_map[dc_plan_key],
            field=f"dc_plan.{dc_plan_key}",
            allow_blank=True,
        )
    return resolved


def validate_core_hired_on_or_after(core: Any, dc_plan: Any) -> Optional[str]:
    """Validate and resolve the effective core eligibility hire-date cutoff."""
    return _resolve_hired_on_or_after(
        core,
        dc_plan,
        section_name="employer_core_contribution",
        dc_plan_key="core_hired_on_or_after",
    )


def validate_match_hired_on_or_after(match: Any, dc_plan: Any) -> Optional[str]:
    """Validate and resolve the effective match eligibility hire-date cutoff."""
    return _resolve_hired_on_or_after(
        match,
        dc_plan,
        section_name="employer_match",
        dc_plan_key="match_hired_on_or_after",
    )


def validate_tier_contiguity(
    tiers: list,
    *,
    min_key: str = "min",
    max_key: str = "max",
    label: str = "tier",
) -> None:
    """Validate that a list of tier dicts is contiguous with no gaps or overlaps.

    Args:
        tiers: List of dicts, each having min_key and max_key fields.
        min_key: Dict key for the lower bound (inclusive).
        max_key: Dict key for the upper bound (exclusive, or None for unbounded).
        label: Human-readable name for error messages (e.g., 'tenure', 'points').

    Raises:
        ValueError: If tiers have gaps, overlaps, or don't start at 0.
    """
    if not tiers:
        return

    # Sort by min value
    sorted_tiers = sorted(tiers, key=lambda t: t[min_key])

    # First tier must start at 0
    if sorted_tiers[0][min_key] != 0:
        raise ValueError(
            f"{label} tiers must start at 0, but first tier starts at {sorted_tiers[0][min_key]}"
        )

    # Check contiguity between consecutive tiers
    for i in range(len(sorted_tiers) - 1):
        current_max = sorted_tiers[i][max_key]
        next_min = sorted_tiers[i + 1][min_key]

        if current_max is None:
            raise ValueError(
                f"{label} tier {i + 1} has unbounded max (null) but is not the last tier"
            )

        if current_max < next_min:
            raise ValueError(
                f"Gap detected between {label} tier {i + 1} "
                f"(max={current_max}) and tier {i + 2} (min={next_min})"
            )
        if current_max > next_min:
            raise ValueError(
                f"Overlap detected between {label} tier {i + 1} "
                f"(max={current_max}) and tier {i + 2} (min={next_min})"
            )


class AgeCoreTier(BaseModel):
    """One age-banded employer core contribution interval."""

    min_age: int = Field(ge=0, description="Inclusive lower age bound")
    max_age: Optional[int] = Field(
        default=None, description="Exclusive upper age bound; null is unbounded"
    )
    contribution_rate: float = Field(
        ge=0, description="Contribution rate as a decimal fraction"
    )

    @model_validator(mode="after")
    def validate_range(self) -> "AgeCoreTier":
        if self.max_age is not None and self.max_age <= self.min_age:
            raise ValueError("max_age must be greater than min_age")
        return self


class CoreIntegrationSettings(BaseModel):
    """Social Security integrated employer core contribution settings."""

    enabled: bool = False
    level_mode: Literal["ss_wage_base", "percent_of_ss_wage_base", "fixed_dollar"] = (
        "ss_wage_base"
    )
    level_value: Optional[float] = None
    disparity_rate: float = 0.0

    @model_validator(mode="after")
    def validate_enabled_settings(self) -> "CoreIntegrationSettings":
        """Validate value bounds only when integration participates in a run."""
        if not self.enabled:
            return self
        if self.disparity_rate < 0:
            raise ValueError("disparity_rate must be greater than or equal to zero")
        if self.level_mode == "ss_wage_base":
            return self
        if self.level_value is None:
            raise ValueError(
                f"level_value is required when level_mode is {self.level_mode}"
            )
        if self.level_value <= 0:
            raise ValueError("level_value must be greater than zero")
        if self.level_mode == "percent_of_ss_wage_base" and self.level_value > 100:
            raise ValueError(
                "level_value must not exceed 100 for percent_of_ss_wage_base"
            )
        return self


def validate_core_age_schedule(schedule: Any) -> None:
    """Validate a nonempty core age schedule covers ``[0, infinity)`` exactly."""
    if schedule is None or schedule == []:
        return
    if not isinstance(schedule, list):
        raise ValueError("core age_schedule must be a list")

    tiers = [
        tier if isinstance(tier, AgeCoreTier) else AgeCoreTier.model_validate(tier)
        for tier in schedule
    ]
    validate_tier_contiguity(
        [{"min_age": tier.min_age, "max_age": tier.max_age} for tier in tiers],
        min_key="min_age",
        max_key="max_age",
        label="core age",
    )
    if tiers and all(tier.max_age is not None for tier in tiers):
        raise ValueError("core age schedule must end with an unbounded final tier")


# E046: Tenure-based match tier configuration
#
# DEPRECATED (Feature 099): superseded by TenureGradedMatchBand. Retained
# solely so legacy saved configs (employer_match_status='tenure_based') still
# parse, allowing migrate_legacy_tenure_based_config() to convert them to the
# new shape. Do not use for new configs — use tenure_graded_bands instead.
class TenureMatchTier(BaseModel):
    """A match rate bracket based on employee years of service.

    Uses [min_years, max_years) interval convention.
    """

    min_years: int = Field(ge=0, description="Lower bound of service years (inclusive)")
    max_years: Optional[int] = Field(
        default=None,
        description="Upper bound of service years (exclusive); null = unbounded",
    )
    match_rate: float = Field(
        ge=0,
        le=200,
        description="Match rate as percentage (e.g., 50 = 50%, 200 = 200%)",
    )
    max_deferral_pct: float = Field(
        ge=0,
        le=100,
        description="Maximum employee deferral % eligible for match (e.g., 6 = 6%)",
    )

    @model_validator(mode="after")
    def validate_range(self) -> "TenureMatchTier":
        if self.max_years is not None and self.max_years <= self.min_years:
            raise ValueError(
                f"max_years ({self.max_years}) must be greater than min_years ({self.min_years})"
            )
        return self


# E046: Points-based match tier configuration
class PointsMatchTier(BaseModel):
    """A match rate bracket based on employee age+tenure points.

    Points = age on December 31 + FLOOR(tenure). Uses [min_points, max_points) interval convention.
    """

    min_points: int = Field(ge=0, description="Lower bound of points (inclusive)")
    max_points: Optional[int] = Field(
        default=None, description="Upper bound of points (exclusive); null = unbounded"
    )
    match_rate: float = Field(
        ge=0,
        le=200,
        description="Match rate as percentage (e.g., 50 = 50%, 200 = 200%)",
    )
    max_deferral_pct: float = Field(
        ge=0,
        le=100,
        description="Maximum employee deferral % eligible for match (e.g., 6 = 6%)",
    )

    @model_validator(mode="after")
    def validate_range(self) -> "PointsMatchTier":
        if self.max_points is not None and self.max_points <= self.min_points:
            raise ValueError(
                f"max_points ({self.max_points}) must be greater than min_points ({self.min_points})"
            )
        return self


_VALID_MATCH_STATUSES = (
    "deferral_based",
    "graded_by_service",
    "tenure_based",  # Feature 099: kept recognized for reading legacy saved configs only
    "tenure_graded",  # Feature 099: supersedes "tenure_based" for new configs
    "points_based",
    "none",
)


# Feature 099: imported here (not at module top) to avoid a circular import —
# tenure_graded_match.py imports validate_tier_contiguity from this module, which
# must already be defined (it is, above) before this import executes.
from .tenure_graded_match import TenureGradedMatchBand  # noqa: E402


class EmployerMatchSettings(BaseModel):
    """Employer match configuration with eligibility requirements."""

    active_formula: str = Field(
        default="simple_match",
        description="Ignored legacy field; use dc_plan.match_tiers",
    )
    apply_eligibility: bool = Field(
        default=False, description="Apply eligibility filtering to match calculations"
    )
    eligibility: EmployerMatchEligibilitySettings = Field(
        default_factory=EmployerMatchEligibilitySettings
    )
    formulas: Optional[Dict[str, Any]] = Field(
        default=None, description="Ignored legacy field; use dc_plan.match_tiers"
    )
    # E046: New match mode fields
    employer_match_status: str = Field(
        default="deferral_based",
        description="Match calculation mode: deferral_based, graded_by_service, tenure_based, or points_based",
    )
    tenure_match_tiers: List[TenureMatchTier] = Field(
        default_factory=list,
        description=(
            "DEPRECATED (Feature 099): legacy single-tier tenure bands "
            "(status = tenure_based). Retained for backward-compatible parsing "
            "and auto-migration to tenure_graded_bands; do not use for new configs."
        ),
    )
    points_match_tiers: List[PointsMatchTier] = Field(
        default_factory=list,
        description="Points-based match tiers (used when status = points_based)",
    )
    tenure_graded_bands: List[TenureGradedMatchBand] = Field(
        default_factory=list,
        description=(
            "Feature 099: tenure bands, each with its own ordered, cumulative "
            "deferral-rate tier schedule (used when status = tenure_graded). "
            "Supersedes tenure_match_tiers."
        ),
    )

    @model_validator(mode="after")
    def validate_match_mode(self) -> "EmployerMatchSettings":
        # Validate employer_match_status is a recognized value
        if self.employer_match_status not in _VALID_MATCH_STATUSES:
            raise ValueError(
                f"Invalid employer_match_status '{self.employer_match_status}'. "
                f"Valid options: {', '.join(_VALID_MATCH_STATUSES)}"
            )

        # Validate tenure tiers when tenure_based mode is active
        if self.employer_match_status == "tenure_based":
            if not self.tenure_match_tiers:
                raise ValueError(
                    "At least one tenure tier is required when employer_match_status = 'tenure_based'"
                )
            validate_tier_contiguity(
                [
                    {"min": t.min_years, "max": t.max_years}
                    for t in self.tenure_match_tiers
                ],
                min_key="min",
                max_key="max",
                label="tenure",
            )

        # Feature 099: validate tenure-graded bands when tenure_graded mode is active
        if self.employer_match_status == "tenure_graded":
            if not self.tenure_graded_bands:
                raise ValueError(
                    "At least one tenure-graded band is required when employer_match_status = 'tenure_graded'"
                )
            validate_tier_contiguity(
                [
                    {"min": b.min_years, "max": b.max_years}
                    for b in self.tenure_graded_bands
                ],
                min_key="min",
                max_key="max",
                label="tenure-graded band",
            )

        # Validate points tiers when points_based mode is active
        if self.employer_match_status == "points_based":
            if not self.points_match_tiers:
                raise ValueError(
                    "At least one points tier is required when employer_match_status = 'points_based'"
                )
            validate_tier_contiguity(
                [
                    {"min": t.min_points, "max": t.max_points}
                    for t in self.points_match_tiers
                ],
                min_key="min",
                max_key="max",
                label="points",
            )

        return self


# =============================================================================
# Deferral Match Response Settings (E058)
# =============================================================================


class DeferralMatchResponseSettings(BaseModel):
    """Configuration for match-responsive deferral adjustments.

    E058: When employer match formulas change, employees may adjust their
    deferral rates in response. This models upward adjustments (increasing
    deferrals to capture more match) and downward adjustments (reducing
    deferrals when match is reduced).
    """

    enabled: bool = Field(
        default=False, description="Master toggle for match-responsive behavior"
    )

    # Upward response parameters
    upward_participation_rate: Decimal = Field(
        default=Decimal("0.40"),
        ge=0,
        le=1,
        description="Fraction of below-max employees who respond upward",
    )
    upward_maximize_rate: Decimal = Field(
        default=Decimal("0.60"),
        ge=0,
        le=1,
        description="Fraction of upward responders who jump to match-maximizing rate",
    )
    upward_partial_increase_rate: Decimal = Field(
        default=Decimal("0.40"),
        ge=0,
        le=1,
        description="Fraction of upward responders who partially increase",
    )
    upward_partial_increase_factor: Decimal = Field(
        default=Decimal("0.50"),
        ge=0,
        le=1,
        description="Gap-closing factor for partial upward responders",
    )

    # Downward response parameters
    downward_enabled: bool = Field(
        default=True, description="Enable downward adjustments"
    )
    downward_participation_rate: Decimal = Field(
        default=Decimal("0.15"),
        ge=0,
        le=1,
        description="Fraction of above-max employees who respond downward",
    )
    downward_reduce_to_max_rate: Decimal = Field(
        default=Decimal("0.70"),
        ge=0,
        le=1,
        description="Fraction of downward responders who reduce to match-maximizing rate",
    )
    downward_partial_decrease_rate: Decimal = Field(
        default=Decimal("0.30"),
        ge=0,
        le=1,
        description="Fraction of downward responders who partially decrease",
    )
    downward_partial_decrease_factor: Decimal = Field(
        default=Decimal("0.50"),
        ge=0,
        le=1,
        description="Gap-closing factor for partial downward responders",
    )

    # Timing
    effective_timing: Literal["first_year"] = Field(
        default="first_year",
        description="When match-response events fire (first simulation year only)",
    )

    @model_validator(mode="after")
    def validate_rate_sums(self) -> "DeferralMatchResponseSettings":
        """Validate that upward and downward sub-rates sum to 1.0."""
        upward_sum = self.upward_maximize_rate + self.upward_partial_increase_rate
        if abs(float(upward_sum) - 1.0) > 0.001:
            raise ValueError(
                f"upward_maximize_rate ({self.upward_maximize_rate}) + "
                f"upward_partial_increase_rate ({self.upward_partial_increase_rate}) "
                f"must equal 1.0, got {upward_sum}"
            )

        downward_sum = (
            self.downward_reduce_to_max_rate + self.downward_partial_decrease_rate
        )
        if abs(float(downward_sum) - 1.0) > 0.001:
            raise ValueError(
                f"downward_reduce_to_max_rate ({self.downward_reduce_to_max_rate}) + "
                f"downward_partial_decrease_rate ({self.downward_partial_decrease_rate}) "
                f"must equal 1.0, got {downward_sum}"
            )

        return self
