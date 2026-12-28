"""Snapshot queries for executive report slides (workforce, behavior, forfeitures).

Reads directly from a scenario's already-resolved DuckDB database using read-only
connections so slide figures match Cost Comparison and Workforce Analytics.
All queries degrade gracefully on minimal or legacy schemas by returning ``None``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from decimal import Decimal
import logging
from pathlib import Path
from typing import Any

import duckdb

from planalign_api.services.analytics_service import DEFERRAL_BUCKET_ORDER
from planalign_api.models.employer_cost import (
    POLICY_REDUCES_EMPLOYER_COST,
    ForfeiturePolicy,
)
from planalign_api.models.report import (
    ReportBaselineBehavior,
    ReportCohort,
    ReportDeferralBucket,
    ReportModelingInputs,
)
from planalign_api.models.vesting import VestingScheduleConfig, VestingScheduleType
from planalign_api.services.cohort import cohort_predicate
from planalign_api.services.duckdb_access import open_result_database
from planalign_api.services.employer_cost_service import build_employer_cost_offsets
from planalign_api.services.vesting_service import (
    SCHEDULE_INFO,
    empty_cohort_years,
    project_forfeitures_for_connection,
)

logger = logging.getLogger(__name__)

POLICY_LABELS: dict[ForfeiturePolicy, str] = {
    ForfeiturePolicy.OFFSET_EMPLOYER_CONTRIBUTIONS: "Offset employer contributions",
    ForfeiturePolicy.PAY_PLAN_EXPENSES: "Pay plan expenses",
    ForfeiturePolicy.REALLOCATE_TO_PARTICIPANTS: "Reallocate to participants",
}

_ACTIVE_PREDICATE = "UPPER(COALESCE(employment_status, '')) LIKE '%ACTIVE%'"
_TERM_PREDICATE = "UPPER(COALESCE(employment_status, '')) LIKE '%TERMINAT%'"


@dataclass(frozen=True)
class YearHeadcountComp:
    """Active/terminated headcount and compensation for one simulated year."""

    year: int
    active_headcount: int
    terminated_headcount: int
    total_compensation: float
    capped_compensation: float


@dataclass(frozen=True)
class ForfeitureYearOffset:
    """Recognized forfeiture offset and net employer cost for one year."""

    year: int
    forfeiture_offset: float | None
    net_employer_cost: float | None
    cohort_empty: bool = False


def _cohort_sql(cohort: ReportCohort, first_year: int | None) -> str:
    """The shared cohort filter; an empty snapshot has no first year and no filter."""
    return "" if first_year is None else cohort_predicate(cohort, first_year)


def _where_clause(*predicates: str) -> str:
    parts = [p for p in predicates if p]
    return f"WHERE {' AND '.join(parts)}" if parts else ""


def _resolve_first_year(conn: duckdb.DuckDBPyConnection) -> int | None:
    row = conn.execute(
        "SELECT MIN(simulation_year) FROM fct_workforce_snapshot"
    ).fetchone()
    return int(row[0]) if row and row[0] is not None else None


def read_year_headcount_comp(
    database_path: Path, cohort: ReportCohort = "all"
) -> dict[int, YearHeadcountComp]:
    """Active/terminated counts and total/capped pay by simulation year."""
    try:
        with open_result_database(str(database_path)) as conn:
            first_year = _resolve_first_year(conn)
            where = _where_clause(_cohort_sql(cohort, first_year))
            rows = conn.execute(f"""
                SELECT
                    s.simulation_year,
                    SUM(CASE WHEN {_ACTIVE_PREDICATE} THEN 1 ELSE 0 END),
                    SUM(CASE WHEN {_TERM_PREDICATE} THEN 1 ELSE 0 END),
                    COALESCE(SUM(s.prorated_annual_compensation), 0),
                    COALESCE(SUM(LEAST(
                        COALESCE(s.prorated_annual_compensation, 0),
                        COALESCE(irs.compensation_limit, s.prorated_annual_compensation, 0)
                    )), 0)
                FROM fct_workforce_snapshot AS s
                LEFT JOIN config_irs_limits AS irs
                    ON irs.limit_year = s.simulation_year
                {where}
                GROUP BY s.simulation_year
                ORDER BY s.simulation_year
                """).fetchall()
    except duckdb.Error as exc:
        logger.debug("Headcount/comp query unavailable for %s: %s", database_path, exc)
        return {}
    return {
        int(year): YearHeadcountComp(
            year=int(year),
            active_headcount=int(active or 0),
            terminated_headcount=int(term or 0),
            total_compensation=float(comp or 0.0),
            capped_compensation=float(capped or 0.0),
        )
        for year, active, term, comp, capped in rows
    }


def _deferral_buckets(
    conn: duckdb.DuckDBPyConnection, year: int, cohort_pred: str
) -> list[ReportDeferralBucket]:
    where = _where_clause(
        f"simulation_year = {int(year)}", _ACTIVE_PREDICATE, cohort_pred
    )
    rows = conn.execute(f"""
        SELECT
            CASE
                WHEN current_deferral_rate IS NULL OR current_deferral_rate = 0 THEN '0%'
                WHEN current_deferral_rate < 0.015 THEN '1%'
                WHEN current_deferral_rate < 0.025 THEN '2%'
                WHEN current_deferral_rate < 0.035 THEN '3%'
                WHEN current_deferral_rate < 0.045 THEN '4%'
                WHEN current_deferral_rate < 0.055 THEN '5%'
                WHEN current_deferral_rate < 0.065 THEN '6%'
                WHEN current_deferral_rate < 0.075 THEN '7%'
                WHEN current_deferral_rate < 0.085 THEN '8%'
                WHEN current_deferral_rate < 0.095 THEN '9%'
                ELSE '10%+'
            END AS bucket,
            COUNT(*) AS cnt
        FROM fct_workforce_snapshot
        {where}
        GROUP BY bucket
        """).fetchall()
    counts = {str(bucket): int(cnt) for bucket, cnt in rows}
    total = sum(counts.values())
    if total == 0:
        return []
    return [
        ReportDeferralBucket(
            bucket=bucket,
            count=counts.get(bucket, 0),
            percentage=round(counts.get(bucket, 0) / total * 100.0, 1),
        )
        for bucket in DEFERRAL_BUCKET_ORDER
    ]


def read_baseline_behavior(
    database_path: Path,
    match_threshold_pct: float | None,
    cohort: ReportCohort = "all",
) -> ReportBaselineBehavior | None:
    """First-year plan behavior KPIs and active deferral distribution."""
    try:
        with open_result_database(str(database_path)) as conn:
            year = _resolve_first_year(conn)
            if year is None:
                return None
            cohort_pred = _cohort_sql(cohort, year)
            where = _where_clause(f"simulation_year = {int(year)}", cohort_pred)
            threshold_dec = (
                match_threshold_pct / 100.0
                if match_threshold_pct is not None and match_threshold_pct > 0
                else None
            )
            threshold_expr = (
                f"SUM(CASE WHEN COALESCE(current_deferral_rate, 0) >= {threshold_dec:.6f} "
                "THEN 1 ELSE 0 END)"
                if threshold_dec is not None
                else "NULL"
            )
            row = conn.execute(f"""
                SELECT
                    COUNT(*) AS total_cnt,
                    SUM(CASE WHEN {_TERM_PREDICATE} THEN 1 ELSE 0 END) AS term_cnt,
                    SUM(CASE WHEN EXTRACT(YEAR FROM employee_hire_date) = {int(year)}
                        THEN 1 ELSE 0 END) AS hire_cnt,
                    COALESCE(SUM(prorated_annual_contributions), 0) AS ee_contrib,
                    COALESCE(SUM(employer_match_amount), 0) AS er_match,
                    COALESCE(SUM(employer_core_amount), 0) AS er_core,
                    COALESCE(SUM(prorated_annual_compensation), 0) AS total_comp,
                    SUM(CASE WHEN COALESCE(employer_core_amount, 0) > 0 THEN 1 ELSE 0 END) AS core_cnt,
                    SUM(CASE WHEN COALESCE(employer_match_amount, 0) > 0 THEN 1 ELSE 0 END) AS match_cnt,
                    {threshold_expr} AS threshold_cnt
                FROM fct_workforce_snapshot
                {where}
                """).fetchone()
            buckets = _deferral_buckets(conn, year, cohort_pred)
    except duckdb.Error as exc:
        logger.debug("Baseline behavior query unavailable: %s", exc)
        return None
    if not row or not row[0]:
        return None
    (
        total_cnt,
        term_cnt,
        hire_cnt,
        ee_contrib,
        er_match,
        er_core,
        total_comp,
        core_cnt,
        match_cnt,
        threshold_cnt,
    ) = row
    total = int(total_cnt)
    er_total = float(er_match or 0) + float(er_core or 0)
    total_pay = float(total_comp or 0)
    avg_total_rate = (
        round((float(ee_contrib or 0) + er_total) / total_pay * 100.0, 1)
        if total_pay > 0
        else None
    )
    pct_threshold = (
        round(int(threshold_cnt) / total * 100.0, 1)
        if threshold_cnt is not None
        else None
    )
    return ReportBaselineBehavior(
        reference_year=year,
        average_total_savings_rate_pct=avg_total_rate,
        new_hire_rate_pct=round(int(hire_cnt or 0) / total * 100.0, 1),
        termination_rate_pct=round(int(term_cnt or 0) / total * 100.0, 1),
        total_employer_contribution=er_total,
        employer_match_contribution=float(er_match or 0),
        employer_core_contribution=float(er_core or 0),
        pct_receiving_core=round(int(core_cnt or 0) / total * 100.0, 1),
        pct_receiving_match=round(int(match_cnt or 0) / total * 100.0, 1),
        pct_at_or_above_match_threshold=pct_threshold,
        match_threshold_pct=match_threshold_pct,
        deferral_distribution=buckets,
        source_note=f"Based on {year} anchor snapshot (active and terminated employees).",
    )


def _as_pct(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    return round(val * 100.0 if abs(val) <= 1.0 else val, 2)


def _sub_map(cfg: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    val = cfg.get(key)
    return val if isinstance(val, Mapping) else {}


def _pct_or_percent_key(
    mapping: Mapping[str, Any], decimal_key: str, percent_key: str
) -> float | None:
    if mapping.get(decimal_key) is not None:
        return _as_pct(mapping.get(decimal_key))
    raw_pct = mapping.get(percent_key)
    if raw_pct is None or isinstance(raw_pct, bool):
        return None
    try:
        return round(float(raw_pct), 2)
    except (TypeError, ValueError):
        return None


def _config_assumptions(
    config: Mapping[str, Any] | None,
) -> tuple[float | None, float | None, float | None]:
    """Read workforce growth, pay growth, and termination rate from engine config.

    Mirrors ``CompensationSettings.normalize_percent_fields`` and
    ``apply_raise_budget``: when ``raise_budget`` (or ``raise_budget_percent``)
    is set, it replaces ``merit_budget + cola_rate``.
    """
    cfg = config or {}
    sim = _sub_map(cfg, "simulation")
    workforce = _sub_map(cfg, "workforce")
    comp = _sub_map(cfg, "compensation")

    growth = _as_pct(
        sim.get("target_growth_rate")
        if sim.get("target_growth_rate") is not None
        else workforce.get("target_growth_rate")
    )
    raise_budget = _pct_or_percent_key(comp, "raise_budget", "raise_budget_percent")
    if raise_budget is not None:
        comp_growth: float | None = raise_budget
    else:
        merit = _pct_or_percent_key(comp, "merit_budget", "merit_budget_percent")
        cola = _pct_or_percent_key(comp, "cola_rate", "cola_rate_percent")
        if merit is not None and cola is not None:
            comp_growth = round(merit + cola, 2)
        elif merit is not None:
            comp_growth = merit
        elif cola is not None:
            comp_growth = cola
        else:
            comp_growth = None
    term_rate = _as_pct(workforce.get("total_termination_rate"))
    return growth, comp_growth, term_rate


def read_modeling_inputs(
    database_path: Path,
    config: Mapping[str, Any] | None,
    years: list[int],
    cohort: ReportCohort = "all",
) -> ReportModelingInputs | None:
    """Reference-year population counts, eligible pay, and config assumptions."""
    try:
        with open_result_database(str(database_path)) as conn:
            year = _resolve_first_year(conn)
            if year is None:
                return None
            where = _where_clause(
                f"s.simulation_year = {int(year)}", _cohort_sql(cohort, year)
            )
            row = conn.execute(f"""
                SELECT
                    COUNT(*),
                    SUM(CASE WHEN {_ACTIVE_PREDICATE} THEN 1 ELSE 0 END),
                    SUM(CASE WHEN {_TERM_PREDICATE} THEN 1 ELSE 0 END),
                    SUM(CASE WHEN s.is_enrolled_flag THEN 1 ELSE 0 END),
                    SUM(CASE WHEN s.is_enrolled_flag AND {_ACTIVE_PREDICATE} THEN 1 ELSE 0 END),
                    SUM(CASE WHEN s.is_enrolled_flag AND {_TERM_PREDICATE} THEN 1 ELSE 0 END),
                    COALESCE(SUM(LEAST(
                        COALESCE(s.prorated_annual_compensation, 0),
                        COALESCE(irs.compensation_limit, s.prorated_annual_compensation, 0)
                    )), 0),
                    COALESCE(SUM(CASE WHEN {_ACTIVE_PREDICATE} THEN LEAST(
                        COALESCE(s.prorated_annual_compensation, 0),
                        COALESCE(irs.compensation_limit, s.prorated_annual_compensation, 0)
                    ) ELSE 0 END), 0),
                    COALESCE(SUM(CASE WHEN {_TERM_PREDICATE} THEN LEAST(
                        COALESCE(s.prorated_annual_compensation, 0),
                        COALESCE(irs.compensation_limit, s.prorated_annual_compensation, 0)
                    ) ELSE 0 END), 0)
                FROM fct_workforce_snapshot AS s
                LEFT JOIN config_irs_limits AS irs
                    ON irs.limit_year = s.simulation_year
                {where}
                """).fetchone()
    except duckdb.Error as exc:
        logger.debug("Modeling inputs query unavailable: %s", exc)
        return None
    if not row or not row[0]:
        return None
    growth, comp_growth, cfg_term = _config_assumptions(config)
    total = int(row[0])
    term_count = int(row[2] or 0)
    realized_term = round(term_count / total * 100.0, 1) if total > 0 else None
    span = (
        f"{years[0]} to {years[-1]}"
        if len(years) > 1
        else str(years[0]) if years else None
    )
    return ReportModelingInputs(
        reference_year=year,
        total_headcount=total,
        active_headcount=int(row[1] or 0),
        terminated_headcount=term_count,
        participating_total=int(row[3] or 0),
        participating_active=int(row[4] or 0),
        participating_terminated=int(row[5] or 0),
        eligible_compensation_total=float(row[6] or 0.0),
        eligible_compensation_active=float(row[7] or 0.0),
        eligible_compensation_terminated=float(row[8] or 0.0),
        irs_limit_year=year,
        modeling_years_label=span,
        workforce_growth_rate_pct=growth,
        compensation_growth_rate_pct=comp_growth,
        termination_rate_pct=cfg_term if cfg_term is not None else realized_term,
    )


def resolve_vesting_and_policy(
    schedule_raw: str | None, policy_raw: str | None
) -> tuple[VestingScheduleConfig, str, ForfeiturePolicy, str]:
    """Validate and resolve schedule/policy names to typed objects and labels."""
    schedule_type = VestingScheduleType(
        schedule_raw or VestingScheduleType.GRADED_3_YEAR.value
    )
    schedule_label = SCHEDULE_INFO[schedule_type].name
    schedule = VestingScheduleConfig(schedule_type=schedule_type, name=schedule_label)
    policy = ForfeiturePolicy(
        policy_raw or ForfeiturePolicy.OFFSET_EMPLOYER_CONTRIBUTIONS.value
    )
    policy_label = POLICY_LABELS[policy]
    return schedule, schedule_label, policy, policy_label


def apply_offset_rows(
    gross_by_year: Mapping[int, float | None],
    offsets: list[Any],
    policy: ForfeiturePolicy,
) -> dict[int, ForfeitureYearOffset]:
    """Turn ``EmployerCostOffsetRow`` items into per-year offset and net figures."""
    reduces = POLICY_REDUCES_EMPLOYER_COST[policy]
    result: dict[int, ForfeitureYearOffset] = {}
    for item in offsets:
        gross = gross_by_year.get(item.simulation_year)
        if not item.basis_available or item.offset_amount is None:
            result[item.simulation_year] = ForfeitureYearOffset(
                year=item.simulation_year,
                forfeiture_offset=None,
                net_employer_cost=gross,
            )
            continue
        offset_amt = float(item.offset_amount)
        net_amt: float | None = None
        if gross is not None:
            net_dec = Decimal(str(gross)) - (
                item.offset_amount if reduces else Decimal("0")
            )
            # Not floored at $0: the page, workbook and CLI show the same figure.
            net_amt = float(net_dec)
        result[item.simulation_year] = ForfeitureYearOffset(
            year=item.simulation_year,
            forfeiture_offset=offset_amt,
            net_employer_cost=net_amt,
        )
    return result


def read_forfeiture_offsets(
    database_path: Path,
    gross_by_year: Mapping[int, float | None],
    schedule: VestingScheduleConfig,
    policy: ForfeiturePolicy,
    cohort: ReportCohort = "all",
) -> dict[int, ForfeitureYearOffset]:
    """Recognized forfeiture offsets and net employer cost per simulation year.

    A year with no one left in the cohort cost $0, so it is netted from there.
    """
    try:
        with open_result_database(str(database_path)) as conn:
            first_year = _resolve_first_year(conn)
            where = _where_clause(_cohort_sql(cohort, first_year))
            forfeiture_rows = project_forfeitures_for_connection(conn, schedule, where)
            empty_years = empty_cohort_years(conn, where)
    except duckdb.Error as exc:
        logger.debug("Forfeiture projection unavailable for %s: %s", database_path, exc)
        return {}
    offsets = build_employer_cost_offsets(forfeiture_rows, policy)
    gross = {**dict.fromkeys(empty_years, 0.0), **gross_by_year}
    return {
        year: replace(item, cohort_empty=year in empty_years)
        for year, item in apply_offset_rows(gross, offsets, policy).items()
    }
