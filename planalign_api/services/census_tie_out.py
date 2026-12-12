"""Census tie-out: the census year beside the first simulated year.

A sponsor's first question is whether the model reproduces the plan year the
census describes. This service answers it for one scenario's selected Studio
run by applying one definition per metric to both sides:

* Census side: the run's archived census, i.e. the ``stg_census_data`` table
  inside ``runs/<run_id>/simulation.duckdb``. The workspace's current census
  file is never read, because it may have changed since the run.
* Simulated side: ``fct_workforce_snapshot`` for the run's first simulated year.

Both sides are first reduced to the same per-employee columns
(``_active``, ``_eligible``, ``_pay``, ``_deferral``, ``_match``, ``_core``)
for everyone on the side, then aggregated by one shared SQL statement
(``_AGGREGATE_SQL``). Counts and rates use active employees only; dollar rows
use everyone paid during the year, including people who left, so the census
total is what the sponsor actually paid:

=====================  ===================================================  ==========================================================
Metric                 Definition (both sides)                              Census column -> snapshot column
=====================  ===================================================  ==========================================================
active_headcount       Employees active at year end.                        active flag / termination date -> employment_status
eligible_count         Active employees eligible to defer at year end.      eligibility_entry_date <= as-of -> current_eligibility_status
participation_rate     Share of eligible employees deferring above 0%.      employee_deferral_rate -> current_deferral_rate if enrolled
average_deferral_rate  Mean deferral rate of eligible employees, 0 for      employee_deferral_rate -> current_deferral_rate if enrolled
                       non-participants.
total_pay              Pay earned during the year by everyone, leavers in.  employee_plan_year_compensation -> prorated_annual_compensation
employer_match         Employer match dollars for everyone, leavers in.     employer_match_contribution -> employer_match_amount
employer_core          Employer core dollars for everyone, leavers in.      employer_core_contribution -> employer_core_amount
=====================  ===================================================  ==========================================================

"Active" on the census side is the engine's starting population
(``int_baseline_workforce``): the active flag and no termination date at all,
so a row with a later termination date is not counted. The simulated side's
active employees are the snapshot's ``active`` rows.

Dollar rows sum every ``stg_census_data`` row (one per employee; the staging
model deduplicates) and every first-year ``fct_workforce_snapshot`` row (one
per employee per year, active and terminated). Census rows for people who left
before the census year are summed as given, which is normally zero pay; the
snapshot never holds them.

Census match and core amounts that Census Analysis calls impossible (negative,
or above the row's gross pay as loaded) are left out of the census total, and
the row's message gives the count (#1262). One such row would otherwise move
the value the run is compared against.

The census as-of date is the end of the census plan year, by the rule in
``dbt/macros/utils/census_plan_calendar.sql``: the run's configured
``setup.plan_year_start_date``/``plan_year_end_date`` when set (one alone
implies the other, a year apart), else Dec 31 of the census year.

"Eligible" means the census eligibility date is on or before the as-of date.
A NULL eligibility date counts as eligible, as Census Analysis does. When the
census has no eligibility dates at all, participation and average deferral use
every active employee on both sides and the eligible count reads
``not_in_census``. Averages count non-participants as 0, as Census Analysis and
DC Plan analytics do by default.

Census-year hires' partial-year pay is compared as is, not annualized: the
first simulated year's hires are partial-year on the simulated side too.

Results are cached per run database file and modification time, because a
selected run's database never changes once published.

A census column that is missing or entirely empty is ``not_in_census``. The
staging model adds absent optional columns as NULL, so "no data" (all NULL)
is distinct from "zero" (a column of 0s), which is compared normally.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal, Optional

import duckdb
import yaml

from planalign_core.census_plausibility import RULES
from planalign_core.constants import TABLE_FCT_WORKFORCE_SNAPSHOT
from planalign_orchestrator.config.simulation import (
    CompensationSettings,
    SimulationSettings,
)

from ..models.census_tie_out import (
    CensusTieOut,
    CensusTieOutRow,
    TieOutMetric,
    TieOutStatus,
    TieOutUnit,
)
from ..storage.workspace_storage import WorkspaceStorage
from .census_schema import active_filter_sql
from .current_result import CurrentResultIntegrityError
from .database_path_resolver import (
    DatabasePathResolver,
    create_api_database_path_resolver,
)
from .duckdb_access import (
    ResultDatabaseAccessError,
    open_result_database,
)

logger = logging.getLogger(__name__)

CENSUS_TABLE = "stg_census_data"

# Tolerances. Counts and dollars tie when the simulated value is within
# (base + DRIFT_SHARE * expected change) of the census value carried forward
# by the configured growth and raises. Year one rarely lands exactly on the
# configured rates (hire timing, new-hire pay mix, raise timing), so half the
# expected change is added to the band. Rates use a fixed band in points.
COUNT_TOLERANCE = 0.03  # 3% of the expected count
DOLLAR_TOLERANCE = 0.05  # 5% of the expected dollars
DRIFT_SHARE = 0.5  # plus half the expected change
PARTICIPATION_TOLERANCE = 0.05  # 5 percentage points
DEFERRAL_TOLERANCE = 0.01  # 1 percentage point
_EPSILON = 1e-9

DriftKind = Literal["none", "growth", "growth_and_raises"]

NO_RUN_REASON = (
    "This scenario has no completed Studio run, so there is no archived census "
    "to compare. Run the scenario in Studio first."
)
NO_ARCHIVED_CENSUS_REASON = (
    "This run's database has no archived census (stg_census_data), so the "
    "census it used can't be compared. Re-run the scenario to archive it."
)
NO_CENSUS_YEAR_REASON = (
    "The archived census has no usable hire dates, so its census year is unknown."
)
NO_SNAPSHOT_REASON = "This run has no simulated workforce snapshot to compare."
BAD_CONFIG_REASON = (
    "This run's archived config couldn't be read, so the expected growth, raises "
    "and plan year are unknown. Re-run the scenario to archive a valid config."
)
UNREADABLE_DATABASE_REASON = (
    "This run's database couldn't be opened, so the census can't be compared. "
    "Try again once nothing else has it open."
)
INTEGRITY_REASON = (
    "This scenario's selected run failed an integrity check, so the census "
    "can't be compared. Re-run the scenario."
)
SCOPE_NOTE = "Meaningful only for a scenario that models the current plan."


@dataclass(frozen=True)
class _MetricSpec:
    """How one tie-out row is defined, measured and explained."""

    metric: TieOutMetric
    label: str
    unit: TieOutUnit
    definition: str
    census_column: Optional[str]  # None: always available
    drift: DriftKind
    base_tolerance: float
    check: str
    missing: str


_METRICS: tuple[_MetricSpec, ...] = (
    _MetricSpec(
        "active_headcount",
        "Active headcount",
        "count",
        "Employees active at year end.",
        None,
        "growth",
        COUNT_TOLERANCE,
        "Check the growth target and that the census marks terminated "
        "employees as inactive.",
        "",
    ),
    _MetricSpec(
        "eligible_count",
        "Eligible count",
        "count",
        "Active employees eligible to defer at year end.",
        "eligibility_entry_date",
        "growth",
        COUNT_TOLERANCE,
        "Check the eligibility rule (age, service, waiting period) and the "
        "census eligibility dates.",
        "The census has no eligibility dates, so the eligible count can't be compared.",
    ),
    _MetricSpec(
        "participation_rate",
        "Participation",
        "rate",
        "Share of eligible employees deferring more than 0% at year end "
        "(every active employee when the census has no eligibility dates).",
        "employee_deferral_rate",
        "none",
        PARTICIPATION_TOLERANCE,
        "Check auto-enrollment, opt-out rates and the census deferral column.",
        "The census has no deferral rates, so participation can't be compared.",
    ),
    _MetricSpec(
        "average_deferral_rate",
        "Average deferral",
        "rate",
        "Mean deferral rate of eligible employees at year end, counting "
        "non-participants as 0%.",
        "employee_deferral_rate",
        "none",
        DEFERRAL_TOLERANCE,
        "Check the default deferral rate, auto-escalation, and that census "
        "deferral rates are fractions (0.06 for 6%).",
        "The census has no deferral rates, so average deferral can't be compared.",
    ),
    _MetricSpec(
        "total_pay",
        "Total pay",
        "dollars",
        "Pay earned during the year by everyone paid, including people who left.",
        "employee_plan_year_compensation",
        "growth_and_raises",
        DOLLAR_TOLERANCE,
        "Check that the census pay column is the year's earnings, that the "
        "census lists everyone paid during the year, including people who "
        "left, the census pay basis setting and the raise settings.",
        "The census has no pay, so total pay can't be compared.",
    ),
    _MetricSpec(
        "employer_match",
        "Employer match",
        "dollars",
        "Employer match dollars for the year, including people who left.",
        "employer_match_contribution",
        "growth_and_raises",
        DOLLAR_TOLERANCE,
        "Check the match formula, match eligibility (including any hire-date "
        "limit), and that the census lists everyone paid during the year, "
        "including people who left.",
        "The census has no employer match column, so match can't be compared.",
    ),
    _MetricSpec(
        "employer_core",
        "Employer core",
        "dollars",
        "Employer core (non-elective) dollars for the year, including people who left.",
        "employer_core_contribution",
        "growth_and_raises",
        DOLLAR_TOLERANCE,
        "Check the core contribution rate, core eligibility (including any "
        "hire-date limit), and that the census lists everyone paid during the "
        "year, including people who left.",
        "The census has no employer core column, so core can't be compared.",
    ),
)

_CENSUS_VALUE_COLUMNS = (
    "employee_plan_year_compensation",
    "employee_deferral_rate",
    "employer_match_contribution",
    "employer_core_contribution",
    "eligibility_entry_date",
)

# One aggregation for both sides; each side supplies the `pop` relation with
# every row it has. Counts and rates filter to `_active`; dollars sum everyone.
_AGGREGATE_SQL = """
    SELECT
      COUNT(*) FILTER (WHERE _active) AS active_headcount,
      COUNT(*) FILTER (WHERE _active AND _eligible) AS eligible_count,
      AVG(CASE WHEN _deferral > 0 THEN 1.0 ELSE 0.0 END)
        FILTER (WHERE _active AND _eligible) AS participation_rate,
      AVG(COALESCE(_deferral, 0))
        FILTER (WHERE _active AND _eligible) AS average_deferral_rate,
      COALESCE(SUM(_pay), 0) AS total_pay,
      COALESCE(SUM(_match), 0) AS employer_match,
      COALESCE(SUM(_core), 0) AS employer_core,
      COUNT(*) FILTER (WHERE _match_excluded) AS employer_match_excluded,
      COUNT(*) FILTER (WHERE _core_excluded) AS employer_core_excluded
    FROM pop
