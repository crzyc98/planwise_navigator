"""File upload and validation models."""

from datetime import date, datetime
from typing import Any, Dict, List, Literal, Optional

from pydantic import Field, field_validator

from planalign_orchestrator.config.simulation import MinimumWageStep, one_step_per_year
from planalign_orchestrator.config.workforce import parse_optional_iso_date

from .base import APIModel


class StructuredWarning(APIModel):
    """A structured validation warning about a census column."""

    field_name: str = Field(..., description="Expected census column name")
    severity: Literal["critical", "optional", "info"] = Field(
        ..., description="Warning severity tier"
    )
    warning_type: Literal["missing", "alias_found", "auto_mapped"] = Field(
        ..., description="Type of warning"
    )
    impact_description: str = Field(..., description="Human-readable simulation impact")
    detected_alias: Optional[str] = Field(
        None, description="Alias column name found in file"
    )
    suggested_action: str = Field(..., description="Recommended user action")


class DataQualitySample(APIModel):
    """A sample row exhibiting a data quality issue."""

    row_number: int = Field(..., description="1-based row number")


class DataQualityWarning(APIModel):
    """A row-level data quality warning for a census field."""

    field_name: str = Field(..., description="Column name with the issue")
    check_type: Literal[
        "null_or_empty", "unparseable_date", "mixed_date_formats", "negative_value"
    ] = Field(..., description="Type of quality check that found the issue")
    severity: Literal["error", "warning", "info"] = Field(
        ..., description="Issue severity"
    )
    affected_count: int = Field(..., description="Number of rows affected")
    total_count: int = Field(..., description="Total number of rows checked")
    affected_percentage: float = Field(
        ..., description="Percentage of rows affected (0-100)"
    )
    message: str = Field(..., description="Human-readable description")
    samples: List[DataQualitySample] = Field(
        default_factory=list, description="Up to 5 sample rows"
    )
    suggested_action: str = Field(..., description="Recommended fix")


class CensusHourlyRateSummary(APIModel):
    """Import report on census hourly rates (#1230)."""

    columns_present: List[str] = Field(
        ..., description="Hourly columns found, highest precedence first"
    )
    with_rate: int = Field(..., description="Rows with a usable hourly rate")
    blank: int = Field(..., description="Rows with no hourly column filled: not hourly")
    out_of_bounds: int = Field(
        ...,
        description="Rows whose rate is outside the plausible range; they get no rate",
    )
    multiple_columns: int = Field(
        ..., description="Rows with more than one hourly column; precedence decided"
    )
    minimum_rate: float = Field(..., description="Lowest plausible hourly rate")
    maximum_rate: float = Field(..., description="Highest plausible hourly rate")
    by_source: Dict[str, int] = Field(
        default_factory=dict, description="Rows with a usable rate, by column used"
    )


class FileUploadResponse(APIModel):
    """Response after successful file upload."""

    success: bool = Field(..., description="Whether upload was successful")
    file_path: str = Field(
        ..., description="Relative path to uploaded file within workspace"
    )
    file_name: str = Field(..., description="Original filename")
    file_size_bytes: int = Field(..., description="File size in bytes")
    row_count: int = Field(..., description="Number of rows in the file")
    columns: List[str] = Field(..., description="List of column names")
    upload_timestamp: datetime = Field(..., description="When the file was uploaded")
    validation_warnings: List[str] = Field(
        default_factory=list, description="Non-fatal validation warnings"
    )
    structured_warnings: List[StructuredWarning] = Field(
        default_factory=list,
        description="Structured validation warnings with severity and impact",
    )
    data_quality_warnings: List[DataQualityWarning] = Field(
        default_factory=list,
        description="Row-level data quality warnings",
    )
    column_renames: List[dict] = Field(
        default_factory=list,
        description="Columns that were auto-renamed from aliases to canonical names",
    )
    original_filename: Optional[str] = Field(
        None, description="Original uploaded filename before normalization"
    )
    census_file_id: Optional[str] = Field(
        None, description="Imported Files record, for confirming the as-of date"
    )
    census_as_of_date: Optional[date] = Field(
        None,
        description=(
            "Suggested census as-of date, stored until the analyst confirms or "
            "changes it; null when no hire date parses."
        ),
    )
    hourly_rate_summary: Optional[CensusHourlyRateSummary] = Field(
        None,
        description="Hourly rate report; null when the census has no hourly columns",
    )


class FileValidationRequest(APIModel):
    """Request to validate a file path."""

    file_path: str = Field(
        ..., description="File path to validate (relative or absolute)"
    )
    as_of_date: Optional[date] = Field(
        None, description="Optional census as-of date for age analysis"
    )


