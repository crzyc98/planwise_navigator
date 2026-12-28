"""Assemble the plan-design comparison report.

Every figure is read from ``AnalyticsService.get_employer_cost_summary`` (plus
grandfathering, effective-year, and forfeiture helpers matching Cost Comparison),
so report figures equal the Cost Comparison page for the requested view.
Rendering lives in ``report_render`` and ``report_pptx``.
"""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import logging
import os
from pathlib import Path
import subprocess
from typing import Any

import duckdb

from planalign_api.models.analytics import (
    GrandfatheredCostComparisonResponse,
    GrandfatheredCostSeries,
)
from planalign_api.models.census_tie_out import CensusTieOut
from planalign_api.models.comparison import RunTrustResult
from planalign_api.models.report import (
    MAX_REPORT_SCENARIOS,
    ReportCohort,
    ReportCostView,
    ReportDefinition,
    ReportProvenance,
    ReportScenario,
    ReportViewBasis,
    ReportWarning,
    ReportYear,
    ScenarioReport,
)
from planalign_api.models.scenario import Scenario
from planalign_api.services.analytics_service import (
    AnalyticsService,
    EmployerCostSummary,
)
from planalign_api.services.census_tie_out import CensusTieOutService
from planalign_api.services.config_diff_service import ConfigDiffService
from planalign_api.services.database_path_resolver import (
    ResolvedDatabasePath,
    create_api_database_path_resolver,
    is_selected_result,
)
from planalign_api.services.duckdb_access import open_result_database
from planalign_api.services.effective_year import (
    effective_year_applies,
    history_warnings,
)
from planalign_api.services.report_design import (
    describe_plan_design,
    describe_plan_design_summary,
)
from planalign_api.services.report_render import (
    ReportFormatError,
    ReportTemplateError,
    render_report,
)
from planalign_api.services.report_snapshot_metrics import (
    ForfeitureYearOffset,
    apply_offset_rows,
    read_baseline_behavior,
    read_forfeiture_offsets,
    read_modeling_inputs,
    read_year_headcount_comp,
    resolve_vesting_and_policy,
)
from planalign_api.services.run_trust import add_current_config_drift, read_run_trust
from planalign_api.services.vesting_evidence import VestingEvidenceError
from planalign_api.storage.workspace_storage import WorkspaceStorage
from planalign_core.constants import TABLE_FCT_WORKFORCE_SNAPSHOT
from planalign_core.process_security import scrub_child_env

__all__ = [
    "ReportAnchorError",
    "ReportFormatError",
    "ReportNotFoundError",
    "ReportOptions",
    "ReportRequestError",
    "ReportTemplateError",
    "build_scenario_report",
    "render_report",
]

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ReportOptions:
    """Optional Cost Comparison view controls and presentation settings."""

    cohort: ReportCohort = "all"
    cost_view: ReportCostView = "gross"
    vesting_schedule: str | None = None
    forfeiture_policy: str | None = None
    grandfather_existing: bool = False
    grandfather_cutoff_year: int | None = None
    effective_year: int | None = None
    subtitle: str | None = None
    include_appendix: bool = True


class ReportNotFoundError(ValueError):
    """A selected scenario does not exist, or none has a usable result."""


class ReportRequestError(ValueError):
    """The report can't be built as requested (bad options, or results that
    can't support the requested view)."""


class ReportAnchorError(ReportRequestError):
    """The anchor is not one of the selected scenarios."""


_MISSING_REASONS = {
    "not_run": "Not run yet.",
    "queued": "Its run has not finished.",
    "running": "Its run has not finished.",
    "failed": "Its run failed and it has no earlier successful result.",
    "cancelled": "Its run was cancelled and it has no earlier successful result.",
    "completed": "Its result database is missing.",
}
_UNREADABLE = "Its results could not be read."
_EMPTY_COHORT = "It has no employees in this group."
_TRUST_MESSAGES = {
    "mixed_generation": "the result mixes configuration or seed generations.",
    "current_config_mismatch": "the current configuration differs from the one this result ran with.",
    "current_seed_mismatch": "the current seed differs from the one this result ran with.",
}
_COHORT_LABELS: dict[ReportCohort, str] = {
    "all": "all employees",
    "baseline": "existing employees (hired before first simulation year)",
    "new_hires": "new hires (hired in or after first simulation year)",
}


@dataclass
class _BuildArtifacts:
    """Resolved database paths and configs captured during a single report build."""

    resolved_paths: dict[str, Path]
    effective_configs: dict[str, dict[str, Any] | None]


_ACTIVE_ARTIFACTS: ContextVar[_BuildArtifacts | None] = ContextVar(
    "_ACTIVE_ARTIFACTS", default=None
)