"""


# ---------------------------------------------------------------------------
# Pure tolerance and wording rules
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DriftAssumptions:
    """Configured change from the census to the end of the first simulated year.

    The engine starts the first simulated year from the census as it stands
    and applies one year of growth and raises, however old the census is.
    """

    growth_rate: float
    raise_rate: float


def expected_factor(drift: DriftKind, assumptions: DriftAssumptions) -> float:
    """Multiplier that carries a census value to the first simulated year."""
    if drift == "none":
        return 1.0
    yearly = 1 + assumptions.growth_rate
    if drift == "growth_and_raises":
        yearly *= 1 + assumptions.raise_rate
    return yearly


def tolerance_for(spec: _MetricSpec, expected: float, factor: float) -> float:
    """Allowed distance from the expected value, in the row's unit."""
    if spec.unit == "rate":
        return spec.base_tolerance
    return abs(expected) * (spec.base_tolerance + DRIFT_SHARE * abs(factor - 1))


def classify(simulated: float, expected: float, tolerance: float) -> TieOutStatus:
    """A row ties when the simulated value is inside the tolerance band."""
    return "ties" if abs(simulated - expected) <= tolerance + _EPSILON else "gap"


def _percent(value: float) -> str:
    return f"{value:.0%}" if abs(value) >= 0.1 else f"{value:.1%}"