class CompensationAnalysisRequest(APIModel):
    """Request for compensation analysis with lookback option."""

    file_path: str = Field(
        ..., description="File path to census file (relative or absolute)"
    )
    lookback_years: int = Field(
        default=4,
        ge=0,
        le=20,
        description="Number of years to look back for recent hires (0 = all employees). Default: 4 years",
    )
    full_time_only: bool = Field(
        default=False,
        description="Restrict compensation ranges to full-time employees (>= 1,750 annual hours) to avoid double-discounting when hours-based pay scaling is enabled.",
    )


class MinimumWagePreviewRequest(APIModel):
    """Census preview of minimum wage steps (#1231)."""

    file_path: str = Field(
        ..., description="Census file (relative to workspace or absolute)"
    )
    steps: List[MinimumWageStep] = Field(
        default_factory=list,
        max_length=50,
        description="Steps to estimate; empty returns only the census hourly rates",
    )

    @field_validator("steps")
    @classmethod
    def one_step_per_calendar_year(
        cls, value: List[MinimumWageStep]
    ) -> List[MinimumWageStep]:
        """The same rule a saved scenario follows, so a preview can be saved."""
        return one_step_per_year(value)


class MinimumWageStepPreview(APIModel):
    """One step applied to census rates as of the census date."""

    hourly_rate: float = Field(..., description="New minimum hourly rate")
    effective_date: date
    people_below: int = Field(
        ...,
        description="Active census staff whose rate is below it, after earlier steps",
    )
    added_annual_pay: float = Field(
        ..., description="Annual pay it adds, with hours unchanged"
    )


class MinimumWagePreviewResponse(APIModel):
    """Census hourly rates and a census-date estimate of each step (#1231)."""

    headcount: int = Field(..., description="Active census employees analyzed")
    hourly_rate_summary: Optional[CensusHourlyRateSummary] = Field(
        None,
        description="Hourly rates of active employees; null when the census has no hourly columns",
    )
    columns_needed: List[str] = Field(
        ..., description="Census columns that give an hourly rate, preferred first"
    )
    steps: List[MinimumWageStepPreview] = Field(
        default_factory=list, description="Estimates in date order"
    )


class HireDateSplitRequest(APIModel):
    """Census split around an inclusive hire-date cutoff (#1428)."""

    file_path: str = Field(
        ..., description="Census file (relative to workspace or absolute)"
    )
    cutoff_date: str = Field(
        ...,
        description="Inclusive ISO hire-date cutoff (YYYY-MM-DD)",
        pattern=r"^\d{4}-\d{2}-\d{2}$",
    )

    @field_validator("cutoff_date", mode="before")
    @classmethod
    def validate_cutoff_date(cls, value: Any) -> str:
        """Require a strict YYYY-MM-DD calendar date (same rule as engine config)."""
        parsed = parse_optional_iso_date(value, field="cutoff_date", allow_blank=False)
        if parsed is None:
            raise ValueError("cutoff_date must be a valid ISO date (YYYY-MM-DD)")
        return parsed


class HireDateSplitGroup(APIModel):
    """Aggregate headcount and pay for one cohort of the census hire-date split."""

    headcount: int = Field(..., ge=0, description="Counted employees in this group")
    pay: float = Field(
        ..., description="Sum of census pay for counted employees in this group"
    )
    pay_share: float = Field(
        ...,
        description="Share of total_pay (0.0-1.0); 0.0 when total_pay is 0",
    )


class HireDateSplitResponse(APIModel):
    """Aggregate split of today's census on an inclusive hire-date cutoff (#1428)."""

    cutoff_date: str = Field(
        ..., description="Inclusive ISO hire-date cutoff applied (YYYY-MM-DD)"
    )
    population: str = Field(
        ...,
        description="Census population counted (the employees a run starts with, deduplicated by employee_id as in staging)",
    )
    pay_column: Optional[str] = Field(
        None,
        description="Census pay column summed for pay figures and shares; null when absent",
    )
    total_headcount: int = Field(
        ..., ge=0, description="Total counted employees across all three groups"
    )
    total_pay: float = Field(
        ...,
        description="Total census pay across all counted employees, including those with no hire date (pay_share denominator)",
    )
    hired_before: HireDateSplitGroup = Field(
        ..., description="Counted employees with a parsed hire date before cutoff_date"
    )
    hired_on_or_after: HireDateSplitGroup = Field(
        ...,
        description="Counted employees with a parsed hire date on or after cutoff_date",
    )
    missing_hire_date: HireDateSplitGroup = Field(
        ...,
        description="Counted employees with a missing or unparseable hire date",
    )
    census_rows_missing_hire_date: int = Field(
        ...,
        ge=0,
        description="Census employees with a missing or unparseable hire date, including those the run does not start with; any such row stops a run at staging by default",
    )