def build_scenario_report(
    storage: WorkspaceStorage,
    workspace_id: str,
    scenario_id: str,
    comparison_ids: list[str] | None = None,
    anchor: str | None = None,
    options: ReportOptions | None = None,
) -> ScenarioReport:
    """Build a report for the primary scenario plus up to five comparisons.

    ``anchor`` (ID or name) picks the scenario differences are measured
    against; it defaults to the primary scenario and must be one of the
    selected scenarios.
    """
    opts = options or ReportOptions()
    _validate_options(opts)
    scenarios = _selected_scenarios(storage, workspace_id, scenario_id, comparison_ids)
    anchor_id = _resolve_anchor(anchor, scenarios)
    opts = _options_for_selection(opts, scenarios)
    basis = _build_view_basis(opts)
    report = ScenarioReport(
        title=_title(scenarios),
        generated_at=datetime.now(timezone.utc),
        anchor_scenario_id=anchor_id,
        view_basis=basis,
    )
    artifacts = _BuildArtifacts(resolved_paths={}, effective_configs={})
    token = _ACTIVE_ARTIFACTS.set(artifacts)
    try:
        for scenario in scenarios:
            section = _scenario_section(
                report, storage, workspace_id, scenario, anchor_id
            )
            if section.available and scenario.models_current_plan:
                section.census_tie_out = _census_tie_out(
                    report, storage, workspace_id, scenario
                )
            report.scenarios.append(section)
    finally:
        _ACTIVE_ARTIFACTS.reset(token)
    if not any(item.available for item in report.scenarios):
        missing = "; ".join(f"{s.name}: {s.missing_reason}" for s in report.scenarios)
        raise ReportNotFoundError(
            f"None of the selected scenarios has a usable result ({missing})"
        )
    _apply_view_transforms(
        report, storage, workspace_id, artifacts.resolved_paths, opts
    )
    _apply_anchor_differences(report)
    _populate_executive_context(
        report, artifacts.resolved_paths, artifacts.effective_configs, opts
    )
    report.definitions = _definitions(report)
    return report


def _validate_options(opts: ReportOptions) -> None:
    if opts.effective_year is not None and opts.grandfather_existing:
        raise ReportRequestError(
            "A later effective year cannot be combined with grandfathering."
        )
    if opts.effective_year is not None and opts.cost_view == "net":
        raise ReportRequestError(
            "A later effective year cannot be combined with net of forfeitures."
        )
    if opts.grandfather_existing and opts.cohort != "all":
        raise ReportRequestError(
            "Grandfathering cannot be combined with a cohort filter; use cohort=all."
        )
    if opts.grandfather_cutoff_year is not None and not opts.grandfather_existing:
        raise ReportRequestError(
            "grandfather_cutoff_year requires grandfather_existing=true."
        )
    if opts.cost_view == "gross" and (
        opts.vesting_schedule is not None or opts.forfeiture_policy is not None
    ):
        raise ReportRequestError(
            "vesting_schedule and forfeiture_policy require cost_view=net."
        )
    if opts.cost_view == "net":
        try:
            resolve_vesting_and_policy(opts.vesting_schedule, opts.forfeiture_policy)
        except ValueError as exc:
            raise ReportRequestError(str(exc)) from exc


def _options_for_selection(
    opts: ReportOptions, scenarios: list[Scenario]
) -> ReportOptions:
    """Drop grandfathering for a single scenario.

    Everyone is already on the only design, so its figures don't change and the
    report must not mention an anchor design it doesn't have.
    """
    if len(scenarios) > 1:
        return opts
    return replace(opts, grandfather_existing=False, grandfather_cutoff_year=None)


def _build_view_basis(opts: ReportOptions) -> ReportViewBasis:
    schedule_label: str | None = None
    policy_label: str | None = None
    vesting_schedule = opts.vesting_schedule
    forfeiture_policy = opts.forfeiture_policy
    if opts.cost_view == "net":
        schedule, schedule_label, policy, policy_label = resolve_vesting_and_policy(
            opts.vesting_schedule, opts.forfeiture_policy
        )
        vesting_schedule = schedule.schedule_type.value
        forfeiture_policy = policy.value
    subtitle = (
        opts.subtitle.strip() if opts.subtitle and opts.subtitle.strip() else None
    )
    return ReportViewBasis(
        cohort=opts.cohort,
        cost_view=opts.cost_view,
        vesting_schedule=vesting_schedule,
        vesting_schedule_label=schedule_label,
        forfeiture_policy=forfeiture_policy,
        forfeiture_policy_label=policy_label,
        grandfather_existing=opts.grandfather_existing,
        grandfather_cutoff_year=opts.grandfather_cutoff_year,
        effective_year=opts.effective_year,
        subtitle=subtitle,
        include_appendix=opts.include_appendix,
    )


