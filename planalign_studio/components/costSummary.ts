/**
 * The one derivation of the Cost Comparison tables.
 *
 * The Multi-Year Cost and Compensation matrices render these figures, the
 * copy-to-clipboard text is built from them, and the summary workbook is the
 * same object posted to the API (`toSummaryExportRequest`). The server adds
 * names and run provenance but derives nothing, so a figure in the workbook is
 * the figure on the page by construction.
 *
 * A null figure is unavailable, never zero; `notes[field]` says why.
 */
import type {
  CostSummaryExportRequest,
  CostSummaryFiguresPayload,
  CostSummaryView,
  ContributionYearSummary,
  DCPlanAnalytics,
  DCPlanCohort,
  EmployerCostOffsetRow,
  GrandfatheredCostComparisonResponse,
  ScenarioForfeitureSeries,
} from '../services/api';
import { tsvCell } from '../services/spreadsheetSafety';
import { UNAVAILABLE_YEAR_NOTE, unavailableYears } from './effectiveYear';

export type SummaryField = Exclude<keyof CostSummaryFiguresPayload, 'notes'>;
export type SummaryNotes = Partial<Record<SummaryField, string>>;
export type SummaryFigures = Record<SummaryField, number | null> & { notes: SummaryNotes };

export interface SummaryYear extends SummaryFigures {
  year: number;
  /** False when the selected cohort has no employees, and no measured offset, this year. */
  has_data: boolean;
}

export interface ScenarioSummary {
  scenario_id: string;
  is_anchor: boolean;
  years: SummaryYear[];
  totals: SummaryFigures;
}

export interface GrandfatherInput {
  data: GrandfatheredCostComparisonResponse | null;
  loading: boolean;
  error: string | null;
}

export interface NetInput {
  offsets: Map<string, Map<number, EmployerCostOffsetRow>>;
  /** Each scenario's `emptyCohortYears`; absent when grandfathered. */
  emptyYears?: Map<string, Set<number>>;
  policyReducesCost: boolean;
}

export interface CostSummaryInputs {
  analytics: DCPlanAnalytics[];
  /** Display order: anchor first. */
  scenarioIds: string[];
  anchorId: string;
  years: number[];
  cohort: DCPlanCohort;
  /** Null unless existing employees are grandfathered. */
  grandfather: GrandfatherInput | null;
  /** Null in the gross view, and until forfeiture offsets have loaded. */
  net: NetInput | null;
  /** Match/core split is shown. */
  split: boolean;
}

export const ANCHOR_NOTE = 'This is the anchor scenario.';
export const NO_OFFSET_NOTE = 'No forfeiture projection for this year';
const NO_ANCHOR_NOTE = 'The anchor has no figure to compare with.';

const FIELDS: SummaryField[] = [
  'employer_cost', 'employer_cost_vs_anchor', 'cost_pct_of_capped_pay', 'cost_pct_vs_anchor_pp',
  'employer_match', 'employer_core', 'forfeiture_offset', 'reallocated_to_participants',
  'net_employer_cost', 'net_employer_cost_vs_anchor', 'total_compensation',
  'total_compensation_vs_anchor',
];

// ---------------------------------------------------------------------------
// Shared arithmetic
// ---------------------------------------------------------------------------

export function differenceFromAnchor(value: number | null, anchor: number | null): number | null {
  return value === null || anchor === null ? null : value - anchor;
}

/** Cost as a percent of capped pay; zero pay reads as 0%, as the page always has. */
export function costPctOfCappedPay(cost: number | null, cappedPay: number): number | null {
  if (cost === null) return null;
  return cappedPay > 0 ? cost / cappedPay * 100 : 0;
}

function emptyFigures(): SummaryFigures {
  const figures = { notes: {} } as SummaryFigures;
  FIELDS.forEach(field => { figures[field] = null; });
  return figures;
}

function set(figures: SummaryFigures, field: SummaryField, value: number | null, note: string): void {
  figures[field] = value;
  if (value === null) figures.notes[field] = note;
  else delete figures.notes[field];
}

function sum(values: number[]): number {
  return values.reduce((total, value) => total + value, 0);
}

// ---------------------------------------------------------------------------
// Per-year figures
// ---------------------------------------------------------------------------

