#!/usr/bin/env python3
"""Fast Compensation Calibration Mode (Feature 105).

Rebuilds ONLY the compensation/workforce dbt subgraph per simulation year and
reads the existing S051 growth mart, reusing the platform's validated comp math
(E077 solver, mid-year proration, band-aware merit/COLA/promotion, and
``fct_compensation_growth``) while skipping the entire DC-plan stack.

Because the comp columns are produced by the identical validated SQL, the
per-year average compensation and YoY growth are *exact* relative to a full
simulation under the same config -- the speedup comes purely from building
fewer models, not from approximation.

See ``specs/105-comp-calibration/`` for the spec, plan, and research decisions.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict, List, Literal, NamedTuple, Optional, Union

import duckdb
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from typing_extensions import NotRequired, TypedDict

from planalign_core.duckdb_access import open_result_database
from planalign_orchestrator.config import load_simulation_config
from planalign_orchestrator.config.dbt_var_validation import (
    new_hire_age_problem,
    validate_dbt_vars,
)
from planalign_orchestrator.config.export import to_dbt_vars
from planalign_orchestrator.config.seed_coverage import validate_seed_coverage
from planalign_orchestrator.dbt_runner import DbtRunner
from planalign_orchestrator.exceptions import ConfigurationError, ResolutionHint
from planalign_orchestrator.pipeline.enrollment_projection import (
    EnrollmentDecisionProjection,
)
from planalign_orchestrator.pipeline.workflow import WorkflowBuilder
from planalign_orchestrator.minimum_wage import warn_unreached_minimum_wage_steps
from planalign_orchestrator.pipeline_orchestrator import warn_unreached_acquisitions
from planalign_orchestrator.run_metadata import check_and_record_run
from planalign_orchestrator.utils import DatabaseConnectionManager
from planalign_orchestrator.workforce_state_projection import WorkforceStateProjection

logger = logging.getLogger(__name__)

# DC tables that fct_workforce_snapshot / fct_yearly_events ref() but calibration
# never rebuilds. They must exist (stale-but-present) for a comp-only build to
# compile. See research.md Decision 2.
#
# Only *materialized* DC dependencies are listed -- ephemeral DC models (e.g.
# int_deferral_match_response_events, int_deferral_rate_escalation_events) are
# inlined by dbt and never create a table, so they are not prerequisites.
DC_PREREQUISITE_TABLES: List[str] = [
    "int_employee_contributions",
    "int_employee_match_calculations",
    "int_employer_core_contributions",
    "int_employer_eligibility",
    "int_enrollment_state_accumulator",
    "int_deferral_rate_state_accumulator",
    "int_enrollment_events",
    "int_eligibility_events",
]

# Tables a calibration build replaces by employee and year. A rebuild leaves any
# employee it no longer produces, so a point with fewer hires than the one before
# would keep that point's hires as active rows. See issue #1079.
EMPLOYEE_YEAR_TABLES: List[str] = [
    "int_employee_compensation_by_year",
    "fct_workforce_snapshot",
]

# Relations a calibration reads from its database as-is -- before rebuilding
# them, or never -- with the engine's ordinary connections, which can read
# files. Each must be a base table, not a view (#1353).
#
# The comp-only dbt build ref()s these without selecting them (calibration runs
# no `dbt seed`). tests/unit/orchestrator/test_calibration_source_relations.py
# derives this set from the dbt manifest and fails when the build reads more.
CALIBRATION_DBT_INPUTS: tuple[str, ...] = (
    "comp_levers",
    "comp_targets",
    "config_age_bands",
    "config_cola_by_year",
    "config_irs_limits",
    "config_job_levels",
    "config_new_hire_age_distribution",
    "config_promotion_hazard_age_multipliers",
    "config_promotion_hazard_base",
    "config_promotion_hazard_tenure_multipliers",
    "config_raise_timing_distribution",
    "config_raises_hazard",
    "config_tenure_bands",
    "config_termination_hazard_age_multipliers",
    "config_termination_hazard_base",
    "config_termination_hazard_tenure_multipliers",
    "config_timing_validation_rules",
    "scenario_meta",
    *DC_PREREQUISITE_TABLES,
    "int_reenrollment_sweep_candidates",
    "enrollment_decision_projection",
    "workforce_state_projection",
)
# Read or emptied by calibration's own Python before its first rebuild: the
# baseline cost read, the year reset, run provenance, and the prior-state
# projections (EnrollmentDecisionProjection, WorkforceStateProjection).
CALIBRATION_PYTHON_INPUTS: tuple[str, ...] = (
    *EMPLOYEE_YEAR_TABLES,
    "fct_yearly_events",
    "int_baseline_workforce",
    "int_enrollment_state_accumulator",
    "int_workforce_state_accumulator",
    "int_plan_design_assignment_accumulator",
    "run_metadata",
    "enrollment_decision_projection",
    "workforce_state_projection",
)
CALIBRATION_SOURCE_RELATIONS: frozenset[str] = frozenset(
    CALIBRATION_DBT_INPUTS + CALIBRATION_PYTHON_INPUTS
)


# ---------------------------------------------------------------------------
# Entities (see data-model.md)
# ---------------------------------------------------------------------------
class AgeWeight(TypedDict):
    """One new-hire age bucket. Stays a plain dict at runtime (dbt var input)."""

    age: int
    weight: float


class JobLevelRange(TypedDict):
    """Per-level new-hire compensation range. Stays a plain dict at runtime.

    Numbers are int | float so values pass through to the dbt var unchanged;
    extra keys are preserved for the same reason.
    """

    __pydantic_config__ = ConfigDict(extra="allow")  # type: ignore[misc]

    level: Union[int, float]
    name: NotRequired[str]
    min_compensation: Union[int, float]
    max_compensation: Union[int, float]


class CalibrationParameterSet(BaseModel):
    """Tunable compensation levers, shared identically with the full simulation.

    Only the fields the analyst overrides need to be set; unset fields fall back
    to the loaded config. ``target_growth_pct`` is used solely to compute the
    per-year delta -- it does not affect the build.
    """

    target_growth_pct: Optional[float] = Field(default=None, ge=-1.0, le=1.0)
    cola_rate: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    merit_budget: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    promotion_increase: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    workforce_growth_rate: Optional[float] = Field(
        default=None,
        ge=-1.0,
        le=1.0,
        description=(
            "Workforce/headcount growth target (simulation.target_growth_rate) "
            "that sizes hiring. Distinct from target_growth_pct; changing it "
            "changes headcount exactly as a full simulation would."
        ),
    )
    # Attrition of higher-paid tenured staff replaced by lower-paid hires
    # materially affects avg-comp growth, so these flow through to_dbt_vars
    # exactly as the full simulation consumes them.
    total_termination_rate: Optional[float] = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description=(
            "Core termination rate (workforce.total_termination_rate), as a "
            "decimal; held fixed across an auto-calibration search."
        ),
    )
    new_hire_termination_rate: Optional[float] = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description=(
            "New-hire termination rate (workforce.new_hire_termination_rate), as "
            "a decimal; held fixed across an auto-calibration search."
        ),
    )
    new_hire_age_distribution: Optional[List[AgeWeight]] = Field(
        default=None,
        description=(
            "New-hire age distribution. Overrides the seed via the same dbt var "
            "the full simulation uses, so a tuned distribution transfers verbatim."
        ),
    )
    # Per-level new-hire compensation ranges derived from "Match Census" x scale,
    # exactly as the Workforce Parameters page produces them. Each item is
    # {"level", "min_compensation", "max_compensation"}. When provided, this
    # overrides the job_level_compensation dbt var -- the same var the full
    # simulation consumes -- so a calibrated scale transfers verbatim.
    new_hire_salary_growth_rate: Optional[float] = Field(default=None, ge=0, le=0.25)
    job_level_compensation: Optional[List[JobLevelRange]] = None
    hire_pay_ratio: Optional[float] = Field(default=None, ge=0.5, le=1.5)
    # Horizon search only: one seed of several averaged for a candidate.
    random_seed: Optional[int] = None

    @field_validator("new_hire_age_distribution")
    @classmethod
    def _age_distribution_valid(
        cls, value: Optional[List[AgeWeight]]
    ) -> Optional[List[AgeWeight]]:
        if value is None:
            return value
        problem = new_hire_age_problem(value)
        if problem:
            raise ValueError(f"new_hire_age_distribution: {problem}")
        return value


# ``active_average``: average prorated pay of active employees.
# ``payroll_per_head``: total pay for the year (leavers included) divided by
# year-end active headcount, a figure a sponsor can reproduce from their data.
GrowthMetric = Literal["active_average", "payroll_per_head"]


class CalibrationRun(BaseModel):
    """One calibration execution over a year range against a target database."""

    start_year: int = Field(..., ge=2000)
    end_year: int = Field(..., ge=2000)
    config_path: Optional[Path] = None
    database_path: Optional[Path] = None
    interactive: bool = False
    params: CalibrationParameterSet = Field(default_factory=CalibrationParameterSet)
    growth_metric: GrowthMetric = "active_average"

    @model_validator(mode="after")
    def _range_ordered(self) -> "CalibrationRun":
        if self.end_year < self.start_year:
            raise ValueError(
                f"end_year ({self.end_year}) must be >= start_year ({self.start_year})"
            )
        validate_seed_coverage(self.end_year)
        return self


class PerYearCompensationResult(BaseModel):
    """Per-year compensation-growth result row (one per simulation year)."""

    model_config = ConfigDict(json_schema_serialization_defaults_required=True)

    simulation_year: int
    avg_compensation: float
    yoy_growth_pct: Optional[float] = None
    target_growth_pct: Optional[float] = None
    growth_delta_pct: Optional[float] = None
    headcount: int
    headcount_growth_pct: Optional[float] = None
    total_compensation: float = 0.0
    total_comp_growth_pct: Optional[float] = None
    # Full-year-equivalent RATES (not prorated dollars): a true pay comparison,
    # unaffected by how much of the year new hires happened to work.
    new_hire_avg_comp: Optional[float] = None
    existing_avg_comp: Optional[float] = None
    new_hire_gap: Optional[float] = None
    # Set only when the target is payroll_per_head, so the familiar active-only
    # figure can sit beside the solved one.
    active_avg_compensation: Optional[float] = None
    active_growth_pct: Optional[float] = None
    # All pay for the year, leavers included, under either metric.
    total_pay: Optional[float] = None


_COST_COLUMNS = {
    "prorated_annual_compensation",
    "employer_match_amount",
    "employer_core_amount",
}


class BaselineCost(NamedTuple):
    """One year of the completed run that calibration started from."""

    pay: float
    employer_cost: float


# ---------------------------------------------------------------------------
# Prerequisite guard (FR-011)
# ---------------------------------------------------------------------------
def verify_dc_prerequisites(database_path: Path) -> None:
    """Fail fast if the target DB lacks the stale-but-present DC tables.

    A comp-only build only compiles when the DC tables that
    ``fct_workforce_snapshot`` / ``fct_yearly_events`` ``ref()`` already exist.
    Raises ``ConfigurationError`` with an actionable hint when any are missing.
    """
    if not Path(database_path).exists():
        raise ConfigurationError(
            f"Calibration target database not found: {database_path}",
            resolution_hints=[_build_baseline_hint(database_path)],
        )

    require_base_tables(database_path)
    existing = _existing_table_names(database_path)
    missing = [t for t in DC_PREREQUISITE_TABLES if t not in existing]
    if missing:
        raise ConfigurationError(
            "Target database is missing prerequisite tables for a comp-only "
            f"calibration build: {', '.join(missing)}",
            resolution_hints=[_build_baseline_hint(database_path)],
        )


def require_base_tables(database_path: Path) -> None:
    """Refuse a database where a relation calibration reads as-is is a view.

    Run on the calibration copy itself (the file calibration will use).
    """
    with open_result_database(database_path) as conn:
        kinds = dict(
            conn.execute(
                "SELECT table_name, table_type FROM information_schema.tables "
                "WHERE table_schema = 'main'"
            ).fetchall()
        )
    not_tables = sorted(
        name
        for name in CALIBRATION_SOURCE_RELATIONS
        if name in kinds and kinds[name] != "BASE TABLE"
    )
    if not_tables:
        raise ConfigurationError(
            "Calibration source relations must be tables: " + ", ".join(not_tables)
        )


def _existing_table_names(database_path: Path) -> set[str]:
    """Base tables only: a view standing in for a prerequisite doesn't count."""
    with open_result_database(database_path) as conn:
        rows = conn.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_type = 'BASE TABLE'"
        ).fetchall()
    return {row[0] for row in rows}