def _selected_scenarios(
    storage: WorkspaceStorage,
    workspace_id: str,
    scenario_id: str,
    comparison_ids: list[str] | None,
) -> list[Scenario]:
    identifiers = list(dict.fromkeys([scenario_id, *(comparison_ids or [])]))
    scenarios: list[Scenario] = []
    for identifier in identifiers:
        scenario = _resolve_scenario(storage, workspace_id, identifier)
        if scenario is None:
            raise ReportNotFoundError(f"Scenario {identifier} was not found")
        if all(item.id != scenario.id for item in scenarios):
            scenarios.append(scenario)
    if len(scenarios) > MAX_REPORT_SCENARIOS:
        raise ReportRequestError(
            f"A report compares at most {MAX_REPORT_SCENARIOS} scenarios; "
            f"{len(scenarios)} were selected"
        )
    return scenarios


def _resolve_scenario(
    storage: WorkspaceStorage, workspace_id: str, identifier: str
) -> Scenario | None:
    """Accept stable IDs and human-facing scenario names in CLI workflows."""
    scenario = storage.get_scenario(workspace_id, identifier)
    if scenario is not None:
        return scenario
    return next(
        (s for s in storage.list_scenarios(workspace_id) if s.name == identifier),
        None,
    )


def _resolve_anchor(anchor: str | None, scenarios: list[Scenario]) -> str:
    if anchor is None or not anchor.strip():
        return scenarios[0].id
    for scenario in scenarios:
        if anchor.strip() in (scenario.id, scenario.name):
            return scenario.id
    names = ", ".join(s.name for s in scenarios)
    raise ReportAnchorError(
        f"Anchor {anchor!r} is not one of the selected scenarios ({names})"
    )


def _title(scenarios: list[Scenario]) -> str:
    if len(scenarios) == 1:
        return f"Plan design and employer cost: {scenarios[0].name}"
    return "Plan design comparison"


def _scenario_section(
    report: ScenarioReport,
    storage: WorkspaceStorage,
    workspace_id: str,
    scenario: Scenario,
    anchor_id: str,
) -> ReportScenario:
    """One scenario's design and figures, all read from a single resolve.

    Figures, the design's config and provenance come from the same resolved
    database, so a run finishing mid-report cannot mix two runs.
    """
    cohort: ReportCohort = report.view_basis.cohort if report.view_basis else "all"
    artifacts = _ACTIVE_ARTIFACTS.get()
    section = ReportScenario(
        scenario_id=scenario.id, name=scenario.name, is_anchor=scenario.id == anchor_id
    )
    resolved = create_api_database_path_resolver(storage).resolve(
        workspace_id, scenario.id
    )
    current_config = storage.get_merged_config(workspace_id, scenario.id)
    if not is_selected_result(resolved, scenario.status):
        section.missing_reason = _MISSING_REASONS.get(scenario.status, _UNREADABLE)
        section.design = describe_plan_design(current_config)
        section.design_summary = describe_plan_design_summary(current_config)
        if artifacts is not None:
            artifacts.effective_configs[scenario.id] = current_config
        return section
    effective_cfg = (
        _design_config(report, section, storage, workspace_id, resolved)
        or current_config
    )
    section.design = describe_plan_design(effective_cfg)
    section.design_summary = describe_plan_design_summary(effective_cfg)
    if artifacts is not None:
        if resolved.path is not None:
            artifacts.resolved_paths[scenario.id] = resolved.path
        artifacts.effective_configs[scenario.id] = effective_cfg
    summary = _read_figures(storage, workspace_id, scenario, resolved, cohort)
    if summary is None or not summary.contribution_by_year:
        empty_cohort = summary is not None and cohort != "all"
        section.missing_reason = _EMPTY_COHORT if empty_cohort else _UNREADABLE
        if empty_cohort:
            _append_provenance(report, workspace_id, scenario, resolved, current_config)
        return section
    headcount_comp = (
        read_year_headcount_comp(resolved.path, cohort=cohort)
        if resolved.path is not None
        else {}
    )
    _fill_figures(section, summary, headcount_comp)
    if scenario.status != "completed":
        report.warnings.append(
            ReportWarning(
                code="latest_run_not_completed",
                message=f"{scenario.name}: the latest run is {scenario.status}; "
                "this report uses its last successful result.",
            )
        )
    _append_provenance(report, workspace_id, scenario, resolved, current_config)
    return section


def _census_tie_out(
    report: ScenarioReport,
    storage: WorkspaceStorage,
    workspace_id: str,
    scenario: Scenario,
) -> CensusTieOut | None:
    """The same tie-out the Overview panel shows; a failure only adds a warning."""
    try:
        return CensusTieOutService(storage).get_tie_out(
            workspace_id, scenario.id, scenario.name
        )
    except Exception:  # the tie-out is advisory and must never block a report
        logger.exception("Census tie-out failed for scenario %s", scenario.id)
        report.warnings.append(
            ReportWarning(
                code="census_tie_out_unavailable",
                message=f"{scenario.name}: the census tie-out could not be "
                "computed for this report.",
            )
        )
        return None