def _direction(difference: float) -> str:
    return "above" if difference > 0 else "below"


def _gap_change(spec: _MetricSpec, row: CensusTieOutRow) -> str:
    """Describe how far the simulated value is from the census, in plain words."""
    difference = row.difference or 0.0
    if spec.unit == "rate":
        return f"{abs(difference) * 100:.1f} points {_direction(difference)}"
    if row.relative_difference is None:
        prefix = "$" if spec.unit == "dollars" else ""
        return f"{prefix}{abs(difference):,.0f} {_direction(difference)}"
    if abs(row.relative_difference) < _EPSILON:
        return "level with"
    return f"{_percent(abs(row.relative_difference))} {_direction(difference)}"


def tie_out_message(spec: _MetricSpec, row: CensusTieOutRow, factor: float) -> str:
    """One plain-language line: what the comparison shows and what to check."""
    if row.status == "not_in_census":
        return spec.missing
    if row.status == "ties":
        return f"{spec.label} ties to the census within the expected range."
    message = f"{spec.label} is {_gap_change(spec, row)} the census"
    if spec.drift != "none" and abs(factor - 1) > _EPSILON:
        source = "growth" if spec.drift == "growth" else "growth and raises"
        message += f", where about {factor - 1:+.0%} was expected from {source}"
    return f"{message}. {spec.check}"