/**
 * Years with no one left in the cohort that still have a measured offset, from
 * the previous year's leavers (#1462). They cost $0. The server names the empty
 * years because a missing cost row can also mean the cost is unknown. A cohort
 * with no one in any year has nothing to show, as in the report.
 */
export function emptyCohortYears(
  series: Pick<ScenarioForfeitureSeries, 'employer_cost_offsets' | 'empty_cohort_years'>,
): Set<number> {
  const empty = new Set(series.empty_cohort_years);
  if (series.employer_cost_offsets.every(row => empty.has(row.simulation_year))) return new Set();
  return new Set(series.employer_cost_offsets
    .filter(row => row.basis_available && empty.has(row.simulation_year))
    .map(row => row.simulation_year));
}

/** Every year to show: those with a cost, plus the net view's empty years. */
export function comparisonYears(
  analytics: DCPlanAnalytics[], emptyYears: Iterable<Set<number>> = [],
): number[] {
  if (analytics.length === 0) return [];
  const years = new Set<number>();
  analytics.forEach(item => {
    item.contribution_by_year.forEach(year => years.add(year.year));
    // #791: a combined year with no result still gets its column.
    (item.year_sources ?? []).forEach(source => years.add(source.year));
  });
  for (const empty of emptyYears) empty.forEach(year => years.add(year));
  return Array.from(years).sort((a, b) => a - b);
}

function setEmptyCohortYear(figures: SummaryYear, split: boolean): void {
  figures.has_data = true;
  figures.employer_cost = 0;
  figures.cost_pct_of_capped_pay = costPctOfCappedPay(0, 0);
  figures.total_compensation = 0;
  if (split) {
    figures.employer_match = 0;
    figures.employer_core = 0;
  }
}

/** The cost the page shows: gross, or the grandfathered splice when selected. */
export function displayedCost(
  scenarioId: string, yearData: ContributionYearSummary, grandfather: GrandfatherInput | null,
): { value: number | null; note: string } {
  if (!grandfather) return { value: yearData.total_employer_cost, note: '' };
  const row = grandfather.data?.scenarios.find(series => series.scenario_id === scenarioId)
    ?.years.find(item => item.year === yearData.year);
  if (row?.available) return { value: row.total_employer_cost ?? null, note: '' };
  if (grandfather.loading) return { value: null, note: 'Loading grandfathered employer cost.' };
  if (grandfather.error) {
    return { value: null, note: `Grandfathered employer cost request failed: ${grandfather.error}` };
  }
  return {
    value: null,
    note: row?.unavailable_reason ?? 'Grandfathered employer cost has not been loaded.',
  };
}

function setNetYear(figures: SummaryYear, scenarioId: string, net: NetInput): void {
  const row = net.offsets.get(scenarioId)?.get(figures.year) ?? null;
  const reason = row?.unavailable_reason ?? NO_OFFSET_NOTE;
  const applied = row?.basis_available ? (row.offset_amount ?? 0) : null;
  set(figures, 'forfeiture_offset', applied, reason);
  if (!net.policyReducesCost) {
    set(figures, 'reallocated_to_participants',
      row?.basis_available ? (row.participant_allocation ?? 0) : null, reason);
  }
  const cost = figures.employer_cost;
  const netCost = cost === null || applied === null ? null : cost - applied;
  const costNote = figures.has_data ? 'Employer cost is unavailable.' : 'No cost data for this year';
  set(figures, 'net_employer_cost', netCost, `Gross only — ${cost === null ? costNote : reason}`);
}

function yearFigures(
  analytics: DCPlanAnalytics, year: number, inputs: CostSummaryInputs, gaps: Set<number>,
): SummaryYear {
  const yearData = analytics.contribution_by_year.find(item => item.year === year);
  // #791: a year the supplying run never simulated is unavailable, not empty.
  const figures: SummaryYear = { ...emptyFigures(), year, has_data: yearData !== undefined || gaps.has(year) };
  if (gaps.has(year)) {
    FIELDS.forEach(field => { figures.notes[field] = UNAVAILABLE_YEAR_NOTE; });
  } else if (!yearData && inputs.net?.emptyYears?.get(analytics.scenario_id)?.has(year)) {
    setEmptyCohortYear(figures, inputs.split);
  } else if (!yearData) {
    const note = inputs.cohort !== 'all' ? 'No employees in cohort' : 'No cost data for this year';
    FIELDS.forEach(field => { figures.notes[field] = note; });
  } else {
    const cost = displayedCost(analytics.scenario_id, yearData, inputs.grandfather);
    set(figures, 'employer_cost', cost.value, cost.note);
    set(figures, 'cost_pct_of_capped_pay',
      costPctOfCappedPay(cost.value, yearData.total_capped_compensation), cost.note);
    figures.total_compensation = yearData.total_compensation;
    if (inputs.split) {
      figures.employer_match = yearData.total_employer_match;
      figures.employer_core = yearData.total_employer_core;
    }
  }
  if (inputs.net) setNetYear(figures, analytics.scenario_id, inputs.net);
  return figures;
}