def _design_config(
    report: ScenarioReport,
    section: ReportScenario,
    storage: WorkspaceStorage,
    workspace_id: str,
    resolved: ResolvedDatabasePath,
) -> dict[str, Any] | None:
    """The config archived with the resolved run: the design that actually ran."""
    if resolved.config_path is None:
        return None
    try:
        return ConfigDiffService(storage).get_effective_config(
            workspace_id, section.scenario_id, resolved=resolved
        )
    except ValueError as exc:
        logger.warning("Saved config unreadable for %s: %s", section.scenario_id, exc)
        section.design_from_current_config = True
        report.warnings.append(_saved_config_warning(section.name))
        return None


def _saved_config_warning(name: str) -> ReportWarning:
    return ReportWarning(
        code="saved_config_unreadable",
        message=f"{name}: the configuration saved with its result could not be "
        "read, so the plan design shown is the scenario's current configuration, "
        "which may differ from the one that ran.",
    )


def _read_figures(
    storage: WorkspaceStorage,
    workspace_id: str,
    scenario: Scenario,
    resolved: ResolvedDatabasePath,
    cohort: ReportCohort = "all",
) -> EmployerCostSummary | None:
    """Employer-cost figures from the resolved database, or None if unreadable."""
    if resolved.path is None:
        return None
    try:
        return AnalyticsService(storage).get_employer_cost_summary(
            resolved.path, workspace_id, scenario.id, cohort=cohort
        )
    except (duckdb.Error, TypeError, ValueError) as exc:
        logger.warning("Report figures unreadable for %s: %s", scenario.id, exc)
        return None


def _fill_figures(
    section: ReportScenario,
    analytics: EmployerCostSummary,
    headcount_comp: dict[int, Any],
) -> None:
    section.years = []
    for item in analytics.contribution_by_year:
        hc = headcount_comp.get(item.year)
        section.years.append(
            ReportYear(
                year=item.year,
                employer_cost=item.total_employer_cost,
                cost_pct_of_capped_pay=(
                    item.employer_cost_pct_of_capped_compensation
                    if item.total_capped_compensation > 0
                    else None
                ),
                participation_rate=(
                    item.participation_rate if item.total_eligible_count > 0 else None
                ),
                average_deferral_rate=(
                    item.average_deferral_rate * 100
                    if item.total_eligible_count > 0
                    else None
                ),
                active_headcount=hc.active_headcount if hc else None,
                terminated_headcount=hc.terminated_headcount if hc else None,
                total_compensation=(
                    hc.total_compensation if hc else item.total_compensation
                ),
                capped_compensation=(
                    hc.capped_compensation if hc else item.total_capped_compensation
                ),
                employer_match=item.total_employer_match,
                employer_core=item.total_employer_core,
            )
        )
    section.total_employer_cost = analytics.total_employer_cost
    section.total_cost_pct_of_capped_pay = (
        analytics.employer_cost_pct_of_capped_compensation
        if analytics.total_capped_compensation > 0
        else None
    )


def _apply_view_transforms(
    report: ScenarioReport,
    storage: WorkspaceStorage,
    workspace_id: str,
    resolved_paths: dict[str, Path],
    opts: ReportOptions,
) -> None:
    if opts.grandfather_existing:
        _apply_grandfathering(report, storage, workspace_id, opts)
    elif opts.cost_view == "net":
        _apply_forfeitures(report, resolved_paths, opts)
    if opts.effective_year is not None:
        if _apply_effective_year(report, resolved_paths, opts.effective_year):
            _add_history_warnings(report, storage, workspace_id, opts.effective_year)


def _add_history_warnings(
    report: ScenarioReport,
    storage: WorkspaceStorage,
    workspace_id: str,
    effective_year: int,
) -> None:
    """The page's note that combined figures can be an approximation."""
    names = {s.scenario_id: s.name for s in report.scenarios if s.available}
    names[report.anchor.scenario_id] = report.anchor.name
    for message in history_warnings(
        create_api_database_path_resolver(storage),
        workspace_id,
        report.anchor.scenario_id,
        names,
        effective_year,
    ):
        report.warnings.append(
            ReportWarning(code="effective_year_history", message=message)
        )


