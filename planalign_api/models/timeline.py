"""Read-only employee timeline API models."""

from datetime import date
from typing import Literal

from pydantic import Field
from .base import APIModel


class TimelineEvent(APIModel):
    event_id: str
    source: Literal["yearly", "employer_match"]
    event_type: str
    simulation_year: int
    effective_date: date
    event_details: str | None = None
    compensation_amount: float | None = None
    previous_compensation: float | None = None
    deferral_rate: float | None = None
    prev_deferral_rate: float | None = None
    level_id: int | None = None


class ContributionSourceAudit(APIModel):
    """Stored run evidence; absent columns in old archives remain unverified."""

    contribution_source_policy: str = "legacy_unverified"
    assumed_roth_fraction: float | None = None
    contribution_source_version: str | None = None
    mandatory_roth_status: str = "not_evaluated"
    mandatory_roth_required: float | None = None
    mandatory_roth_reallocated: float | None = None
    prior_year_employer_fica_wages: float | None = None
    prior_year_wage_basis: str | None = None
    prior_year_wage_provenance: str | None = None
    source_employer_id: str | None = None
    source_wage_year: int | None = None
    source_year_end_age: int | None = None
    mandatory_roth_threshold: float | None = None
    mandatory_roth_threshold_basis: str | None = None
    mandatory_roth_threshold_provenance: str | None = None
    mandatory_roth_rule_version: str | None = None
    contribution_source_assumptions: str = (
        "Archive has no source-allocation evidence. Historical engine outputs used "
        "an estimated 85% pre-tax / 15% Roth split; stored amounts are unchanged."
    )


class YearState(ContributionSourceAudit):
    simulation_year: int
    employment_status: str | None = None
    detailed_status_code: str | None = None
    current_compensation: float | None = None
    prorated_annual_compensation: float | None = None
    level_id: int | None = None
    current_age: int | None = None
    current_tenure: float | None = None
    eligibility_status: str | None = None
    is_enrolled: bool | None = None
    enrollment_date: date | None = None
    current_deferral_rate: float | None = None
    participation_status: str | None = None
    total_deferral_escalations: int | None = None
    ytd_contributions: float | None = None
    pre_tax_contributions: float | None = None
    roth_contributions: float | None = None
    employer_match_amount: float | None = None
    employer_core_amount: float | None = None
    total_employer_contributions: float | None = None
    irs_limit_reached: bool | None = None
    eligible_for_core: bool | None = None
    core_eligibility_reason: str | None = None
    eligible_for_match: bool | None = None
    match_eligibility_reason: str | None = None


class TimelineYear(APIModel):
    simulation_year: int
    events: list[TimelineEvent] = Field(default_factory=list)
    state: YearState | None = None


class EmployeeIdentity(APIModel):
    employee_id: str
    employee_ssn: str | None = None
    employee_birth_date: date | None = None
    employee_hire_date: date | None = None


class EmployeeTimelineResponse(APIModel):
    workspace_id: str
    scenario_id: str
    employee_id: str
    employee: EmployeeIdentity | None
    available_years: list[int]
    years: list[TimelineYear]
    start_year: int
    years_requested: int


class EmployeeSearchResult(APIModel):
    employee_id: str
    employment_status: str | None = None
    level_id: int | None = None
    current_compensation: float | None = None
    simulation_year: int


class EmployeeSearchResponse(APIModel):
    results: list[EmployeeSearchResult]
    total: int
    page: int
    page_size: int
