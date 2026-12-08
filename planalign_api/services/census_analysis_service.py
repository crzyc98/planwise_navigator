"""Pre-simulation census analysis service.

Computes the same categories of metrics shown on the Overview / DC Plan
analytics pages (participation, savings/deferral rate, employer cost,
HCE mix) directly from the raw/staged census file, so a census can be
sanity-checked before a scenario is ever run. Also surfaces data-quality
flags that would otherwise only appear as an import failure.
"""

import csv
import logging
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Literal, Optional, Sequence

import duckdb

from ..models.census_analysis import (
    CensusAnalysisResult,
    CensusDataQualityIssue,
    CensusDeferralRateBucket,
    CensusMetrics,
    CensusSegmentMetrics,
)
from .band_service import BandService
from .census_as_of import ResolvedAsOf, resolve_as_of_date
from .census_plausibility import (
    IRS_LIMITS_SEED,
    DeferralLimits,
    census_year_from_hires,
    count_violations,
    deferral_limits_for_year,
)
from .census_schema import active_filter_sql, get_field
from .path_guard import resolve_workspace_file_path
from .sql_security import (
    CENSUS_BIRTH_DATE_COLUMNS,
    CENSUS_COMPENSATION_COLUMNS,
    CENSUS_DEFERRAL_COLUMNS,
    CENSUS_ELIGIBILITY_DATE_COLUMNS,
    CENSUS_EMPLOYER_CORE_COLUMNS,
    CENSUS_EMPLOYER_MATCH_COLUMNS,
    CENSUS_HIRE_DATE_COLUMNS,
    CENSUS_JOB_LEVEL_COLUMNS,
    CENSUS_TERMINATION_DATE_COLUMNS,
    VALID_IDENTIFIER_PATTERN,
    validate_column_name_from_set,
    validate_file_path_for_sql,
)

logger = logging.getLogger(__name__)

_DEPARTMENT_COLUMNS = frozenset({"department"})

# Census fields only the plausibility rules read, matched by schema name or alias.
_PLAUSIBILITY_ONLY_FIELDS = (
    "employee_contribution",
    "pre_tax_contribution",
    "roth_contribution",
    "after_tax_contribution",
    "employee_capped_compensation",
)


@dataclass(frozen=True)
class PlausibilityScope:
    """What the plausibility rules run with on a loaded ``census`` table."""

    columns: dict[str, str]
    """Canonical census field -> the table's column, for mapped fields only."""
    census_year: int
    limits: Optional[DeferralLimits]


def count_duplicate_id_rows(conn: duckdb.DuckDBPyConnection, id_col: str) -> int:
    """Rows beyond the first for each repeated employee ID in ``census``."""
    row = conn.execute(f"""
        SELECT COALESCE(SUM(cnt - 1), 0) FROM (
          SELECT COUNT(*) AS cnt FROM census GROUP BY {id_col} HAVING COUNT(*) > 1
        )
        """).fetchone()
    return int(row[0]) if row else 0


# Mirrors AnalyticsService._get_deferral_distribution's bucket scheme so the
# census-side histogram reads the same way as the post-simulation DC Plan one.
_DEFERRAL_BUCKET_ORDER = (
    "0%",
    "1%",
    "2%",
    "3%",
    "4%",
    "5%",
    "6%",
    "7%",
    "8%",
    "9%",
    "10%+",
)
_DEFERRAL_BUCKET_SQL = """
    CASE
      WHEN _deferral_rate IS NULL OR _deferral_rate = 0 THEN '0%'
      WHEN _deferral_rate < 0.015 THEN '1%'
      WHEN _deferral_rate < 0.025 THEN '2%'
      WHEN _deferral_rate < 0.035 THEN '3%'
      WHEN _deferral_rate < 0.045 THEN '4%'
      WHEN _deferral_rate < 0.055 THEN '5%'
      WHEN _deferral_rate < 0.065 THEN '6%'
      WHEN _deferral_rate < 0.075 THEN '7%'
      WHEN _deferral_rate < 0.085 THEN '8%'
      WHEN _deferral_rate < 0.095 THEN '9%'
      ELSE '10%+'
    END
"""