def _apply_grandfathering(
    report: ScenarioReport,
    storage: WorkspaceStorage,
    workspace_id: str,
    opts: ReportOptions,
) -> None:
    """Splice grandfathered gross costs and (in net view) cohort-spliced offsets.

    Raises ``ReportRequestError`` when they can't be calculated: the report is
    labelled grandfathered, so it must never show ungrandfathered figures.
    """
    anchor = report.anchor
    if not anchor.available or not anchor.years:
        raise ReportRequestError(
            f"Grandfathered costs need a result for the anchor, {anchor.name}. "
            f"{anchor.missing_reason or _UNREADABLE} Run it, choose another "
            "anchor, or turn off grandfathering."
        )
    cutoff = opts.grandfather_cutoff_year or anchor.years[0].year
    if report.view_basis is not None:
        report.view_basis.grandfather_cutoff_year = cutoff
    gf = _grandfathered_comparison(report, storage, workspace_id, cutoff, opts)
    for msg in gf.warnings:
        report.warnings.append(ReportWarning(code="grandfather_warning", message=msg))
    by_scenario = {s.scenario_id: s for s in gf.scenarios}
    for scenario in report.scenarios:
        if not scenario.available:
            continue
        series = by_scenario.get(scenario.scenario_id)
        if series is None:
            logger.error("No grandfathered series for %s", scenario.scenario_id)
            raise ReportRequestError(_grandfather_failure(opts, scenario.name))
        if opts.cost_view == "net":
            _require_anchor_years(scenario, anchor, opts)
        _explain_blank_years(report, scenario, series)
        _splice_grandfathered_costs(scenario, series)
        if opts.cost_view == "net":
            # Years without an offset row stay blank, never ungrandfathered.
            gross_map = {yr.year: yr.employer_cost for yr in scenario.years}
            offsets = apply_offset_rows(
                gross_map, series.employer_cost_offsets, gf.forfeiture_policy
            )
            _store_scenario_forfeitures(scenario, offsets)


def _require_anchor_years(
    scenario: ReportScenario, anchor: ReportScenario, opts: ReportOptions
) -> None:
    """Two runs' forfeitures can only be combined when their years match."""
    if [yr.year for yr in scenario.years] != [yr.year for yr in anchor.years]:
        raise ReportRequestError(_grandfather_failure(opts, scenario.name))


def _grandfathered_comparison(
    report: ScenarioReport,
    storage: WorkspaceStorage,
    workspace_id: str,
    cutoff: int,
    opts: ReportOptions,
) -> GrandfatheredCostComparisonResponse:
    """The Cost Comparison page's grandfathered costs, or ``ReportRequestError``."""
    kwargs: dict[str, Any] = {}
    if opts.cost_view == "net":
        schedule, _, policy, _ = resolve_vesting_and_policy(
            opts.vesting_schedule, opts.forfeiture_policy
        )
        kwargs = {"schedule": schedule, "forfeiture_policy": policy}
    try:
        return AnalyticsService(storage).get_grandfathered_cost_comparison(
            workspace_id=workspace_id,
            baseline_scenario_id=report.anchor.scenario_id,
            scenario_names={
                s.scenario_id: s.name for s in report.scenarios if s.available
            },
            cutoff_year=cutoff,
            **kwargs,
        )
    except VestingEvidenceError as exc:
        logger.warning("Grandfathered forfeitures unavailable: %s", exc)
        raise ReportRequestError(f"{_grandfather_failure(opts)} ({exc})") from exc
    except (FileNotFoundError, duckdb.Error, ValueError) as exc:
        # The exception can name server paths or SQL, so it is only logged.
        logger.exception("Grandfathered comparison failed")
        raise ReportRequestError(_grandfather_failure(opts)) from exc


def _grandfather_failure(opts: ReportOptions, name: str | None = None) -> str:
    message = (
        f"Grandfathered costs could not be calculated for "
        f"{name or 'the selected scenarios'}, so no report was created. "
        "Re-run the scenarios and export again, or turn off grandfathering."
    )
    if opts.cost_view == "net":
        message += (
            " Net of forfeitures also needs every scenario to cover the same "
            "years; if they differ, use gross cost."
        )
    return message


def _explain_blank_years(
    report: ScenarioReport, scenario: ReportScenario, series: GrandfatheredCostSeries
) -> None:
    """Say why years are blank; a scenario with no usable year fails the report."""
    blank = [row for row in series.years if not row.available]
    if not blank:
        return
    reason = blank[0].unavailable_reason or "They could not be calculated."
    if len(blank) == len(series.years):
        raise ReportRequestError(
            f"{scenario.name} has no grandfathered costs, so no report was created. "
            f"{reason} Leave it out or turn off grandfathering."
        )
    years = ", ".join(str(row.year) for row in blank)
    report.warnings.append(
        ReportWarning(
            code="grandfather_years_unavailable",
            message=f"{scenario.name}: no grandfathered cost for {years}. {reason}",
        )
    )


def _splice_grandfathered_costs(
    scenario: ReportScenario, series: GrandfatheredCostSeries
) -> None:
    """Replace each year's cost; a year that can't be spliced is left blank."""
    by_year = {row.year: row for row in series.years if row.available}
    for yr in scenario.years:
        row = by_year.get(yr.year)
        yr.employer_cost = row.total_employer_cost if row is not None else None
        yr.cost_pct_of_capped_pay = (
            round(yr.employer_cost / yr.capped_compensation * 100.0, 2)
            if yr.employer_cost is not None
            and yr.capped_compensation
            and yr.capped_compensation > 0
            else None
        )
    _recompute_scenario_totals(scenario)


