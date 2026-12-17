"""Plan-design comparison report contracts.

One model feeds every output format (HTML, PDF, PPTX), so a figure on a slide
is the same number as in the PDF by construction. Unknown values are ``None``
and render as a dash, never as zero.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import Field

from .base import APIModel
from .census_tie_out import CensusTieOut

MAX_REPORT_SCENARIOS = 6

ReportCohort = Literal["all", "baseline", "new_hires"]
ReportCostView = Literal["gross", "net"]


class ReportWarning(APIModel):
    code: str
    message: str
    severity: Literal["info", "warning", "error"] = "warning"


class ReportDefinition(APIModel):
    """A footnote defining one figure; ``term`` is a stable key."""

    term: Literal[
        "employer_cost",
        "capped_pay",
        "difference",
        "participation",
        "design",
        "forfeitures",
    ]
    text: str


class ReportPlanDesign(APIModel):
    """One scenario's plan design in plain words."""

    eligibility: str
    auto_enrollment: str
    escalation: str
    match: str
    core: str


class ReportPlanDesignSummary(APIModel):
    """Concise structured plan-design labels for executive PowerPoint slides."""

    ae_type: str | None = None
    ae_default_rate: str | None = None
    aip_cap_rate: str | None = None
    match_short: str | None = None
    core_short: str | None = None
    participation_eligibility: str | None = None
    match_eligibility: str | None = None
    core_eligibility: str | None = None
    match_threshold_pct: float | None = None


class ReportDeferralBucket(APIModel):
    """One elective deferral bucket in the baseline behavior chart."""

    bucket: str
    count: int
    percentage: float


class ReportBaselineBehavior(APIModel):
    """Baseline-year participation, savings rate, and deferral distribution."""

    reference_year: int
    average_total_savings_rate_pct: float | None = None
    new_hire_rate_pct: float | None = None
    termination_rate_pct: float | None = None
    total_employer_contribution: float | None = None
    employer_match_contribution: float | None = None
    employer_core_contribution: float | None = None
    pct_receiving_core: float | None = None
    pct_receiving_match: float | None = None
    pct_at_or_above_match_threshold: float | None = None
    match_threshold_pct: float | None = None
    deferral_distribution: list[ReportDeferralBucket] = Field(default_factory=list)
    source_note: str | None = None


class ReportModelingInputs(APIModel):
    """Baseline population counts and workforce/pay growth assumptions."""

    reference_year: int | None = None
    total_headcount: int | None = None
    active_headcount: int | None = None
    terminated_headcount: int | None = None
    participating_total: int | None = None
    participating_active: int | None = None
    participating_terminated: int | None = None
    eligible_compensation_total: float | None = None
    eligible_compensation_active: float | None = None
    eligible_compensation_terminated: float | None = None
    irs_limit_year: int | None = None
    modeling_years_label: str | None = None
    workforce_growth_rate_pct: float | None = None
    compensation_growth_rate_pct: float | None = None
    termination_rate_pct: float | None = None


class ReportViewBasis(APIModel):
    """Cost Comparison view settings honored when assembling the report."""

    cohort: ReportCohort = "all"
    cost_view: ReportCostView = "gross"
    vesting_schedule: str | None = None
    vesting_schedule_label: str | None = None
    forfeiture_policy: str | None = None
    forfeiture_policy_label: str | None = None
    grandfather_existing: bool = False
    grandfather_cutoff_year: int | None = None
    effective_year: int | None = None
    subtitle: str | None = None
    include_appendix: bool = True


class ReportYear(APIModel):
    """One plan year of figures for one scenario."""

    year: int
    employer_cost: float | None = None
    cost_pct_of_capped_pay: float | None = None
    participation_rate: float | None = Field(
        default=None, description="Percent of all employees enrolled (0-100)"
    )
    average_deferral_rate: float | None = Field(
        default=None, description="Percent of pay, non-participants count as 0"
    )
    difference_from_anchor: float | None = None
    active_headcount: int | None = None
    terminated_headcount: int | None = None
    total_compensation: float | None = None
    capped_compensation: float | None = None
    employer_match: float | None = None
    employer_core: float | None = None
    forfeiture_offset: float | None = None
    net_employer_cost: float | None = None
    net_difference_from_anchor: float | None = None


class ReportScenario(APIModel):
    """One selected scenario: its design and, when it has a result, its figures."""

    scenario_id: str
    name: str
    is_anchor: bool = False
    missing_reason: str | None = Field(
        default=None, description="Why the scenario has no usable result"
    )
    design: ReportPlanDesign | None = None
    design_summary: ReportPlanDesignSummary | None = None
    design_from_current_config: bool = Field(
        default=False,
        description="The saved run config was unreadable, so the design shown is "
        "the current configuration",
    )
    years: list[ReportYear] = Field(default_factory=list)
    total_employer_cost: float | None = None
    total_cost_pct_of_capped_pay: float | None = None
    total_difference_from_anchor: float | None = None
    total_difference_pct_of_anchor: float | None = None
    total_forfeiture_offset: float | None = None
    total_net_employer_cost: float | None = None
    total_net_difference_from_anchor: float | None = None
    census_tie_out: CensusTieOut | None = Field(
        default=None,
        description="Census tie-out of the scenario's selected run; set only for "
        "the scenario marked as modeling the current plan",
    )

    @property
    def available(self) -> bool:
        return self.missing_reason is None


class ReportProvenance(APIModel):
    workspace_id: str
    scenario_id: str
    scenario_name: str
    run_id: str | None = None
    config_fingerprint: str | None = None
    random_seed: int | None = None
    git_sha: str | None = None
    run_timestamp: datetime | None = None
    source_result: str | None = None


class ScenarioReport(APIModel):
    """A client brief comparing plan designs and what they cost."""

    title: str
    generated_at: datetime
    anchor_scenario_id: str
    scenarios: list[ReportScenario] = Field(default_factory=list)
    definitions: list[ReportDefinition] = Field(default_factory=list)
    provenance: list[ReportProvenance] = Field(default_factory=list)
    warnings: list[ReportWarning] = Field(default_factory=list)
    view_basis: ReportViewBasis | None = None
    baseline_behavior: ReportBaselineBehavior | None = None
    modeling_inputs: ReportModelingInputs | None = None

    @property
    def anchor(self) -> ReportScenario:
        return next(s for s in self.scenarios if s.is_anchor)

    @property
    def is_comparison(self) -> bool:
        return len(self.scenarios) > 1

    def note(self, term: str) -> int | None:
        """1-based footnote number for ``term``, or None when not defined."""
        return next(
            (i for i, d in enumerate(self.definitions, 1) if d.term == term), None
        )

    @property
    def tie_out_scenario(self) -> ReportScenario | None:
        """The scenario whose census tie-out the report shows, if any."""
        return next((s for s in self.scenarios if s.census_tie_out), None)

    @property
    def years(self) -> list[int]:
        return sorted({y.year for s in self.scenarios for y in s.years})