def _comparison(
    spec: _MetricSpec, census: Optional[float], simulated: float, factor: float
) -> dict[str, Any]:
    """The row fields that depend on whether the census has the metric."""
    if census is None:
        return {
            "census_value": None,
            "expected_value": None,
            "difference": None,
            "relative_difference": None,
            "tolerance": None,
            "status": "not_in_census",
        }
    expected = census * factor
    tolerance = tolerance_for(spec, expected, factor)
    return {
        "census_value": census,
        "expected_value": expected,
        "difference": simulated - census,
        "relative_difference": (
            simulated / census - 1 if spec.unit != "rate" and census else None
        ),
        "tolerance": tolerance,
        "status": classify(simulated, expected, tolerance),
    }


def build_row(
    spec: _MetricSpec,
    census: Optional[float],
    simulated: float,
    assumptions: DriftAssumptions,
    excluded: int = 0,
) -> CensusTieOutRow:
    """Compare one metric and word the result.

    ``excluded`` is the number of census rows left out of the census value
    because their amount is impossible (#1262).
    """
    factor = expected_factor(spec.drift, assumptions)
    row = CensusTieOutRow(
        metric=spec.metric,
        label=spec.label,
        unit=spec.unit,
        definition=spec.definition,
        simulated_value=simulated,
        message="",
        **_comparison(spec, census, simulated, factor),
    )
    message = tie_out_message(spec, row, factor)
    if excluded:
        message += (
            f" The census total leaves out {excluded} row(s) with an "
            "impossible amount; Census Analysis shows the checks."
        )
    return row.model_copy(update={"message": message})


def source_note(
    census_file: Optional[str], census_year: int, as_of: date, first_year: int
) -> str:
    """The sentence naming what was compared; the panel and report print it."""
    if as_of == date(census_year, 12, 31):
        period = f"census year {census_year}"
    else:
        period = f"census plan year ending {as_of:%B} {as_of.day}, {as_of.year}"
    return (
        f"Compares {census_file or 'the archived census'} ({period}) with "
        f"{first_year}, the first simulated year, allowing for one year of the "
        f"configured growth and raises. {SCOPE_NOTE}"
    )


# ---------------------------------------------------------------------------
# Run inputs
# ---------------------------------------------------------------------------


def load_run_config(config_path: Optional[Path]) -> dict[str, Any]:
    """Read the run's archived config.yaml (empty when the run has none)."""
    if config_path is None or not config_path.is_file():
        logger.warning("Run has no archived config; using default growth and raises")
        return {}
    loaded = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    return loaded if isinstance(loaded, dict) else {}


def drift_assumptions(config: dict[str, Any]) -> DriftAssumptions:
    """One year of the growth and raises the run was configured with.

    Raises are COLA plus merit (a raise budget, when set, replaces both, as in
    the engine). Promotions and new-hire pay mix fall inside the tolerance.
    """
    simulation = config.get("simulation") or {}
    default_growth = SimulationSettings.model_fields["target_growth_rate"].default
    growth = float(simulation.get("target_growth_rate", default_growth))
    compensation = CompensationSettings.model_validate(
        dict(config.get("compensation") or {})
    )
    return DriftAssumptions(
        growth_rate=growth,
        raise_rate=compensation.cola_rate + compensation.merit_budget,
    )