def _recompute_net_totals(scenario: ReportScenario) -> None:
    """Recompute complete-horizon forfeiture offset and net cost totals."""
    complete_gross = bool(scenario.years) and all(
        yr.employer_cost is not None for yr in scenario.years
    )
    offset_vals = [
        yr.forfeiture_offset
        for yr in scenario.years
        if yr.forfeiture_offset is not None
    ]
    scenario.total_forfeiture_offset = (
        sum(offset_vals) if complete_gross and offset_vals else None
    )
    net_vals = [
        yr.net_employer_cost
        for yr in scenario.years
        if yr.net_employer_cost is not None
    ]
    scenario.total_net_employer_cost = (
        sum(net_vals)
        if complete_gross and net_vals and len(net_vals) == len(scenario.years)
        else None
    )


def _add_empty_cohort_years(
    scenario: ReportScenario, offsets: dict[int, ForfeitureYearOffset]
) -> None:
    """Add years with no one left in the cohort, which last year's leavers offset.

    The Cost Comparison page shows the same years (``emptyCohortYears``).
    """
    shown = {yr.year for yr in scenario.years}
    scenario.years.extend(
        ReportYear(
            year=year,
            employer_cost=0.0,
            active_headcount=0,
            terminated_headcount=0,
            total_compensation=0.0,
            capped_compensation=0.0,
            employer_match=0.0,
            employer_core=0.0,
        )
        for year, item in offsets.items()
        if item.cohort_empty and item.forfeiture_offset is not None
        if year not in shown
    )
    scenario.years.sort(key=lambda yr: yr.year)


def _store_scenario_forfeitures(
    scenario: ReportScenario, offsets: dict[int, ForfeitureYearOffset]
) -> None:
    _add_empty_cohort_years(scenario, offsets)
    for yr in scenario.years:
        item = offsets.get(yr.year)
        if item is None:
            continue
        yr.forfeiture_offset = item.forfeiture_offset
        yr.net_employer_cost = item.net_employer_cost
    _recompute_net_totals(scenario)


def _simulated_years(database_path: Path) -> set[int]:
    """Every year a run simulated, whatever cohort the report shows.

    Empty when the result can't be read, like the figures it goes with.
    """
    try:
        with open_result_database(str(database_path)) as conn:
            rows = conn.execute(
                f"SELECT DISTINCT simulation_year FROM {TABLE_FCT_WORKFORCE_SNAPSHOT}"
            ).fetchall()
    except duckdb.Error as exc:
        logger.warning("Simulated years unreadable in %s: %s", database_path, exc)
        return set()
    return {int(year) for (year,) in rows}


def _years_to_combine(
    report: ScenarioReport, resolved_paths: dict[str, Path], effective_year: int
) -> dict[str, set[int]] | None:
    """Each run's simulated years, or None when the effective year changes nothing.

    Same limits as the Cost Comparison page and its workforce export. Nothing
    changes on or before the anchor's first simulated year, nor for a single
    scenario, which has no other design to take effect later.
    """
    anchor = report.anchor
    simulated = {
        scenario_id: years
        for scenario_id, path in resolved_paths.items()
        if (years := _simulated_years(path))
    }
    # Not ``anchor.available``: a run with nobody in the cohort still has a result.
    anchor_years = simulated.get(anchor.scenario_id)
    if not anchor_years:
        raise ReportRequestError(
            f"A later effective year needs a result for the anchor, {anchor.name}. "
            f"{anchor.missing_reason or _UNREADABLE} Run it, choose another anchor, "
            "or remove the effective year."
        )
    if not effective_year_applies(min(anchor_years), effective_year):
        return None
    last = max(max(years) for years in simulated.values())
    if effective_year > last:
        raise ReportRequestError(
            f"Effective year {effective_year} is after the last simulated year ({last})"
        )
    return simulated if report.is_comparison else None


def _apply_effective_year(
    report: ScenarioReport, resolved_paths: dict[str, Path], effective_year: int
) -> bool:
    """Show the anchor's figures for other scenarios before ``effective_year``.

    Returns False when that changes nothing, so the report doesn't mention it.
    """
    simulated = _years_to_combine(report, resolved_paths, effective_year)
    if simulated is None:
        if report.view_basis is not None:
            report.view_basis.effective_year = None
        return False
    anchor = report.anchor
    for scenario in report.scenarios:
        empty_cohort = scenario.missing_reason == _EMPTY_COHORT
        if scenario.is_anchor or not (scenario.available or empty_cohort):
            continue
        scenario.years = _combined_years(anchor, scenario, effective_year, simulated)
        if scenario.years:
            # The anchor's early years give an empty cohort figures to show.
            scenario.missing_reason = None
        _recompute_scenario_totals(scenario)
    return True


def _combined_years(
    anchor: ReportScenario,
    scenario: ReportScenario,
    effective_year: int,
    simulated: dict[str, set[int]],
) -> list[ReportYear]:
    """The page's rule (``combine_contribution_years``) for report rows.

    A year its run did not simulate is blank. A simulated year with nobody in
    the cohort has no row, so it doesn't blank the total.
    """
    rows = {
        source.scenario_id: {yr.year: yr for yr in source.years}
        for source in (anchor, scenario)
    }
    combined: list[ReportYear] = []
    for year in sorted(
        simulated[anchor.scenario_id] | simulated.get(scenario.scenario_id, set())
    ):
        source_id = (anchor if year < effective_year else scenario).scenario_id
        row = rows[source_id].get(year)
        if row is not None:
            combined.append(row.model_copy(deep=True))
        elif year not in simulated.get(source_id, set()):
            combined.append(ReportYear(year=year))
    return combined