// ---------------------------------------------------------------------------
// Horizon totals
// ---------------------------------------------------------------------------

function costTotal(years: SummaryYear[], grandfather: GrandfatherInput | null): SummaryFigures {
  const totals = emptyFigures();
  const present = years.filter(year => year.has_data);
  const costs = present.map(year => year.employer_cost);
  const total = costs.some(cost => cost === null) ? null : sum(costs as number[]);
  const note = grandfather?.loading
    ? 'Loading grandfathered employer cost.'
    : 'Employer cost is unavailable for at least one year.';
  set(totals, 'employer_cost', total, note);
  const pay = present.map(year => year.total_compensation);
  set(totals, 'total_compensation', pay.some(value => value === null) ? null : sum(pay as number[]),
    'Compensation is unavailable for at least one year.');
  return totals;
}

function setNetTotals(
  totals: SummaryFigures, years: SummaryYear[], net: NetInput, hasProjection: boolean,
): void {
  const measurable = years.filter(year => year.forfeiture_offset !== null);
  const none = 'No year has a measurable forfeiture basis.';
  const offset = measurable.length ? sum(measurable.map(year => year.forfeiture_offset ?? 0)) : null;
  set(totals, 'forfeiture_offset', offset, none);
  if (!net.policyReducesCost) {
    set(totals, 'reallocated_to_participants', measurable.length
      ? sum(measurable.map(year => year.reallocated_to_participants ?? 0)) : null, none);
  }
  if (!hasProjection) {
    // Gross is not a net figure to compare with the anchor's.
    set(totals, 'net_employer_cost', null, 'No forfeiture projection for this scenario.');
    return;
  }
  // Years without a measurable offset contribute gross unchanged.
  const gross = totals.employer_cost;
  set(totals, 'net_employer_cost', gross === null ? null : gross - (offset ?? 0),
    totals.notes.employer_cost ?? '');
}

function scenarioTotals(
  analytics: DCPlanAnalytics, years: SummaryYear[], inputs: CostSummaryInputs, gaps: Set<number>,
): SummaryFigures {
  const totals = costTotal(years, inputs.grandfather);
  const cappedPay = sum(analytics.contribution_by_year.map(year => year.total_capped_compensation));
  set(totals, 'cost_pct_of_capped_pay', costPctOfCappedPay(totals.employer_cost, cappedPay),
    totals.notes.employer_cost ?? '');
  if (inputs.split) {
    const component = (key: 'total_employer_match' | 'total_employer_core') => (gaps.size > 0
      ? null : sum(analytics.contribution_by_year.map(year => year[key])));
    set(totals, 'employer_match', component('total_employer_match'), UNAVAILABLE_YEAR_NOTE);
    set(totals, 'employer_core', component('total_employer_core'), UNAVAILABLE_YEAR_NOTE);
  }
  if (inputs.net) {
    const hasProjection = (inputs.net.offsets.get(analytics.scenario_id)?.size ?? 0) > 0;
    setNetTotals(totals, years, inputs.net, hasProjection);
  }
  return totals;
}

// ---------------------------------------------------------------------------
// Differences from the anchor
// ---------------------------------------------------------------------------

const YEAR_DIFFERENCES: Array<[SummaryField, SummaryField]> = [
  ['employer_cost_vs_anchor', 'employer_cost'],
];