def census_file_name(config: dict[str, Any]) -> Optional[str]:
    """The census file name the run was configured with (name only)."""
    path = (config.get("setup") or {}).get("census_parquet_path")
    return Path(str(path)).name if path else None


def _shift_years(day: date, years: int) -> date:
    """``day`` moved by whole years; Feb 29 lands on Feb 28, as in DuckDB."""
    try:
        return day.replace(year=day.year + years)
    except ValueError:
        return day.replace(year=day.year + years, day=28)


def plan_year_end(config: dict[str, Any]) -> Optional[date]:
    """End of the configured census plan year, or None for the calendar year.

    Mirrors ``census_plan_calendar.sql``: an end date wins; a start date alone
    ends one year later, less a day.
    """
    setup = config.get("setup") or {}
    end, start = setup.get("plan_year_end_date"), setup.get("plan_year_start_date")
    if end:
        return date.fromisoformat(str(end))
    if start:
        return _shift_years(date.fromisoformat(str(start)), 1) - timedelta(days=1)
    return None


@dataclass(frozen=True)
class _RunInputs:
    """What the tie-out needs from the run's archived config."""

    assumptions: DriftAssumptions
    census_file: Optional[str]
    plan_year_end: Optional[date]

    @classmethod
    def load(cls, config_path: Optional[Path]) -> "_RunInputs":
        """Parse the config; raises on a malformed one (the caller reports it)."""
        config = load_run_config(config_path)
        return cls(
            drift_assumptions(config), census_file_name(config), plan_year_end(config)
        )


# ---------------------------------------------------------------------------
# SQL
# ---------------------------------------------------------------------------


def _table_columns(conn: duckdb.DuckDBPyConnection, table: str) -> set[str]:
    rows = conn.execute(
        "SELECT column_name FROM information_schema.columns WHERE table_name = ?",
        [table],
    ).fetchall()
    return {str(row[0]).lower() for row in rows}


def _census_columns_with_data(
    conn: duckdb.DuckDBPyConnection, columns: set[str]
) -> set[str]:
    """Value columns present with at least one non-NULL row."""
    present = [column for column in _CENSUS_VALUE_COLUMNS if column in columns]
    if not present:
        return set()
    counts = ", ".join(f"COUNT({column})" for column in present)
    row = conn.execute(f"SELECT {counts} FROM {CENSUS_TABLE}").fetchone()
    assert row is not None
    return {column for column, count in zip(present, row) if count}


def _census_year(conn: duckdb.DuckDBPyConnection) -> Optional[int]:
    """Latest hire year holding at least 1% of rows (as stg_census_data does)."""
    row = conn.execute(f"""
        WITH hires AS (
          SELECT YEAR(TRY_CAST(employee_hire_date AS DATE)) AS hire_year,
            COUNT(*) AS n
          FROM {CENSUS_TABLE}
          GROUP BY 1
        )
        SELECT MAX(hire_year) FROM hires
        WHERE hire_year IS NOT NULL
          AND n >= GREATEST(1, (SELECT SUM(n) FROM hires) * 0.01)
        """).fetchone()
    return int(row[0]) if row and row[0] is not None else None


def _value(column: str, available: set[str], alias: str) -> str:
    if column not in available:
        return f"NULL::DOUBLE AS {alias}"
    return f"TRY_CAST({column} AS DOUBLE) AS {alias}"


def _impossible_sql(column: str, columns: set[str]) -> str:
    """Whether a row's dollar amount is one Census Analysis calls impossible.

    Uses the shared rules by ID (negative, above gross pay as loaded) so both
    reports agree on which rows these are. The above-pay rule cannot fire when
    the census has no gross pay column.
    """
    wanted = {f"negative_{column}", f"{column}_above_pay"}
    predicates = [
        f"({rule.predicate})"
        for rule in RULES
        if rule.rule_id in wanted and set(rule.columns) <= columns
    ]
    return f"COALESCE({' OR '.join(predicates)}, FALSE)" if predicates else "FALSE"