def _build_baseline_hint(database_path: Path) -> ResolutionHint:
    return ResolutionHint(
        title="Build a baseline first",
        description=(
            "Calibration reuses an existing full build's DC tables. Run one "
            "full simulation against this database before calibrating."
        ),
        steps=[
            f"planalign simulate <start>-<end> --database {database_path}",
            f"Re-run: planalign calibrate <start>-<end> --database {database_path}",
        ],
        estimated_resolution_time="11 minutes (one full build)",
    )


# ---------------------------------------------------------------------------
# Isolated database resolution (FR-006)
# ---------------------------------------------------------------------------
def resolve_calibration_database(database_path: Optional[Path]) -> Path:
    """Require an explicitly prepared, isolated calibration database.

    Workspace/API callers prepare this path from a provenance-matched completed
    run.  CLI callers must likewise name the database deliberately.  Falling
    back to ``dbt/simulation.duckdb`` made unrelated development state look like
    authoritative calibration input (issue #682).
    """
    if database_path is not None:
        resolved = Path(database_path)
        shared = (Path("dbt") / "simulation.duckdb").resolve()
        if resolved.resolve() == shared:
            raise ConfigurationError(
                "Refusing to calibrate against shared dbt/simulation.duckdb; "
                "use a scenario-isolated database with matching provenance"
            )
        return resolved
    raise ConfigurationError(
        "Calibration requires an explicit isolated database prepared from the "
        "target workspace/scenario context; shared dbt/simulation.duckdb is not "
        "a valid calibration source"
    )


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------
class CalibrationRunner:
    """Drives a fast, exact, comp-only calibration over a year range."""

    def __init__(self, run: CalibrationRun, *, threads: int = 1, verbose: bool = False):
        self.run = run
        self.threads = threads
        self.verbose = verbose
        self.database_path = resolve_calibration_database(run.database_path)
        self.baseline_costs: Dict[int, BaselineCost] = {}
        self._config = (
            load_simulation_config(run.config_path)
            if run.config_path is not None
            else load_simulation_config()
        )
        # The Python workflow schedule and dbt vars must describe one horizon.
        # An explicit CalibrationRun range is a deliberate override of the
        # loaded target config, not an independent second definition.
        self._config.simulation.start_year = run.start_year
        self._config.simulation.end_year = run.end_year
        self._apply_param_overrides(run.params)
        self._runner = DbtRunner(
            working_dir=Path("dbt"),
            threads=threads,
            verbose=verbose,
            database_path=str(self.database_path),
        )

    # -- public API -------------------------------------------------------
    def run_calibration(self) -> List[PerYearCompensationResult]:
        """Validate, guard, build the comp subgraph per year, return results."""
        verify_dc_prerequisites(self.database_path)
        warn_unreached_acquisitions(
            self._config, self.run.start_year, self.run.end_year
        )
        warn_unreached_minimum_wage_steps(
            self._config, self.run.start_year, self.run.end_year
        )
        self._ensure_projection_tables()
        self._record_run_provenance()
        self.baseline_costs = self._read_baseline_costs()
        return self._build_all_years()

    def _read_baseline_costs(self) -> Dict[int, BaselineCost]:
        """Capture pay and employer cost by year before any rebuild replaces them.

        Calibration skips the plan calculations, so the completed run it starts
        from is the only source of employer cost.
        """
        with open_result_database(self.database_path) as conn:
            columns = {
                row[0]
                for row in conn.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'fct_workforce_snapshot'"
                ).fetchall()
            }
            if not _COST_COLUMNS <= columns:
                return {}  # An older run: the estimate is simply left out.
            rows = conn.execute("""
                SELECT simulation_year,
                       SUM(prorated_annual_compensation),
                       SUM(COALESCE(employer_match_amount, 0)
                           + COALESCE(employer_core_amount, 0))
                FROM fct_workforce_snapshot
                GROUP BY simulation_year
                """).fetchall()
        return {year: BaselineCost(pay, cost) for year, pay, cost in rows}

    def _ensure_projection_tables(self) -> None:
        """Create or repair disposable prior-state sources used by shared models."""
        db_manager = DatabaseConnectionManager(db_path=self.database_path)
        try:
            EnrollmentDecisionProjection(db_manager).ensure_table()
            WorkforceStateProjection(db_manager).ensure_table()
        finally:
            db_manager.close_all()

    def _record_run_provenance(self) -> None:
        """Stamp this calibration into run_metadata (Feature 109, run_type='calibration').

        Uses a short-lived connection manager closed before dbt builds so the
        file lock is released; drift messaging is informational for calibration
        (diverging comp levers and stale DC tables are inherent to it).
        """
        db_manager = DatabaseConnectionManager(db_path=self.database_path)
        try:
            check_and_record_run(
                db_manager,
                self._config,
                start_year=self.run.start_year,
                end_year=self.run.end_year,
                run_type="calibration",
            )
        finally:
            db_manager.close_all()

    def rerun_with_params(
        self, params: CalibrationParameterSet
    ) -> List[PerYearCompensationResult]:
        """Re-tune fast-path: apply new params and rebuild the comp subgraph.

        Tuning is cumulative with ONE consistent rule: a non-None field in
        ``params`` overrides the previous value; a None field keeps it. This
        applies to every lever -- config-mutating ones (COLA/merit/growth/
        termination rates) and dbt-var ones (age distribution, comp ranges)
        alike -- so a value set in one round carries into the next unless
        explicitly changed. (Previously the two groups had opposite
        persistence semantics; see issue #381.)

        Skips the prerequisite guard (already verified) and the isolated-DB
        re-init -- used by the interactive loop (US2) and the auto-calibrator.
        """
        merged_fields = self.run.params.model_dump()
        for field, value in params.model_dump().items():
            if value is not None:
                merged_fields[field] = value
        merged = CalibrationParameterSet(**merged_fields)
        self._apply_param_overrides(merged)
        self.run = self.run.model_copy(update={"params": merged})
        return self._build_all_years()

    # -- internals --------------------------------------------------------
    def _build_all_years(self) -> List[PerYearCompensationResult]:
        # fct_compensation_growth is a full-refresh table, so each year's build
        # overwrites the prior year. Read each year's row immediately after its
        # build, before the next year overwrites it.
        self._clear_employee_year_rows()
        results: List[PerYearCompensationResult] = []
        for year in range(self.run.start_year, self.run.end_year + 1):
            self._rebuild_prior_state_projections(year)
            self._build_year(year)
            results.append(self._read_year(year))
        self._fill_yoy_growth(results)
        return results

    def _clear_employee_year_rows(self) -> None:
        """Remove the last evaluation's rows, so each one starts from the same state."""
        conn = duckdb.connect(str(self.database_path))
        try:
            for table in EMPLOYEE_YEAR_TABLES:
                conn.execute(
                    f"DELETE FROM {table} WHERE simulation_year >= ?",
                    [self.run.start_year],
                )
        finally:
            conn.close()

    def _rebuild_prior_state_projections(self, year: int) -> None:
        """Expose only year N-1 state before calibration builds year N."""
        db_manager = DatabaseConnectionManager(db_path=self.database_path)
        scenario_id = self._config.scenario_id or "default"
        plan_design_id = self._config.plan_design_id or "default"
        assignment = self._config.plan_design_assignment
        try:
            EnrollmentDecisionProjection(db_manager).rebuild(
                year,
                scenario_id=scenario_id,
                plan_design_id=None if assignment is not None else plan_design_id,
                default_plan_design_id=(
                    assignment.default_plan_design_id
                    if assignment is not None
                    else None
                ),
            )
            WorkforceStateProjection(db_manager).rebuild(
                year,
                scenario_id=scenario_id,
                plan_design_id=None if assignment is not None else plan_design_id,
            )
        finally:
            db_manager.close_all()

    @staticmethod
    def _fill_yoy_growth(results: List[PerYearCompensationResult]) -> None:
        """Populate headcount and total-compensation YoY growth (first year null)."""
        for prev, curr in zip(results, results[1:]):
            if prev.headcount:
                curr.headcount_growth_pct = (
                    (curr.headcount - prev.headcount) / prev.headcount * 100
                )
            if prev.total_compensation:
                curr.total_comp_growth_pct = (
                    (curr.total_compensation - prev.total_compensation)
                    / prev.total_compensation
                    * 100
                )

    def _apply_param_overrides(self, params: CalibrationParameterSet) -> None:
        # NOTE: target_growth_pct is the *compensation*-growth target the analyst
        # is calibrating toward -- it is used only for the per-year delta column
        # and MUST NOT be written to simulation.target_growth_rate (which is the
        # workforce/headcount growth target that sizes E077 hiring). Conflating
        # the two changes hiring counts and breaks comp exactness.
        if params.new_hire_salary_growth_rate is not None:
            self._config.new_hire["salary_growth_rate"] = (
                params.new_hire_salary_growth_rate
            )
        if params.hire_pay_ratio is not None:
            self._config.new_hire["hire_pay_ratio"] = params.hire_pay_ratio
        if params.random_seed is not None:
            self._config.simulation.random_seed = params.random_seed
        if params.cola_rate is not None:
            self._config.compensation.cola_rate = params.cola_rate
        if params.merit_budget is not None:
            self._config.compensation.merit_budget = params.merit_budget
        if self._config.compensation.raise_budget is not None:
            # A set budget drives every raise, so searched levers must move it.
            compensation = self._config.compensation
            compensation.raise_budget = (
                compensation.merit_budget + compensation.cola_rate
            )
        if params.promotion_increase is not None:
            self._config.compensation.promotion_increase = params.promotion_increase
        # workforce_growth_rate IS the headcount lever, set explicitly by the
        # analyst -- unlike target_growth_pct it is meant to change hiring.
        if params.workforce_growth_rate is not None:
            self._config.simulation.target_growth_rate = params.workforce_growth_rate
        # Core termination rates -- deterministic workforce-dynamics inputs.
        if params.total_termination_rate is not None:
            self._config.workforce.total_termination_rate = (
                params.total_termination_rate
            )
        if params.new_hire_termination_rate is not None:
            self._config.workforce.new_hire_termination_rate = (
                params.new_hire_termination_rate
            )

    def _build_year(self, year: int) -> None:
        dbt_vars = to_dbt_vars(self._config, database_path=self.database_path)
        # Override the per-level new-hire comp ranges with the Match-Census x
        # scale ranges the analyst chose, using the same dbt var the full sim
        # consumes (so the calibrated scale is directly transferable).
        if self.run.params.job_level_compensation:
            dbt_vars["job_level_compensation"] = self.run.params.job_level_compensation
        # Override the new-hire age distribution via the same dbt var the full
        # simulation consumes (int_hiring_events), replacing the seed values.
        if self.run.params.new_hire_age_distribution:
            dbt_vars["new_hire_age_distribution"] = (
                self.run.params.new_hire_age_distribution
            )
        var_errors = validate_dbt_vars(dbt_vars)
        if var_errors:
            details = "; ".join(
                f"{error['field']}: {error['message']}" for error in var_errors
            )
            raise ConfigurationError(f"Invalid exported dbt variables: {details}")
        stages = WorkflowBuilder.build_calibration_year_workflow(
            year, self.run.start_year
        )
        models = list(
            dict.fromkeys(model for stage in stages for model in stage.models)
        )
        result = self._runner.execute_command(
            ["run", "--select", *models],
            description=f"calibrate {year}",
            simulation_year=year,
            dbt_vars=dbt_vars,
            threads=self.threads,
        )
        if not result.success:
            raise ConfigurationError(
                f"Calibration build failed for {year} "
                f"(return code {result.return_code})"
            )

    def _read_year(self, year: int) -> PerYearCompensationResult:
        target = self._compensation_target()
        with open_result_database(self.database_path) as conn:
            active = self._read_growth(conn, year)
            per_head = self.run.growth_metric == "payroll_per_head"
            growth = self._read_payroll_per_head(conn, year) if per_head else active
            if year == self.run.start_year:
                growth["yoy_growth_pct"] = None
                active["yoy_growth_pct"] = None
            gap = self._read_snapshot_gap(conn, year)
            total_pay = self._read_total_pay(conn, year)
        row = self._assemble_row(year, growth, gap, target)
        row.total_pay = total_pay
        if per_head:
            row.active_avg_compensation = active["avg_compensation"]
            row.active_growth_pct = active["yoy_growth_pct"]
        return row

    def _compensation_target(self) -> Optional[float]:
        """Return the average-compensation target as a decimal rate.

        ``simulation.target_growth_rate`` is workforce/headcount growth and is
        intentionally never used here (issue #683).  The persisted UI field is
        a whole-number percent, while an explicit run parameter is a decimal.
        """
        if self.run.params.target_growth_pct is not None:
            return self.run.params.target_growth_pct
        percent = getattr(
            self._config.compensation,
            "target_compensation_growth_percent",
            None,
        )
        return float(percent) / 100.0 if percent is not None else None

    @staticmethod
    def _read_growth(conn: duckdb.DuckDBPyConnection, year: int) -> Dict[str, Any]:
        row = conn.execute(
            """
            WITH annual AS (
                SELECT simulation_year,
                       AVG(prorated_annual_compensation) AS avg_compensation,
                       COUNT(*) AS headcount,
                       SUM(prorated_annual_compensation) AS total_comp
                FROM fct_workforce_snapshot
                WHERE LOWER(employment_status) = 'active'
                  AND simulation_year IN (?, ?)
                GROUP BY simulation_year
            )
            SELECT current.avg_compensation,
                   (current.avg_compensation / NULLIF(prior.avg_compensation, 0) - 1) * 100,
                   current.headcount, current.total_comp
            FROM annual AS current
            LEFT JOIN annual AS prior
              ON prior.simulation_year = current.simulation_year - 1
            WHERE current.simulation_year = ?
            """,
            [year - 1, year, year],
        ).fetchone()
        if row is None:
            raise ConfigurationError(
                f"No active workforce snapshot rows produced for {year}"
            )
        return dict(
            zip(("avg_compensation", "yoy_growth_pct", "headcount", "total_comp"), row)
        )

    @staticmethod
    def _read_payroll_per_head(
        conn: duckdb.DuckDBPyConnection, year: int
    ) -> Dict[str, Any]:
        """Read total pay for the year divided by year-end active headcount."""
        row = conn.execute(
            """
            WITH annual AS (
                SELECT simulation_year,
                       SUM(prorated_annual_compensation) AS total_comp,
                       COUNT(*) FILTER (
                           WHERE LOWER(employment_status) = 'active'
                       ) AS headcount
                FROM fct_workforce_snapshot
                WHERE simulation_year IN (?, ?)
                GROUP BY simulation_year
            ),
            per_head AS (
                SELECT *, total_comp / NULLIF(headcount, 0) AS avg_compensation
                FROM annual
            )
            SELECT current.avg_compensation,
                   (current.avg_compensation / NULLIF(prior.avg_compensation, 0) - 1) * 100,
                   current.headcount, current.total_comp
            FROM per_head AS current
            LEFT JOIN per_head AS prior
              ON prior.simulation_year = current.simulation_year - 1
            WHERE current.simulation_year = ? AND current.headcount > 0
            """,
            [year - 1, year, year],
        ).fetchone()
        if row is None:
            raise ConfigurationError(
                f"No active workforce snapshot rows produced for {year}"
            )
        return dict(
            zip(("avg_compensation", "yoy_growth_pct", "headcount", "total_comp"), row)
        )

    @staticmethod
    def _read_total_pay(conn: duckdb.DuckDBPyConnection, year: int) -> Optional[float]:
        row = conn.execute(
            "SELECT SUM(prorated_annual_compensation) FROM fct_workforce_snapshot "
            "WHERE simulation_year = ?",
            [year],
        ).fetchone()
        return row[0] if row else None

    @staticmethod
    def _read_snapshot_gap(
        conn: duckdb.DuckDBPyConnection, year: int
    ) -> Dict[str, Any]:
        # The new-hire vs existing comparison uses FULL-YEAR-EQUIVALENT rates:
        # prorated comp for mid-year hires is mechanically ~half their rate, so
        # a prorated "gap" mostly measures hire timing, not pay policy.
        row = conn.execute(
            """
            SELECT
                AVG(full_year_equivalent_compensation) FILTER (
                    WHERE detailed_status_code = 'new_hire_active'
                      -- acquired members (#1226) carry experienced pay
                      AND acquisition_id IS NULL
                ) AS new_hire_avg,
                AVG(full_year_equivalent_compensation) FILTER (
                    WHERE detailed_status_code = 'continuous_active'
                ) AS existing_avg
            FROM fct_workforce_snapshot
            WHERE simulation_year = ?
            """,
            [year],
        ).fetchone()
        # A bare-aggregate query (no GROUP BY) always returns exactly one row.
        assert row is not None
        return {"new_hire_avg": row[0], "existing_avg": row[1]}

    @staticmethod
    def _assemble_row(
        year: int,
        growth: Dict[str, Any],
        gap: Dict[str, Any],
        target: Optional[float],
    ) -> PerYearCompensationResult:
        yoy = growth.get("yoy_growth_pct")
        # target_growth_rate is a decimal (e.g. 0.035); yoy_growth_pct is a
        # percentage (e.g. 3.6). Compare on the same scale.
        target_pct = target * 100 if target is not None else None
        delta = (
            yoy - target_pct if (yoy is not None and target_pct is not None) else None
        )
        nh = gap.get("new_hire_avg")
        ex = gap.get("existing_avg")
        return PerYearCompensationResult(
            simulation_year=year,
            avg_compensation=growth["avg_compensation"],
            yoy_growth_pct=yoy,
            target_growth_pct=target_pct,
            growth_delta_pct=delta,
            headcount=growth["headcount"],
            total_compensation=growth.get("total_comp") or 0.0,
            new_hire_avg_comp=nh,
            existing_avg_comp=ex,
            new_hire_gap=(nh - ex if (nh is not None and ex is not None) else None),
        )