const TOTAL_DIFFERENCES: Array<[SummaryField, SummaryField]> = [
  ['employer_cost_vs_anchor', 'employer_cost'],
  ['cost_pct_vs_anchor_pp', 'cost_pct_of_capped_pay'],
  ['net_employer_cost_vs_anchor', 'net_employer_cost'],
  ['total_compensation_vs_anchor', 'total_compensation'],
];

function setDifferences(
  figures: SummaryFigures,
  anchor: SummaryFigures | undefined,
  pairs: Array<[SummaryField, SummaryField]>,
  isAnchor: boolean,
): void {
  pairs.forEach(([target, source]) => {
    if (isAnchor) {
      set(figures, target, null, ANCHOR_NOTE);
      return;
    }
    const value = differenceFromAnchor(figures[source], anchor?.[source] ?? null);
    const note = figures[source] === null
      ? (figures.notes[source] ?? 'No figure for this scenario.')
      : NO_ANCHOR_NOTE;
    set(figures, target, value, note);
  });
}

function withAnchorDifferences(
  scenario: ScenarioSummary, anchor: ScenarioSummary | undefined, net: boolean,
): ScenarioSummary {
  const totalPairs = TOTAL_DIFFERENCES.filter(([target]) =>
    net || target !== 'net_employer_cost_vs_anchor');
  setDifferences(scenario.totals, anchor?.totals, totalPairs, scenario.is_anchor);
  scenario.years.forEach(year => setDifferences(year,
    anchor?.years.find(item => item.year === year.year), YEAR_DIFFERENCES, scenario.is_anchor));
  return scenario;
}

/** Every figure the Cost Comparison tables show, for every selected scenario. */
export function buildCostSummary(inputs: CostSummaryInputs): ScenarioSummary[] {
  const byId = new Map(inputs.analytics.map(item => [item.scenario_id, item]));
  const scenarios = inputs.scenarioIds.flatMap(id => {
    const analytics = byId.get(id);
    if (!analytics) return [];
    const gaps = unavailableYears(analytics);
    const years = inputs.years.map(year => yearFigures(analytics, year, inputs, gaps));
    return [{
      scenario_id: id,
      is_anchor: id === inputs.anchorId,
      years,
      totals: scenarioTotals(analytics, years, inputs, gaps),
    }];
  });
  const anchor = scenarios.find(item => item.is_anchor);
  return scenarios.map(item => withAnchorDifferences(item, anchor, inputs.net !== null));
}

/**
 * Running totals of the annual chart rows. A scenario's first unavailable
 * (null) year makes it, and its difference from the anchor, null from then on.
 */
export function cumulativeCostRows(
  rows: Array<Record<string, number | null>>, scenarioIds: string[], anchorId: string,
): Array<Record<string, number | null>> {
  const runningTotals: Record<string, number> = {};
  const unavailable: Record<string, boolean> = {};
  scenarioIds.forEach(id => {
    runningTotals[id] = 0;
  });

  return rows.map(yearRow => {
    const newRow: Record<string, number | null> = { year: yearRow.year };

    scenarioIds.forEach(id => {
      if (yearRow[id] === null) unavailable[id] = true;
      else runningTotals[id] += yearRow[id] ?? 0;
      newRow[id] = unavailable[id] ? null : runningTotals[id];

      if (anchorId && id !== anchorId) {
        newRow[`${id}_delta`] = differenceFromAnchor(
          unavailable[id] ? null : runningTotals[id],
          unavailable[anchorId] ? null : runningTotals[anchorId],
        );
      }
    });

    return newRow;
  });
}

/** The run each scenario's figures were read from (carried by the analytics response itself). */
export function runIdsFromAnalytics(
  analytics: DCPlanAnalytics[],
): Record<string, string | null> {
  return Object.fromEntries(analytics.map(item => [item.scenario_id, item.run_id ?? null]));
}

/** The workbook request: the same figures, plus the view and the runs they came from. */
export function toSummaryExportRequest(
  summary: ScenarioSummary[],
  view: CostSummaryView,
  runIds: Record<string, string | null | undefined>,
): CostSummaryExportRequest {
  return {
    view,
    scenarios: summary.map(({ scenario_id, years, totals }) => ({
      scenario_id,
      run_id: runIds[scenario_id] ?? null,
      years,
      totals,
    })),
  };
}

// ---------------------------------------------------------------------------
// Display formatting shared by the page's tables and clipboard text
// ---------------------------------------------------------------------------