def _dollars(column: str, columns: set[str], available: set[str], alias: str) -> str:
    """A dollar column and its exclusion flag; impossible amounts become NULL."""
    if column not in available:
        return f"NULL::DOUBLE AS {alias}, FALSE AS {alias}_excluded"
    impossible = _impossible_sql(column, columns)
    return (
        f"CASE WHEN {impossible} THEN NULL "
        f"ELSE TRY_CAST({column} AS DOUBLE) END AS {alias}, "
        f"{impossible} AS {alias}_excluded"
    )


def _census_population_sql(columns: set[str], available: set[str]) -> str:
    """Census rows reduced to the shared per-employee columns."""
    eligible = (
        "(TRY_CAST(eligibility_entry_date AS DATE) IS NULL "
        "OR TRY_CAST(eligibility_entry_date AS DATE) <= $as_of)"
        if "eligibility_entry_date" in available
        else "TRUE"
    )
    # As int_baseline_workforce: any termination date leaves the starting population.
    still_employed = (
        "employee_termination_date IS NULL"
        if "employee_termination_date" in columns
        else "TRUE"
    )
    return f"""
        SELECT
          {_value("employee_plan_year_compensation", available, "_pay")},
          {_value("employee_deferral_rate", available, "_deferral")},
          {_dollars("employer_match_contribution", columns, available, "_match")},
          {_dollars("employer_core_contribution", columns, available, "_core")},
          {eligible} AS _eligible,
          ({active_filter_sql(columns)} AND {still_employed}) AS _active
        FROM {CENSUS_TABLE}
    """


def _simulated_population_sql(use_eligibility: bool) -> str:
    """First-simulated-year snapshot rows reduced to the shared columns."""
    eligible = (
        "LOWER(current_eligibility_status) = 'eligible'" if use_eligibility else "TRUE"
    )
    return f"""
        SELECT
          CAST(prorated_annual_compensation AS DOUBLE) AS _pay,
          CASE WHEN is_enrolled_flag
            THEN COALESCE(CAST(current_deferral_rate AS DOUBLE), 0) ELSE 0 END
            AS _deferral,
          CAST(employer_match_amount AS DOUBLE) AS _match,
          CAST(employer_core_amount AS DOUBLE) AS _core,
          FALSE AS _match_excluded,
          FALSE AS _core_excluded,
          {eligible} AS _eligible,
          UPPER(employment_status) = 'ACTIVE' AS _active
        FROM {TABLE_FCT_WORKFORCE_SNAPSHOT}
        WHERE simulation_year = $year
    """


def _aggregate(
    conn: duckdb.DuckDBPyConnection, population_sql: str, params: dict[str, Any]
) -> dict[str, Optional[float]]:
    cursor = conn.execute(f"WITH pop AS ({population_sql}) {_AGGREGATE_SQL}", params)
    row = cursor.fetchone()
    assert row is not None and cursor.description is not None
    names = [column[0] for column in cursor.description]
    return {
        name: float(value) if value is not None else None
        for name, value in zip(names, row)
    }


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Measured:
    census_year: int
    as_of: date
    first_year: int
    census: dict[str, Optional[float]]
    simulated: dict[str, Optional[float]]


def _measure(
    conn: duckdb.DuckDBPyConnection, configured_end: Optional[date]
) -> _Measured | str:
    """Measure both sides, or return why the tie-out is unavailable."""
    columns = _table_columns(conn, CENSUS_TABLE)
    if not columns:
        return NO_ARCHIVED_CENSUS_REASON
    if not _table_columns(conn, TABLE_FCT_WORKFORCE_SNAPSHOT):
        return NO_SNAPSHOT_REASON
    census_year = _census_year(conn)
    if census_year is None:
        return NO_CENSUS_YEAR_REASON
    first_row = conn.execute(
        f"SELECT MIN(simulation_year) FROM {TABLE_FCT_WORKFORCE_SNAPSHOT}"
    ).fetchone()
    if first_row is None or first_row[0] is None:
        return NO_SNAPSHOT_REASON
    first_year = int(first_row[0])
    as_of = configured_end or date(census_year, 12, 31)
    available = _census_columns_with_data(conn, columns)
    uses_as_of = "eligibility_entry_date" in available
    census = _aggregate(
        conn,
        _census_population_sql(columns, available),
        {"as_of": as_of} if uses_as_of else {},
    )
    simulated = _aggregate(
        conn,
        _simulated_population_sql("eligibility_entry_date" in available),
        {"year": first_year},
    )
    for spec in _METRICS:
        if spec.census_column and spec.census_column not in available:
            census[spec.metric] = None
    return _Measured(census_year, as_of, first_year, census, simulated)