@dataclass(frozen=True)
class _AverageOptions:
    """How per-employee averages treat employees with a zero value."""

    exclude_zeros: bool
    has_deferral: bool


def _average_sql(options: _AverageOptions) -> dict[str, str]:
    """Return the average expressions for the selected zero-handling basis.

    By default every eligible employee counts, with a missing deferral rate
    treated as zero. With ``exclude_zeros`` each average only covers employees
    whose value for that measure is above zero.
    """
    total_rate = "COALESCE(_deferral_rate, 0) + _employer_contribution_rate"
    if options.exclude_zeros:
        deferral_value, deferral_where = (
            "_deferral_rate",
            "_eligible AND _deferral_rate > 0",
        )
        employer_where = "_eligible AND _employer_contribution_rate > 0"
        total_where = f"_eligible AND {total_rate} > 0"
    else:
        deferral_value, deferral_where = "COALESCE(_deferral_rate, 0)", "_eligible"
        employer_where = "_eligible"
        total_where = "_eligible AND _employer_contribution_rate IS NOT NULL"
    no_deferral = "NULL::DOUBLE"
    return {
        "avg_deferral": (
            f"AVG({deferral_value}) FILTER (WHERE {deferral_where})"
            if options.has_deferral
            else no_deferral
        ),
        "median_deferral": (
            f"MEDIAN({deferral_value}) FILTER (WHERE {deferral_where})"
            if options.has_deferral
            else no_deferral
        ),
        "avg_employer_rate": (
            f"AVG(_employer_contribution_rate) FILTER (WHERE {employer_where})"
        ),
        "avg_total_savings": f"AVG({total_rate}) FILTER (WHERE {total_where})",
    }


MAX_SEGMENTS_PER_DIMENSION = 200


def _scoped_sql(where: str) -> str:
    """Analyzed rows matching ``where``, with each one's employer contribution rate."""
    return f"""
              SELECT *,
                CASE WHEN _compensation > 0
                  THEN (_employer_match + _employer_core) / _compensation
                END AS _employer_contribution_rate
              FROM analyzed
              WHERE {where}
            """


def _metrics_select_sql(averages: _AverageOptions) -> str:
    """The aggregate list ``_metrics_from_row`` reads, in its order."""
    avg = _average_sql(averages)
    return f"""
              COUNT(*) AS employee_count,
              COUNT(*) FILTER (WHERE _eligible) AS eligible_count,
              COUNT(*) FILTER (WHERE _eligible AND _deferral_rate > 0) AS enrolled_count,
              COUNT(*) FILTER (
                WHERE _eligible AND (_deferral_rate IS NULL OR _deferral_rate = 0)
              ) AS zero_deferral_count,
              {avg["avg_deferral"]} AS avg_deferral,
              {avg["median_deferral"]} AS median_deferral,
              COALESCE(SUM(_compensation) FILTER (WHERE _eligible), 0) AS total_comp,
              COALESCE(SUM(_employer_match) FILTER (WHERE _eligible), 0) AS total_match,
              COALESCE(SUM(_employer_core) FILTER (WHERE _eligible), 0) AS total_core,
              COUNT(*) FILTER (WHERE _hce_label = 'HCE') AS hce_count,
              {avg["avg_employer_rate"]} AS avg_employer_rate,
              {avg["avg_total_savings"]} AS avg_total_savings
            """


def _metrics_from_row(row: Sequence[Any]) -> CensusMetrics:
    (
        employee_count,
        eligible_count,
        enrolled_count,
        zero_deferral_count,
        avg_deferral,
        median_deferral,
        total_comp,
        total_match,
        total_core,
        hce_count,
        avg_employer_rate,
        avg_total_savings,
    ) = row
    participation_rate = enrolled_count / eligible_count if eligible_count else None
    return CensusMetrics(
        employee_count=employee_count,
        eligible_count=eligible_count,
        enrolled_count=enrolled_count,
        participation_rate=participation_rate,
        zero_deferral_count=zero_deferral_count,
        average_deferral_rate=avg_deferral,
        median_deferral_rate=median_deferral,
        total_eligible_compensation=float(total_comp),
        total_employer_match=float(total_match),
        total_employer_core=float(total_core),
        total_employer_cost=float(total_match) + float(total_core),
        hce_count=hce_count,
        average_employer_contribution_rate=avg_employer_rate,
        average_total_savings_rate=avg_total_savings,
    )