export const formatCurrency = (value: number): string => {
  if (value >= 1000000) return `$${(value / 1000000).toFixed(2)}M`;
  if (value >= 1000) return `$${(value / 1000).toFixed(1)}K`;
  return `$${value.toFixed(0)}`;
};

export const formatPercent = (value: number, decimals: number = 1): string =>
  `${value.toFixed(decimals)}%`;

export const formatSigned = (value: number): string =>
  `${value >= 0 ? '+' : ''}${formatCurrency(value)}`;

// ---------------------------------------------------------------------------
// Clipboard text for the two matrices
//
// Scenario names and preamble lines are free text, so they go through
// tsvCell() and paste as text. Every other cell is a fixed label or a value
// formatted here from a number (e.g. "+$1.2K", "-$3.0K", "+0.50 pp"), and is
// left as is so it pastes the same way it reads on screen.
// ---------------------------------------------------------------------------

function cellText(year: SummaryYear, value: number | null, format: (value: number) => string): string {
  if (!year.has_data) return '-';
  return value === null ? 'unavailable' : format(value);
}

function pointsText(value: number | null): string {
  return value === null ? '--' : `${value >= 0 ? '+' : ''}${value.toFixed(2)} pp`;
}

function netLines(scenario: ScenarioSummary, name: string): string[] {
  const offset = (value: number | null) => value === null ? 'no measurable basis' : `-${formatCurrency(value)}`;
  const { totals } = scenario;
  return [
    [tsvCell(`${name} — forfeiture offset`), ...scenario.years.map(year => offset(year.forfeiture_offset)),
      offset(totals.forfeiture_offset), '--'].join('\t'),
    [tsvCell(`${name} — net employer cost`),
      ...scenario.years.map(year => year.net_employer_cost === null ? 'gross only' : formatCurrency(year.net_employer_cost)),
      totals.net_employer_cost === null ? 'unavailable' : formatCurrency(totals.net_employer_cost),
      totals.net_employer_cost_vs_anchor === null ? '--' : formatSigned(totals.net_employer_cost_vs_anchor)].join('\t'),
  ];
}

export function costMatrixTSV(
  summary: ScenarioSummary[], years: number[], names: Record<string, string>,
  preamble: string[], net: boolean,
): string {
  const lines = [...preamble.map(tsvCell), ['Scenario', ...years.map(String), 'Total', 'Variance'].join('\t')];
  summary.forEach(scenario => {
    const name = names[scenario.scenario_id] ?? scenario.scenario_id;
    const { totals } = scenario;
    lines.push([tsvCell(name), ...scenario.years.map(year => cellText(year, year.employer_cost, formatCurrency)),
      totals.employer_cost === null ? 'unavailable' : formatCurrency(totals.employer_cost),
      totals.employer_cost_vs_anchor === null ? '--' : formatSigned(totals.employer_cost_vs_anchor),
    ].join('\t'));
    const pct = (value: number) => formatPercent(value, 2);
    lines.push([tsvCell(`${name} — cost % of capped compensation`),
      ...scenario.years.map(year => cellText(year, year.cost_pct_of_capped_pay, pct)),
      totals.cost_pct_of_capped_pay === null ? 'unavailable' : pct(totals.cost_pct_of_capped_pay),
      pointsText(totals.cost_pct_vs_anchor_pp),
    ].join('\t'));
    if (net) lines.push(...netLines(scenario, name));
  });
  return lines.join('\n');
}

export function compensationMatrixTSV(
  summary: ScenarioSummary[], years: number[], names: Record<string, string>, preamble: string[],
): string {
  const lines = [...preamble.map(tsvCell), ['Scenario', ...years.map(String), 'Total', 'Variance'].join('\t')];
  summary.forEach(scenario => {
    const { totals } = scenario;
    lines.push([tsvCell(names[scenario.scenario_id] ?? scenario.scenario_id),
      ...scenario.years.map(year => cellText(year, year.total_compensation, formatCurrency)),
      totals.total_compensation === null ? 'unavailable' : formatCurrency(totals.total_compensation),
      totals.total_compensation_vs_anchor === null ? '--' : formatSigned(totals.total_compensation_vs_anchor),
    ].join('\t'));
  });
  return lines.join('\n');
}