class PartTimePctResponse(APIModel):
    """Response from part-time percentage census analysis."""

    column_present: bool = Field(
        ...,
        description="Whether the census file has a scheduled hours or hours worked column",
    )
    headcount: int = Field(..., description="Total (active) employees analyzed")
    part_time_count: int = Field(
        ..., description="Employees whose annualized hours fall below 1,000"
    )
    part_time_pct: float = Field(
        ..., description="Fraction of employees who are part-time (0.0-1.0)"
    )


class HoursBandAnalysis(APIModel):
    """One annual-hours band derived from the census for new-hire schedule fitting."""

    annual_hours: float
    weight: float
    count: int
    label: str
    pay_factor: float
    empirical_pay_factor: float
    proportional_pay_factor: float


class HoursDistributionResponse(APIModel):
    """Empirical annual-hours distribution from the census."""

    column_present: bool
    hours_source: Literal["scheduled_hours_per_week", "hours_worked", "none"]
    headcount: int
    analyzed_count: int
    part_time_count: int
    part_time_pct: float
    distribution: List[HoursBandAnalysis]


class AgeBucket(APIModel):
    """One census age bucket, weighted for new-hire age distribution."""

    age: int
    weight: float
    description: str
    count: int


class AgeDistributionResponse(APIModel):
    """Census age distribution for matching new-hire hiring patterns."""

    total_employees: int
    recent_hires_only: bool
    analysis_type: str
    distribution: List[AgeBucket]
    source_file: str
    as_of_date: str = Field(..., description="ISO date ages were computed as of")
    as_of_date_source: Literal["provided", "inferred"]
    fallback_notice: Optional[str] = None


class LevelCompensationStats(APIModel):
    """Compensation statistics for one census job level."""

    level: int
    name: str
    employee_count: int
    raw_min_compensation: float
    raw_max_compensation: float
    min_compensation: float = Field(..., description="Recommended min (P25)")
    max_compensation: float = Field(..., description="Recommended max (P75)")
    median_compensation: float
    p25_compensation: float
    p75_compensation: float
    avg_compensation: float


class OverallCompensationStats(APIModel):
    """Census-wide compensation distribution, used when levels are absent."""

    min_compensation: float
    max_compensation: float
    median_compensation: float
    p10_compensation: float
    p25_compensation: float
    p75_compensation: float
    p90_compensation: float
    avg_compensation: float


class SuggestedLevelRange(APIModel):
    """A percentile-based level range suggested when the census has no levels."""

    level: int
    name: str
    suggested_min: float
    suggested_max: float
    percentile_range: str


class CompensationByLevelResponse(APIModel):
    """Census compensation by job level (or overall, when levels are absent)."""

    total_employees: int
    recent_hires_only: bool
    lookback_years: Optional[int] = None
    has_level_data: bool
    analysis_type: str
    compensation_annualized: bool
    source_file: str
    message: Optional[str] = Field(None, description="Set when has_level_data is false")
    levels: Optional[List[LevelCompensationStats]] = Field(
        None, description="Set when has_level_data is true"
    )
    overall_stats: Optional[OverallCompensationStats] = Field(
        None, description="Set when has_level_data is false"
    )
    suggested_levels: Optional[List[SuggestedLevelRange]] = Field(
        None, description="Set when has_level_data is false"
    )


class FileValidationResponse(APIModel):
    """Response from file path validation."""

    valid: bool = Field(..., description="Whether the file is valid and readable")
    file_path: str = Field(..., description="The validated file path")
    exists: bool = Field(..., description="Whether the file exists")
    readable: bool = Field(default=False, description="Whether the file can be read")
    file_size_bytes: Optional[int] = Field(None, description="File size in bytes")
    row_count: Optional[int] = Field(None, description="Number of rows in the file")
    columns: Optional[List[str]] = Field(None, description="List of column names")
    last_modified: Optional[datetime] = Field(
        None, description="Last modification timestamp"
    )
    error_message: Optional[str] = Field(
        None, description="Error message if validation failed"
    )
    validation_warnings: List[str] = Field(
        default_factory=list, description="Non-fatal validation warnings"
    )
    structured_warnings: List[StructuredWarning] = Field(
        default_factory=list,
        description="Structured validation warnings with severity and impact",
    )
    data_quality_warnings: List[DataQualityWarning] = Field(
        default_factory=list,
        description="Row-level data quality warnings",
    )


class SetCensusPathRequest(APIModel):
    """Request to set an existing file as the workspace census data source."""

    file_path: str = Field(
        ..., description="Path to a previously generated Parquet file"
    )