class CensusAnalysisService:
    """Analyzes a raw census file the same way Overview/DC Plan read simulation output."""

    def __init__(
        self, workspaces_root: Path, dbt_seeds_dir: Optional[Path] = None
    ) -> None:
        self.workspaces_root = workspaces_root
        self.band_service = BandService(workspaces_root, dbt_seeds_dir)

    def analyze(
        self,
        workspace_id: str,
        file_path: str,
        as_of_date: Optional[date] = None,
        employee_status: Literal["all", "active", "terminated"] = "active",
        exclude_zeros: bool = False,
    ) -> CensusAnalysisResult:
        resolved = self._resolve_path(workspace_id, file_path)
        safe_path = validate_file_path_for_sql(
            resolved, [self.workspaces_root], context="census file"
        )

        conn = duckdb.connect(":memory:")
        try:
            self._load_file(conn, safe_path, resolved.suffix.lower())
            columns = self._census_columns(conn)

            rule_columns = self._rule_columns(columns)
            id_col = rule_columns.get("employee_id")
            birth_col = rule_columns.get("employee_birth_date")
            hire_col = rule_columns.get("employee_hire_date")
            term_col = rule_columns.get("employee_termination_date")
            comp_col = rule_columns.get("employee_gross_compensation")
            deferral_col = rule_columns.get("employee_deferral_rate")
            match_col = rule_columns.get("employer_match_contribution")
            core_col = rule_columns.get("employer_core_contribution")
            eligibility_col = self._optional_column(
                columns, CENSUS_ELIGIBILITY_DATE_COLUMNS
            )
            department_col = self._optional_column(columns, _DEPARTMENT_COLUMNS)
            job_level_col = self._optional_column(columns, CENSUS_JOB_LEVEL_COLUMNS)

            resolved_as_of = resolve_as_of_date(conn, hire_col, term_col, as_of_date)
            active_filter = self._active_filter(columns)

            total_employees = self._scalar(conn, "SELECT COUNT(*) FROM census")
            active_employees = self._scalar(
                conn, f"SELECT COUNT(*) FROM census WHERE {active_filter}"
            )

            hce_threshold = self._hce_threshold_for_year(resolved_as_of.date.year)

            population_filter = {
                "all": "1=1",
                "active": active_filter,
                "terminated": f"NOT ({active_filter})",
            }[employee_status]

            self._build_analyzed_table(
                conn,
                active_filter=population_filter,
                as_of=resolved_as_of.date,
                birth_col=birth_col,
                hire_col=hire_col,
                comp_col=comp_col,
                deferral_col=deferral_col,
                match_col=match_col,
                core_col=core_col,
                eligibility_col=eligibility_col,
                department_col=department_col,
                job_level_col=job_level_col,
                hce_threshold=hce_threshold,
            )

            averages = _AverageOptions(
                exclude_zeros=exclude_zeros, has_deferral=deferral_col is not None
            )
            overall = self._metrics_for_filter(conn, "1=1", averages)

            segments: list[CensusSegmentMetrics] = []
            available_dimensions: list[str] = []

            if department_col:
                segments.extend(
                    self._segment_by_column(conn, "department", "_department", averages)
                )
                available_dimensions.append("department")
            if job_level_col:
                segments.extend(
                    self._segment_by_column(conn, "job_level", "_job_level", averages)
                )
                available_dimensions.append("job_level")
            if birth_col:
                segments.extend(
                    self._segment_by_bands(
                        conn, "age_band", "_age", self._age_bands(), averages
                    )
                )
                available_dimensions.append("age_band")
            if hire_col:
                segments.extend(
                    self._segment_by_bands(
                        conn, "tenure_band", "_tenure", self._tenure_bands(), averages
                    )
                )
                available_dimensions.append("tenure_band")
            if hce_threshold is not None and comp_col:
                segments.extend(
                    self._segment_by_column(conn, "hce_status", "_hce_label", averages)
                )
                available_dimensions.append("hce_status")

            if hce_threshold is None or comp_col is None:
                for metrics in [overall, *segments]:
                    metrics.hce_count = None

            data_quality_issues = self._data_quality_issues(
                conn,
                columns=columns,
                id_col=id_col,
                birth_col=birth_col,
                hire_col=hire_col,
                comp_col=comp_col,
            )
            data_quality_issues.extend(
                self._plausibility_issues(
                    conn, self.plausibility_scope(conn, rule_columns, resolved_as_of)
                )
            )

            deferral_distribution = (
                self._deferral_distribution(conn) if deferral_col else []
            )

            return CensusAnalysisResult(
                **self._workforce_rates(conn, hire_col, term_col, resolved_as_of.date),
                match_receipt_rate=(
                    self._receipt_rate(conn, "_employer_match") if match_col else None
                ),
                core_receipt_rate=(
                    self._receipt_rate(conn, "_employer_core") if core_col else None
                ),
                total_employees=total_employees,
                active_employees=active_employees,
                overall=overall,
                exclude_zeros=exclude_zeros,
                segments=segments,
                available_segment_dimensions=available_dimensions,
                deferral_rate_distribution=deferral_distribution,
                data_quality_issues=data_quality_issues,
                as_of_date=resolved_as_of.date,
                as_of_date_source=resolved_as_of.source,
                hce_compensation_threshold=hce_threshold,
                source_file=Path(file_path).name,
                message=self._message(overall, comp_col, deferral_col),
            )
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # File / column resolution
    # ------------------------------------------------------------------

    def _resolve_path(self, workspace_id: str, file_path: str) -> Path:
        resolved = resolve_workspace_file_path(
            self.workspaces_root, workspace_id, file_path
        )
        if not resolved.exists():
            raise ValueError(f"File not found: {file_path}")
        return resolved

    def _load_file(
        self, conn: duckdb.DuckDBPyConnection, safe_path: str, suffix: str
    ) -> None:
        if suffix == ".parquet":
            conn.execute(
                f"CREATE TABLE census AS SELECT * FROM read_parquet('{safe_path}')"
            )
        elif suffix == ".csv":
            conn.execute(
                f"CREATE TABLE census AS SELECT * FROM read_csv('{safe_path}', header=true, auto_detect=true)"
            )
        else:
            raise ValueError(
                f"Unsupported file type: {suffix}. Expected .csv or .parquet"
            )

    def _census_columns(self, conn: duckdb.DuckDBPyConnection) -> set[str]:
        return {
            row[0].lower()
            for row in conn.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_name = 'census'"
            ).fetchall()
        }

    def _optional_column(
        self, existing: set[str], allowed: frozenset[str]
    ) -> Optional[str]:
        preferred = sorted(
            allowed, key=lambda col: (not col.startswith("employee_"), col)
        )
        column = next((col for col in preferred if col in existing), None)
        if column is None:
            return None
        return validate_column_name_from_set(column, set(allowed), "census column")

    def _active_filter(self, columns: set[str]) -> str:
        return active_filter_sql(columns)

    def _age_bands(self):
        try:
            return self.band_service.read_bands_from_csv("age")
        except (FileNotFoundError, ValueError):
            return []

    def _tenure_bands(self):
        try:
            return self.band_service.read_bands_from_csv("tenure")
        except (FileNotFoundError, ValueError):
            return []

    def _hce_threshold_for_year(self, year: int) -> Optional[float]:
        if not IRS_LIMITS_SEED.exists():
            return None
        best: Optional[tuple[int, float]] = None
        try:
            with open(IRS_LIMITS_SEED, "r", newline="") as f:
                for row in csv.DictReader(f):
                    row_year = int(row["limit_year"])
                    threshold = float(row["hce_compensation_threshold"])
                    if row_year <= year and (best is None or row_year > best[0]):
                        best = (row_year, threshold)
        except (KeyError, ValueError, OSError):
            return None
        return best[1] if best else None

    # ------------------------------------------------------------------
    # Analysis table construction
    # ------------------------------------------------------------------

    def _build_analyzed_table(
        self,
        conn: duckdb.DuckDBPyConnection,
        *,
        active_filter: str,
        as_of: date,
        birth_col: Optional[str],
        hire_col: Optional[str],
        comp_col: Optional[str],
        deferral_col: Optional[str],
        match_col: Optional[str],
        core_col: Optional[str],
        eligibility_col: Optional[str],
        department_col: Optional[str],
        job_level_col: Optional[str],
        hce_threshold: Optional[float],
    ) -> None:
        # Named parameters ($as_of) avoid having to track positional `?` order
        # across a variable number of optional column expressions.
        age_expr = (
            f"FLOOR(DATEDIFF('day', TRY_CAST({birth_col} AS DATE), $as_of::DATE) / 365.25)"
            if birth_col
            else "NULL"
        )
        tenure_expr = (
            f"FLOOR(DATEDIFF('day', TRY_CAST({hire_col} AS DATE), $as_of::DATE) / 365.25)"
            if hire_col
            else "NULL"
        )
        comp_expr = f"TRY_CAST({comp_col} AS DOUBLE)" if comp_col else "NULL"
        deferral_expr = (
            f"TRY_CAST({deferral_col} AS DOUBLE)" if deferral_col else "NULL"
        )
        match_expr = (
            f"COALESCE(TRY_CAST({match_col} AS DOUBLE), 0)" if match_col else "0"
        )
        core_expr = f"COALESCE(TRY_CAST({core_col} AS DOUBLE), 0)" if core_col else "0"
        department_expr = f"{department_col}" if department_col else "NULL"
        job_level_expr = (
            f"CAST({job_level_col} AS VARCHAR)" if job_level_col else "NULL"
        )
        hce_expr = (
            f"CASE WHEN {comp_expr} IS NULL THEN NULL "
            f"WHEN {comp_expr} >= {hce_threshold} THEN 'HCE' ELSE 'NHCE' END"
            if (hce_threshold is not None and comp_col)
            else "NULL::VARCHAR"
        )
        eligible_expr = (
            f"(TRY_CAST({eligibility_col} AS DATE) IS NULL "
            f"OR TRY_CAST({eligibility_col} AS DATE) <= $as_of::DATE)"
            if eligibility_col
            else "TRUE"
        )

        conn.execute(
            f"""
            CREATE TABLE analyzed AS
            SELECT
              {age_expr} AS _age,
              {tenure_expr} AS _tenure,
              {comp_expr} AS _compensation,
              {deferral_expr} AS _deferral_rate,
              {match_expr} AS _employer_match,
              {core_expr} AS _employer_core,
              {department_expr} AS _department,
              {job_level_expr} AS _job_level,
              {hce_expr} AS _hce_label,
              ({eligible_expr}) AS _eligible
            FROM census
            WHERE {active_filter}
            """,
            {"as_of": as_of},
        )

    # ------------------------------------------------------------------
    # Metrics
    # ------------------------------------------------------------------

    def _metrics_for_filter(
        self, conn: duckdb.DuckDBPyConnection, where: str, averages: _AverageOptions
    ) -> CensusMetrics:
        row = conn.execute(f"""
            WITH scoped AS ({_scoped_sql(where)})
            SELECT {_metrics_select_sql(averages)}
            FROM scoped
            """).fetchone()
        assert row is not None
        return _metrics_from_row(row)

    def _segment_by_column(
        self,
        conn: duckdb.DuckDBPyConnection,
        dimension: str,
        column: str,
        averages: _AverageOptions,
    ) -> list[CensusSegmentMetrics]:
        """One grouped scan for every value of ``column``, ordered by value.

        At most ``MAX_SEGMENTS_PER_DIMENSION`` values are kept, the largest by
        headcount; the rest are left out of the breakdown.
        """
        rows = conn.execute(f"""
            WITH scoped AS ({_scoped_sql(f"{column} IS NOT NULL")})
            SELECT {column} AS _segment_value, {_metrics_select_sql(averages)}
            FROM scoped
            GROUP BY 1
            ORDER BY 1
            """).fetchall()
        if len(rows) > MAX_SEGMENTS_PER_DIMENSION:
            largest = sorted(range(len(rows)), key=lambda i: -rows[i][1])
            keep = set(largest[:MAX_SEGMENTS_PER_DIMENSION])
            rows = [row for i, row in enumerate(rows) if i in keep]
        return [
            CensusSegmentMetrics(
                dimension=dimension,
                value=str(row[0]),
                **_metrics_from_row(row[1:]).model_dump(),
            )
            for row in rows
        ]

    def _segment_by_bands(
        self,
        conn: duckdb.DuckDBPyConnection,
        dimension: str,
        column: str,
        bands,
        averages: _AverageOptions,
    ) -> list[CensusSegmentMetrics]:
        result = []
        for band in bands:
            where = f"{column} >= {band.min_value} AND {column} < {band.max_value}"
            metrics = self._metrics_for_filter(conn, where, averages)
            if metrics.employee_count == 0:
                continue
            result.append(
                CensusSegmentMetrics(
                    dimension=dimension, value=band.band_label, **metrics.model_dump()
                )
            )
        return result

    def _deferral_distribution(
        self, conn: duckdb.DuckDBPyConnection
    ) -> list[CensusDeferralRateBucket]:
        rows = conn.execute(f"""
            SELECT {_DEFERRAL_BUCKET_SQL} AS bucket, COUNT(*) AS cnt
            FROM analyzed
            WHERE _eligible
            GROUP BY 1
            """).fetchall()
        counts = {bucket: count for bucket, count in rows}
        total = sum(counts.values())
        return [
            CensusDeferralRateBucket(
                bucket=bucket,
                count=counts.get(bucket, 0),
                percentage=(
                    round(counts.get(bucket, 0) / total * 100, 2) if total else 0.0
                ),
            )
            for bucket in _DEFERRAL_BUCKET_ORDER
        ]

    # ------------------------------------------------------------------
    # Data quality
    # ------------------------------------------------------------------

    def _data_quality_issues(
        self,
        conn: duckdb.DuckDBPyConnection,
        *,
        columns: set[str],
        id_col: Optional[str],
        birth_col: Optional[str],
        hire_col: Optional[str],
        comp_col: Optional[str],
    ) -> list[CensusDataQualityIssue]:
        issues: list[CensusDataQualityIssue] = []

        required = [
            ("employee_id", id_col, "employee ID"),
            ("employee_birth_date", birth_col, "birth date"),
            ("employee_hire_date", hire_col, "hire date"),
            ("employee_gross_compensation", comp_col, "compensation"),
        ]
        for field_name, col, label in required:
            if col is None:
                issues.append(
                    CensusDataQualityIssue(
                        issue_type="missing_required_field",
                        field=field_name,
                        severity="error",
                        count=self._scalar(conn, "SELECT COUNT(*) FROM census"),
                        message=f"No {label} column found in census.",
                    )
                )
                continue
            null_count = self._scalar(
                conn, f"SELECT COUNT(*) FROM census WHERE {col} IS NULL"
            )
            if null_count:
                issues.append(
                    CensusDataQualityIssue(
                        issue_type="missing_required_field",
                        field=field_name,
                        severity="error",
                        count=null_count,
                        message=f"{null_count} row(s) missing {label}.",
                    )
                )

        if id_col:
            dupe_count = count_duplicate_id_rows(conn, id_col)
            if dupe_count:
                issues.append(
                    CensusDataQualityIssue(
                        issue_type="duplicate_employee_id",
                        field="employee_id",
                        severity="error",
                        count=dupe_count,
                        message=f"{dupe_count} duplicate employee_id row(s) found.",
                    )
                )

        if birth_col:
            unparseable = self._scalar(
                conn,
                f"SELECT COUNT(*) FROM census WHERE {birth_col} IS NOT NULL AND TRY_CAST({birth_col} AS DATE) IS NULL",
            )
            if unparseable:
                issues.append(
                    CensusDataQualityIssue(
                        issue_type="unparseable_date",
                        field="employee_birth_date",
                        severity="warning",
                        count=unparseable,
                        message=f"{unparseable} row(s) have a birth date that could not be parsed.",
                    )
                )

        if hire_col:
            unparseable = self._scalar(
                conn,
                f"SELECT COUNT(*) FROM census WHERE {hire_col} IS NOT NULL AND TRY_CAST({hire_col} AS DATE) IS NULL",
            )
            if unparseable:
                issues.append(
                    CensusDataQualityIssue(
                        issue_type="unparseable_date",
                        field="employee_hire_date",
                        severity="warning",
                        count=unparseable,
                        message=f"{unparseable} row(s) have a hire date that could not be parsed.",
                    )
                )

        return issues

    def _schema_columns(
        self, existing: set[str], fields: tuple[str, ...]
    ) -> dict[str, str]:
        """Resolve census fields by schema name first, then by alias."""
        resolved: dict[str, str] = {}
        for name in fields:
            definition = get_field(name)
            assert definition is not None, name
            # Aliases such as "415_limit" aren't plain SQL identifiers.
            allowed = tuple(
                col
                for col in (name, *definition.aliases)
                if VALID_IDENTIFIER_PATTERN.fullmatch(col)
            )
            column = next((col for col in allowed if col in existing), None)
            if column is not None:
                resolved[name] = column
        return resolved

    def _plausibility_year(
        self,
        conn: duckdb.DuckDBPyConnection,
        hire_col: Optional[str],
        as_of: ResolvedAsOf,
    ) -> int:
        """The census year the plausibility rules measure against.

        An inferred as-of date follows the latest date in the file, so one
        mistyped future hire would move it; infer the year the engine's way.
        """
        if as_of.source == "provided" or hire_col is None:
            return as_of.date.year
        return census_year_from_hires(conn, "census", hire_col) or as_of.date.year

    def _rule_columns(self, columns: set[str]) -> dict[str, str]:
        """Canonical census field -> ``census`` column, for the fields found.

        The one place ``analyze`` and the import wizard resolve these fields.
        """
        candidates = {
            "employee_id": "employee_id" if "employee_id" in columns else None,
            "employee_birth_date": self._optional_column(
                columns, CENSUS_BIRTH_DATE_COLUMNS
            ),
            "employee_hire_date": self._optional_column(
                columns, CENSUS_HIRE_DATE_COLUMNS
            ),
            "employee_termination_date": self._optional_column(
                columns, CENSUS_TERMINATION_DATE_COLUMNS
            ),
            "employee_gross_compensation": self._optional_column(
                columns, CENSUS_COMPENSATION_COLUMNS
            ),
            "employee_deferral_rate": self._optional_column(
                columns, CENSUS_DEFERRAL_COLUMNS
            ),
            "employer_match_contribution": self._optional_column(
                columns, CENSUS_EMPLOYER_MATCH_COLUMNS
            ),
            "employer_core_contribution": self._optional_column(
                columns, CENSUS_EMPLOYER_CORE_COLUMNS
            ),
            **self._schema_columns(columns, _PLAUSIBILITY_ONLY_FIELDS),
        }
        return {name: col for name, col in candidates.items() if col is not None}

    def plausibility_columns(self, conn: duckdb.DuckDBPyConnection) -> dict[str, str]:
        """Rule columns of a loaded ``census`` table, resolved as ``analyze`` does."""
        return self._rule_columns(self._census_columns(conn))

    def plausibility_scope(
        self,
        conn: duckdb.DuckDBPyConnection,
        columns: dict[str, str],
        as_of: Optional[ResolvedAsOf] = None,
    ) -> PlausibilityScope:
        """The census year and limits the rules run with, as ``analyze`` sets them.

        ``as_of`` defaults to the date ``analyze`` infers when none is given,
        so the import wizard's counts match Census Analysis. Raises
        ValueError when no hire or termination date can set the year.
        """
        hire_col = columns.get("employee_hire_date")
        if as_of is None:
            as_of = resolve_as_of_date(
                conn, hire_col, columns.get("employee_termination_date")
            )
        year = self._plausibility_year(conn, hire_col, as_of)
        return PlausibilityScope(
            columns, year, deferral_limits_for_year(year, IRS_LIMITS_SEED)
        )

    def _plausibility_issues(
        self, conn: duckdb.DuckDBPyConnection, scope: PlausibilityScope
    ) -> list[CensusDataQualityIssue]:
        """Cross-field checks shared with the import wizard and the engine."""
        return [
            CensusDataQualityIssue(
                issue_type=result.rule.issue_type,
                field=result.rule.field,
                severity=result.rule.severity,
                count=result.count,
                message=result.rule.format_message(result.count),
            )
            for result in count_violations(
                conn, "census", scope.columns, scope.census_year, scope.limits
            )
            if result.count
        ]

    def _scalar(self, conn: duckdb.DuckDBPyConnection, sql: str):
        row = conn.execute(sql).fetchone()
        return row[0] if row and row[0] is not None else 0

    def _receipt_rate(
        self, conn: duckdb.DuckDBPyConnection, column: str
    ) -> Optional[float]:
        row = conn.execute(
            f"SELECT AVG(CASE WHEN {column} > 0 THEN 1.0 ELSE 0.0 END) "
            "FROM analyzed WHERE _eligible"
        ).fetchone()
        assert row is not None
        return row[0]

    def _workforce_rates(
        self,
        conn: duckdb.DuckDBPyConnection,
        hire_col: Optional[str],
        term_col: Optional[str],
        as_of: date,
    ) -> dict[str, date | float | None]:
        """Trailing-year events divided by mean endpoint headcount, full census."""
        start_row = conn.execute(
            "SELECT CAST(?::DATE - INTERVAL '1 year' AS DATE)", [as_of]
        ).fetchone()
        assert start_row is not None
        start = start_row[0]
        result: dict[str, date | float | None] = {"workforce_rate_start": start}
        if not hire_col or not term_col:
            return result
        row = conn.execute(
            f"""
            WITH dates AS (
              SELECT TRY_CAST({hire_col} AS DATE) AS hire,
                TRY_CAST({term_col} AS DATE) AS term,
                {term_col} IS NOT NULL AND TRIM(CAST({term_col} AS VARCHAR)) != '' AS has_term
              FROM census
            )
            SELECT
              COUNT(*) FILTER (WHERE hire IS NULL OR (has_term AND term IS NULL) OR term < hire),
              COUNT(*) FILTER (WHERE hire <= $start AND (term IS NULL OR term > $start)),
              COUNT(*) FILTER (WHERE hire <= $end AND (term IS NULL OR term > $end)),
              COUNT(*) FILTER (WHERE hire > $start AND hire <= $end),
              COUNT(*) FILTER (WHERE term > $start AND term <= $end)
            FROM dates
        """,
            {"start": start, "end": as_of},
        ).fetchone()
        assert row is not None
        if row[0]:
            return result
        average = (row[1] + row[2]) / 2
        result.update(
            workforce_average_headcount=average,
            new_hire_rate=row[3] / average if average else None,
            termination_rate=row[4] / average if average else None,
        )
        return result

    def _message(
        self,
        overall: CensusMetrics,
        comp_col: Optional[str],
        deferral_col: Optional[str],
    ) -> Optional[str]:
        if overall.employee_count == 0:
            return "No employees found in the selected population."
        if deferral_col is None:
            return "Census has no deferral rate column; participation and savings-rate metrics are unavailable."
        if comp_col is None:
            return "Census has no compensation column; cost and compensation metrics are unavailable."
        return None