def _apply_forfeitures(
    report: ScenarioReport,
    resolved_paths: dict[str, Path],
    opts: ReportOptions,
) -> None:
    schedule, _, policy, _ = resolve_vesting_and_policy(
        opts.vesting_schedule, opts.forfeiture_policy
    )
    for scenario in report.scenarios:
        db_path = resolved_paths.get(scenario.scenario_id)
        if not scenario.available or db_path is None:
            continue
        gross_map = {yr.year: yr.employer_cost for yr in scenario.years}
        try:
            offsets = read_forfeiture_offsets(
                db_path, gross_map, schedule, policy, cohort=opts.cohort
            )
        except VestingEvidenceError as exc:
            report.warnings.append(
                ReportWarning(
                    code="forfeitures_unavailable",
                    message=f"{scenario.name}: net cost is not shown. {exc}",
                )
            )
            continue
        if not offsets:
            report.warnings.append(
                ReportWarning(
                    code="forfeitures_unavailable",
                    message=f"{scenario.name}: net cost is not shown. Its "
                    "forfeitures could not be read.",
                )
            )
            continue
        _store_scenario_forfeitures(scenario, offsets)


def _recompute_scenario_totals(scenario: ReportScenario) -> None:
    costs = [yr.employer_cost for yr in scenario.years if yr.employer_cost is not None]
    if not costs or len(costs) != len(scenario.years):
        scenario.total_employer_cost = None
        scenario.total_cost_pct_of_capped_pay = None
        _recompute_net_totals(scenario)
        return
    total_cost = sum(costs)
    scenario.total_employer_cost = total_cost
    capped = sum(yr.capped_compensation or 0.0 for yr in scenario.years)
    scenario.total_cost_pct_of_capped_pay = (
        round(total_cost / capped * 100.0, 2) if capped > 0 else None
    )
    _recompute_net_totals(scenario)


def _populate_executive_context(
    report: ScenarioReport,
    resolved_paths: dict[str, Path],
    effective_configs: dict[str, dict[str, Any] | None],
    opts: ReportOptions,
) -> None:
    anchor = report.anchor
    db_path = resolved_paths.get(anchor.scenario_id)
    if not anchor.available or db_path is None:
        return
    threshold = (
        anchor.design_summary.match_threshold_pct if anchor.design_summary else None
    )
    report.baseline_behavior = read_baseline_behavior(
        db_path, match_threshold_pct=threshold, cohort=opts.cohort
    )
    report.modeling_inputs = read_modeling_inputs(
        db_path,
        effective_configs.get(anchor.scenario_id),
        report.years,
        cohort=opts.cohort,
    )


def _apply_anchor_differences(report: ScenarioReport) -> None:
    """Employer cost minus the anchor's, per year and over the horizon."""
    anchor = report.anchor
    if not report.is_comparison:
        return
    if not anchor.available:
        report.warnings.append(
            ReportWarning(
                code="anchor_unavailable",
                message=f"Differences from {anchor.name} cannot be shown. "
                f"{anchor.missing_reason}",
                severity="error",
            )
        )
        return
    base = {item.year: item.employer_cost for item in anchor.years}
    base_net = {item.year: item.net_employer_cost for item in anchor.years}
    for scenario in report.scenarios:
        if scenario.is_anchor or not scenario.available:
            continue
        for item in scenario.years:
            item.difference_from_anchor = _difference(
                item.employer_cost, base.get(item.year)
            )
            item.net_difference_from_anchor = _difference(
                item.net_employer_cost, base_net.get(item.year)
            )
        _horizon_difference(report, scenario, anchor)


def _horizon_difference(
    report: ScenarioReport, scenario: ReportScenario, anchor: ReportScenario
) -> None:
    if [y.year for y in scenario.years] != [y.year for y in anchor.years]:
        report.warnings.append(
            ReportWarning(
                code="year_mismatch",
                message=f"{scenario.name} covers different years from "
                f"{anchor.name}, so only matching years are compared.",
            )
        )
        return
    difference = _difference(scenario.total_employer_cost, anchor.total_employer_cost)
    scenario.total_difference_from_anchor = difference
    if difference is not None and anchor.total_employer_cost:
        scenario.total_difference_pct_of_anchor = (
            difference / anchor.total_employer_cost * 100
        )
    scenario.total_net_difference_from_anchor = _difference(
        scenario.total_net_employer_cost, anchor.total_net_employer_cost
    )


def _difference(value: float | None, base: float | None) -> float | None:
    return None if value is None or base is None else value - base