class SetCensusPathResponse(APIModel):
    """Response after setting census path."""

    success: bool
    file_path: str
    row_count: int


class CompensationSolverRequest(APIModel):
    """Request to solve for compensation parameters."""

    file_path: Optional[str] = Field(
        None,
        description="Path to census file for workforce analysis. If not provided, uses defaults.",
    )
    target_growth_rate: float = Field(
        ...,
        ge=-0.10,  # Allow negative targets (declining avg comp)
        le=0.20,
        description="Target average compensation growth rate as decimal (e.g., 0.02 for 2%)",
    )
    promotion_increase: Optional[float] = Field(
        None,
        ge=0.0,
        le=0.50,
        description="Lock promotion increase at this value (as decimal). If not provided, uses 12.5%.",
    )
    cola_to_merit_ratio: Optional[float] = Field(
        None,
        ge=0.1,
        le=2.0,
        description="Ratio of COLA to merit (e.g., 0.6 means COLA is 60% of merit). Default: 0.6",
    )
    # Workforce dynamics parameters
    turnover_rate: Optional[float] = Field(
        None,
        ge=0.0,
        le=0.50,
        description="Annual turnover rate as decimal (e.g., 0.15 for 15%). Default: 15%",
    )
    workforce_growth_rate: Optional[float] = Field(
        None,
        ge=-0.20,
        le=0.50,
        description="Annual workforce growth rate as decimal (e.g., 0.03 for 3%). Default: 3%",
    )
    new_hire_comp_ratio: Optional[float] = Field(
        None,
        ge=0.50,
        le=1.50,
        description="New hire avg compensation as ratio of current avg (e.g., 0.85 = 85%). Default: 85%",
    )


class LevelDistributionResponse(APIModel):
    """Distribution info for a job level."""

    level: int = Field(..., description="Job level ID")
    name: str = Field(..., description="Level name")
    headcount: int = Field(..., description="Number of employees at this level")
    percentage: float = Field(..., description="Percentage of workforce")
    avg_compensation: float = Field(
        ..., description="Average compensation at this level"
    )
    promotion_rate: float = Field(..., description="Expected annual promotion rate")


class CompensationSolverResponse(APIModel):
    """Response from compensation solver."""

    # Target
    target_growth_rate: float = Field(
        ..., description="Target growth rate as percentage (e.g., 2.0)"
    )

    # Solved parameters (as percentages)
    cola_rate: float = Field(
        ..., description="COLA rate as percentage (e.g., 2.0 for 2%)"
    )
    merit_budget: float = Field(..., description="Merit budget as percentage")
    promotion_increase: float = Field(
        ..., description="Promotion increase as percentage"
    )
    promotion_budget: float = Field(..., description="Promotion budget as percentage")

    # Validation
    achieved_growth_rate: float = Field(
        ..., description="Actual achieved growth rate as percentage"
    )
    growth_gap: float = Field(..., description="Difference from target as percentage")

    # Breakdown - how each factor contributes to average comp growth
    cola_contribution: float = Field(
        ..., description="Growth contribution from COLA (stayer raises)"
    )
    merit_contribution: float = Field(
        ..., description="Growth contribution from merit (stayer raises)"
    )
    promo_contribution: float = Field(
        ..., description="Growth contribution from promotions (stayer raises)"
    )
    turnover_contribution: float = Field(
        default=0.0,
        description="Growth contribution from turnover/new hires (usually negative if new hires paid less)",
    )

    # Context
    total_headcount: int = Field(..., description="Total workforce size")
    avg_compensation: float = Field(..., description="Average compensation")
    weighted_promotion_rate: float = Field(
        ..., description="Weighted promotion rate as percentage"
    )

    # Workforce dynamics used in calculation
    turnover_rate: float = Field(
        default=0.0, description="Annual turnover rate as percentage"
    )
    workforce_growth_rate: float = Field(
        default=0.0, description="Annual workforce growth rate as percentage"
    )
    new_hire_comp_ratio: float = Field(
        default=0.0, description="New hire comp as percentage of avg"
    )

    # Recommendation for new hire compensation
    recommended_new_hire_ratio: float = Field(
        default=0.0,
        description="Recommended new hire comp as % of avg to achieve target with standard raises",
    )
    recommended_scale_factor: float = Field(
        default=0.0,
        description="Scale factor to apply to census-derived ranges (e.g., 1.5 = 1.5x)",
    )

    # Level distribution (optional, if census was analyzed)
    level_distribution: Optional[List[LevelDistributionResponse]] = Field(
        None, description="Distribution across job levels"
    )

    # Warnings
    warnings: List[str] = Field(default_factory=list, description="Warnings or notes")
