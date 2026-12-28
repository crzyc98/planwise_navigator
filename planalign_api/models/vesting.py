"""Pydantic models for vesting analysis."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from enum import Enum
from typing import List, Optional

from pydantic import Field, field_serializer

from .employer_cost import EmployerCostOffsetRow, ForfeiturePolicy
from .base import APIModel


class VestingScheduleType(str, Enum):
    """Pre-defined vesting schedule types."""

    IMMEDIATE = "immediate"
    CLIFF_1_YEAR = "cliff_1_year"
    CLIFF_2_YEAR = "cliff_2_year"
    CLIFF_3_YEAR = "cliff_3_year"
    CLIFF_4_YEAR = "cliff_4_year"
    QACA_2_YEAR = "qaca_2_year"
    GRADED_3_YEAR = "graded_3_year"
    GRADED_4_YEAR = "graded_4_year"
    GRADED_5_YEAR = "graded_5_year"
    GRADED_6_YEAR = "graded_6_year"


class VestingScheduleInfo(APIModel):
    """Information about a vesting schedule for display."""

    schedule_type: VestingScheduleType
    name: str = Field(..., min_length=1, max_length=50)
    description: str = Field(..., max_length=200)
    percentages: dict[int, float] = Field(
        ..., description="Year -> vesting percentage mapping"
    )


class VestingScheduleConfig(APIModel):
    """User-selected vesting schedule configuration."""

    schedule_type: VestingScheduleType
    name: str = Field(..., min_length=1, max_length=50)
    require_hours_credit: bool = Field(
        default=False,
        description="If true, employees must meet hours threshold for vesting credit",
    )
    hours_threshold: int = Field(
        default=1000,
        ge=0,
        le=2080,
        description="Minimum annual hours for vesting credit (default: 1000)",
    )


class VestingAnalysisRequest(APIModel):
    """Request to run vesting analysis comparing two schedules."""

    current_schedule: VestingScheduleConfig = Field(
        ..., description="Current vesting schedule to analyze"
    )
    proposed_schedule: VestingScheduleConfig = Field(
        ..., description="Proposed vesting schedule to compare"
    )
    simulation_year: Optional[int] = Field(
        default=None,
        ge=2020,
        le=2050,
        description="Simulation year to analyze (default: final year)",
    )


class EmployeeVestingDetail(APIModel):
    """Vesting calculation details for a single employee."""

    configured_scenario_id: Optional[str] = None
    plan_design_id: Optional[str] = None
    employee_id: str = Field(..., min_length=1)
    hire_date: date
    termination_date: date
    tenure_years: int = Field(..., ge=0)
    tenure_band: str
    annual_hours_worked: Optional[int] = Field(
        ...,
        ge=0,
        description="Reported annual hours; null when unavailable or invalid and not required by either schedule",
    )
    total_employer_contributions: Decimal = Field(..., ge=0)

    # Current schedule results
    current_vesting_pct: Decimal = Field(..., ge=0, le=1)
    current_vested_amount: Decimal = Field(..., ge=0)
    current_forfeiture: Decimal = Field(..., ge=0)

    # Proposed schedule results
    proposed_vesting_pct: Decimal = Field(..., ge=0, le=1)
    proposed_vested_amount: Decimal = Field(..., ge=0)
    proposed_forfeiture: Decimal = Field(..., ge=0)

    # Comparison
    forfeiture_variance: Decimal = Field(
        ..., description="Proposed - Current forfeiture (negative = less forfeiture)"
    )

    @field_serializer(
        "total_employer_contributions",
        "current_vesting_pct",
        "current_vested_amount",
        "current_forfeiture",
        "proposed_vesting_pct",
        "proposed_vested_amount",
        "proposed_forfeiture",
        "forfeiture_variance",
    )
    def serialize_decimal(self, v: Decimal) -> float:
        """Serialize Decimal as float for JSON responses."""
        return float(v)


class TenureBandSummary(APIModel):
    """Forfeiture summary for a tenure band."""

    tenure_band: str
    employee_count: int = Field(..., ge=0)
    total_contributions: Decimal = Field(..., ge=0)
    current_forfeitures: Decimal = Field(..., ge=0)
    proposed_forfeitures: Decimal = Field(..., ge=0)
    forfeiture_variance: Decimal

    @field_serializer(
        "total_contributions",
        "current_forfeitures",
        "proposed_forfeitures",
        "forfeiture_variance",
    )
    def serialize_decimal(self, v: Decimal) -> float:
        """Serialize Decimal as float for JSON responses."""
        return float(v)


class VestingAnalysisSummary(APIModel):
    """High-level summary of vesting analysis."""

    analysis_year: int
    total_terminated_employee_count: int = Field(
        ...,
        ge=0,
        description="All employees terminated in the analysis year",
    )
    vesting_eligible_terminated_employee_count: int = Field(
        ...,
        ge=0,
        description=(
            "Terminated employees who accrued employer contributions in an "
            "earlier simulation year"
        ),
    )
    terminated_employee_count: int = Field(
        ...,
        ge=0,
        description=(
            "Deprecated compatibility field for the vesting-eligible terminated "
            "employee count"
        ),
    )
    total_employer_contributions: Decimal = Field(..., ge=0)

    # Current schedule totals
    current_total_vested: Decimal = Field(..., ge=0)
    current_total_forfeited: Decimal = Field(..., ge=0)

    # Proposed schedule totals
    proposed_total_vested: Decimal = Field(..., ge=0)
    proposed_total_forfeited: Decimal = Field(..., ge=0)

    # Comparison
    forfeiture_variance: Decimal = Field(
        ..., description="Proposed - Current total forfeiture"
    )
    forfeiture_variance_pct: Decimal = Field(
        ..., description="Percentage change in forfeitures"
    )

    @field_serializer(
        "total_employer_contributions",
        "current_total_vested",
        "current_total_forfeited",
        "proposed_total_vested",
        "proposed_total_forfeited",
        "forfeiture_variance",
        "forfeiture_variance_pct",
    )
    def serialize_decimal(self, v: Decimal) -> float:
        """Serialize Decimal as float for JSON responses."""
        return float(v)


class VestingAnalysisResponse(APIModel):
    """Complete response from vesting analysis."""

    scenario_id: str
    scenario_name: str
    current_schedule: VestingScheduleConfig
    proposed_schedule: VestingScheduleConfig
    summary: VestingAnalysisSummary
    by_tenure_band: List[TenureBandSummary]
    employee_details: List[EmployeeVestingDetail]


class VestingScheduleListResponse(APIModel):
    """Response listing available vesting schedules."""

    schedules: List[VestingScheduleInfo]


class ScenarioYearsResponse(APIModel):
    """Available simulation years for a scenario."""

    years: List[int] = Field(
        ..., description="Sorted ascending list of available simulation years"
    )
    default_year: int = Field(..., description="The most recent (final) year")


class ForfeitureYearRow(APIModel):
    """Forfeitures for one scenario in one simulation year."""

    simulation_year: int
    has_prior_year_basis: bool = Field(
        ...,
        description=(
            "False for a scenario's first simulation year, which has no earlier "
            "year to source employer contributions from. Such a row is not a "
            "measured zero and must not be rendered as $0."
        ),
    )
    terminated_employee_count: int = Field(
        ..., ge=0, description="All employees terminated in this year"
    )
    vesting_eligible_count: int = Field(
        ...,
        ge=0,
        description=(
            "Terminated employees who accrued employer contributions in an "
            "earlier simulation year"
        ),
    )
    total_employer_contributions: Decimal = Field(..., ge=0)
    vested_amount: Decimal = Field(..., ge=0)
    forfeited_amount: Decimal = Field(..., ge=0)

    @field_serializer(
        "total_employer_contributions",
        "vested_amount",
        "forfeited_amount",
    )
    def serialize_decimal(self, v: Decimal) -> float:
        """Serialize Decimal as float for JSON responses."""
        return float(v)


class ScenarioForfeitureSeries(APIModel):
    """One scenario's forfeitures across every simulation year it contains."""

    scenario_id: str = Field(..., min_length=1)
    scenario_name: str
    years: List[ForfeitureYearRow]
    total_employer_contributions: Decimal = Field(..., ge=0)
    total_vested: Decimal = Field(..., ge=0)
    total_forfeited: Decimal = Field(..., ge=0)
    employer_cost_offsets: List[EmployerCostOffsetRow] = Field(
        default_factory=list,
        description=(
            "Per-year employer cost offsets implied by the requested forfeiture "
            "policy (#444). Indexed by the year the offset applies to, which is "
            "one year after the terminations that generated it."
        ),
    )
    empty_cohort_years: List[int] = Field(
        default_factory=list,
        description=(
            "Simulated years with no employees in the requested cohort. They "
            "cost nothing, but the previous year's leavers can still offset them."
        ),
    )

    @field_serializer(
        "total_employer_contributions",
        "total_vested",
        "total_forfeited",
    )
    def serialize_decimal(self, v: Decimal) -> float:
        """Serialize Decimal as float for JSON responses."""
        return float(v)


class SkippedScenario(APIModel):
    """A requested scenario excluded from the projection, with the reason."""

    scenario_id: str = Field(..., min_length=1)
    scenario_name: str
    reason: str = Field(
        ..., description="Why this scenario was skipped rather than failing the request"
    )


class ForfeitureProjectionResponse(APIModel):
    """Multi-year, multi-scenario forfeitures under a single vesting schedule."""

    schedule: VestingScheduleConfig
    forfeiture_policy: ForfeiturePolicy = Field(
        default=ForfeiturePolicy.OFFSET_EMPLOYER_CONTRIBUTIONS,
        description=(
            "The policy the employer cost offsets were computed under. "
            "reallocate_to_participants yields a $0 offset with the forfeiture "
            "still disclosed."
        ),
    )
    years: List[int] = Field(
        ...,
        description=(
            "Union of simulation years across all included scenarios, ascending. "
            "A scenario missing a year has no row for it; render as a gap, not 0."
        ),
    )
    scenarios: List[ScenarioForfeitureSeries]
    skipped: List[SkippedScenario] = Field(
        default_factory=list,
        description="Requested scenarios that could not be read; the rest still return",
    )