def _append_provenance(
    report: ScenarioReport,
    workspace_id: str,
    scenario: Scenario,
    resolved: ResolvedDatabasePath,
    current_config: dict[str, Any] | None,
) -> None:
    run_id = resolved.run_id or scenario.selected_result_run_id or scenario.last_run_id
    trust = add_current_config_drift(
        read_run_trust(resolved.path, run_id), current_config
    )
    report.warnings.extend(_trust_warnings(scenario.name, trust))
    report.provenance.append(
        ReportProvenance(
            workspace_id=workspace_id,
            scenario_id=scenario.id,
            scenario_name=scenario.name,
            run_id=trust.run_id or run_id,
            config_fingerprint=trust.config_fingerprint,
            random_seed=trust.random_seed,
            run_timestamp=trust.run_timestamp,
            source_result=resolved.source,
            git_sha=_git_sha(),
        )
    )


def _trust_warnings(name: str, trust: RunTrustResult) -> list[ReportWarning]:
    return [
        ReportWarning(
            code=reason, message=f"{name}: {_TRUST_MESSAGES.get(reason, reason)}"
        )
        for reason in trust.reasons
    ]


def _git_sha() -> str | None:
    try:
        return subprocess.run(
            ["git", "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
            env=scrub_child_env(os.environ),
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def _current_design_note(report: ScenarioReport) -> str:
    names = [s.name for s in report.scenarios if s.design_from_current_config]
    if not names:
        return ""
    return (
        f" For {', '.join(names)}, the configuration saved with the result could "
        "not be read, so the current configuration is shown instead."
    )


def _employer_cost_note(report: ScenarioReport) -> str:
    basis = report.view_basis
    cohort = _COHORT_LABELS[basis.cohort] if basis else "all employees"
    cost_phrase = (
        "Figures include gross employer cost plus recognized forfeiture offsets "
        f"under the {basis.vesting_schedule_label} schedule ({basis.forfeiture_policy_label})."
        if basis and basis.cost_view == "net" and basis.vesting_schedule_label
        else "Figures are gross of forfeitures."
    )
    extras: list[str] = []
    if basis and basis.grandfather_existing:
        cutoff = basis.grandfather_cutoff_year
        extras.append(
            f"Existing employees hired before {cutoff} remain on the anchor design."
            if cutoff
            else "Existing employees remain on the anchor design."
        )
    if basis and basis.effective_year is not None:
        extras.append(
            f"Alternative designs take effect in {basis.effective_year}; earlier years "
            "reflect the anchor run."
        )
    suffix = (" " + " ".join(extras)) if extras else ""
    return (
        "Employer cost is employer match plus employer core (nonelective) "
        f"contributions, summed across {cohort} in the workforce snapshot "
        f"for each plan year. Employee deferrals and salary are not included. "
        f"{cost_phrase}{suffix}"
    )


def _definitions(report: ScenarioReport) -> list[ReportDefinition]:
    """Cost definitions, worded as on the Studio Cost Comparison page."""
    notes = [
        ReportDefinition(
            term="design",
            text="Plan designs are read from the configuration saved with each "
            "scenario's result, or the current configuration for a scenario without "
            "one. \u201cNot recorded\u201d means the setting is not in that "
            "configuration." + _current_design_note(report),
        ),
        ReportDefinition(
            term="employer_cost",
            text=_employer_cost_note(report),
        ),
        ReportDefinition(
            term="capped_pay",
            text="Cost as % of capped pay divides employer cost by prorated pay for "
            "all employees, including ineligible and terminated employees, capped "
            "employee by employee at the annual IRS 401(a)(17) limit. The total "
            "divides total cost by total capped pay; it is not an average of the "
            "yearly percentages.",
        ),
        ReportDefinition(
            term="participation",
            text="Participation is the share of all employees in the year's "
            "workforce snapshot, including ineligible and terminated employees, who "
            "are enrolled. Average deferral is the average deferral rate across the "
            "same employees, counting those not enrolled as 0%.",
        ),
    ]
    if report.is_comparison:
        anchor = report.anchor.name
        notes.insert(
            2,
            ReportDefinition(
                term="difference",
                text=f"Difference from {anchor} is a scenario's employer cost minus "
                f"{anchor}'s. It reflects every difference between the two runs "
                "\u2014 workforce growth, pay and census as well as plan design "
                "\u2014 so it does not isolate the effect of the design alone.",
            ),
        )
    basis = report.view_basis
    if basis and basis.cost_view == "net" and basis.vesting_schedule_label:
        notes.append(
            ReportDefinition(
                term="forfeitures",
                text=(
                    f"Forfeiture offsets follow the {basis.vesting_schedule_label} "
                    f"schedule and {basis.forfeiture_policy_label} policy. Offsets "
                    "apply the year after the terminations that generated them; "
                    "years without measurable prior-year contribution history show "
                    "gross cost unchanged."
                ),
            )
        )
    return notes