@lru_cache(maxsize=32)
def _measure_file(
    path: str, mtime_ns: int, configured_end: Optional[date]
) -> _Measured | str:
    """Measure one run database; cached because a published run never changes.

    ``mtime_ns`` is part of the key only, so a rewritten file is measured again.
    Errors propagate and are not cached.
    """
    with open_result_database(path) as conn:
        return _measure(conn, configured_end)


def _available_fields(measured: _Measured, inputs: _RunInputs) -> dict[str, Any]:
    """The CensusTieOut fields for a run that could be compared."""
    rows = [
        build_row(
            spec,
            measured.census[spec.metric],
            measured.simulated[spec.metric] or 0.0,
            inputs.assumptions,
            int(measured.census.get(f"{spec.metric}_excluded") or 0),
        )
        for spec in _METRICS
    ]
    return {
        "available": True,
        "census_year": measured.census_year,
        "census_as_of_date": measured.as_of,
        "first_simulated_year": measured.first_year,
        "growth_rate": inputs.assumptions.growth_rate,
        "raise_rate": inputs.assumptions.raise_rate,
        "source_note": source_note(
            inputs.census_file,
            measured.census_year,
            measured.as_of,
            measured.first_year,
        ),
        "rows": rows,
    }


class CensusTieOutService:
    """Compare a run's archived census with its first simulated year."""

    def __init__(
        self,
        storage: WorkspaceStorage,
        db_resolver: Optional[DatabasePathResolver] = None,
    ) -> None:
        self.storage = storage
        self.db_resolver = db_resolver or create_api_database_path_resolver(storage)

    def get_tie_out(
        self, workspace_id: str, scenario_id: str, scenario_name: str
    ) -> CensusTieOut:
        """The tie-out for the scenario's selected run; never raises on bad inputs."""
        result = CensusTieOut(
            scenario_id=scenario_id, scenario_name=scenario_name, available=False
        )
        try:
            # This service opens the database itself, so skip the resolver's probe.
            resolved = self.db_resolver.resolve(
                workspace_id, scenario_id, verify_database=False
            )
        except CurrentResultIntegrityError as exc:
            logger.warning("Scenario %s result failed integrity: %r", scenario_id, exc)
            return result.model_copy(update={"unavailable_reason": INTEGRITY_REASON})
        if resolved.source != "run" or resolved.path is None:
            return result.model_copy(update={"unavailable_reason": NO_RUN_REASON})
        result = result.model_copy(update={"run_id": resolved.run_id})
        try:
            inputs = _RunInputs.load(resolved.config_path)
        except (OSError, yaml.YAMLError, ValueError, TypeError, AttributeError) as exc:
            logger.warning("Run %s config is unreadable: %r", resolved.run_id, exc)
            return result.model_copy(update={"unavailable_reason": BAD_CONFIG_REASON})
        result = result.model_copy(update={"census_file": inputs.census_file})
        try:
            path = str(resolved.path)
            measured = _measure_file(
                path, Path(path).stat().st_mtime_ns, inputs.plan_year_end
            )
        except (OSError, duckdb.IOException, ResultDatabaseAccessError) as exc:
            # Lock, missing or corrupt file, or one that refers outside itself.
            logger.warning("Run %s database is unreadable: %r", resolved.run_id, exc)
            return result.model_copy(
                update={"unavailable_reason": UNREADABLE_DATABASE_REASON}
            )
        if isinstance(measured, str):
            return result.model_copy(update={"unavailable_reason": measured})
        return result.model_copy(update=_available_fields(measured, inputs))
