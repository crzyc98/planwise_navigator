/**
 * E018: Scenario Cost Comparison Redesign
 *
 * Multi-scenario comparison page with:
 * - Sidebar-based scenario selection with search
 * - Anchor/baseline designation for variance calculations
 * - Annual/Cumulative view toggle
 * - Employer Cost Trends chart (BarChart/AreaChart)
 * - Incremental Costs variance chart
 * - Multi-Year Cost Matrix table
 * - Methodology panels
 */

import React, { useState, useEffect, useMemo, useCallback } from 'react';
import { useOutletContext } from 'react-router-dom';
import {
  BarChart, Bar, XAxis, YAxis, CartesianGrid,
  Tooltip, Legend, ResponsiveContainer,
  AreaChart, Area, ComposedChart, Line
} from 'recharts';
import {
  CheckSquare, Square, Search, Filter,
  Anchor, Calendar, DollarSign,
  RefreshCw, AlertCircle, Loader2, FileSpreadsheet, Database,
  TrendingUp, TrendingDown, Info, Calculator,
  Eye, Copy, Check, ArrowUp, ArrowDown
} from 'lucide-react';
import { useCopyToClipboard } from '../hooks/useCopyToClipboard';
import { useChartTheme } from '../hooks/useChartTheme';
import { PlanDesignModal, formatMatchMode } from './PlanDesignModal';
import { describeAssignedDesigns, type AssignedDesignDescription } from './planDesignDescriptions';
import { contributionOff, displayedHiredOnOrAfter } from './planDesignLimits';
import { LayoutContextType } from './Layout';
import SelectedComparisonRuns from './SelectedComparisonRuns';
import ComparisonIntegrityBanner from './ComparisonIntegrityBanner';
import CostBreakdownTooltip from './CostBreakdownTooltip';
import EffectiveYearControl from './EffectiveYearControl';
import {
  GRANDFATHER_BLOCKED,
  NET_BLOCKED,
  effectiveYearBlockedReason,
  effectiveYearOptions,
  restoreEffectiveYear,
  unavailableYears,
} from './effectiveYear';
import { comparisonExportState, createRequestSequence, exportsDisabled, requestKey } from './comparisonRequests';
import { buildCostBreakdownRows, componentKey, restoreCostBreakdown, splitUnavailableReason, type CostBreakdown } from './costBreakdown';
import { buildSeedRangeView, seedRangeHiddenReason, SEED_RANGE_FOOTNOTE } from './seedRanges';
import { useEnsembleCostRanges } from '../hooks/useEnsembleCostRanges';
import {
  buildCostSummary,
  comparisonYears,
  cumulativeCostRows,
  runIdsFromAnalytics,
  compensationMatrixTSV,
  costMatrixTSV,
  differenceFromAnchor,
  displayedCost,
  formatCurrency,
  formatPercent,
  toSummaryExportRequest,
  type GrandfatherInput,
} from './costSummary';
import ReportExportButtons, { type ReportExportFormat } from './ReportExportButtons';
import { reportBasisNote, reportRequest } from './reportExport';
import { CompensationMatrixTable, CostMatrixTable } from './CostSummaryTables';
import {
  ApiError,
  listScenarios,
  compareDCPlanAnalytics,
  compareGrandfatheredCost,
  downloadComparisonExport,
  downloadComparisonSummary,
  downloadScenarioReport,
  ComparisonExportFormat,
  getScenarioConfig,
  getForfeitureProjection,
  listVestingSchedules,
  Scenario,
  DCPlanComparisonResponse,
  ContributionYearSummary,
  CostSummaryView,
  DCPlanCohort,
  EmployerCostOffsetRow,
  ForfeiturePolicy,
  ForfeitureProjectionResponse,
  GrandfatheredCostComparisonResponse,
  VestingScheduleInfo,
  VestingScheduleType,
} from '../services/api';
import { MAX_SCENARIO_SELECTION } from '../constants';

// ============================================================================
// Utility Functions
// ============================================================================

// 134-new-hire-cohort: short segmented-control labels vs. the fuller badge/
// methodology text (ui-contract.md) — kept separate per the contract's note
// that the toggle label stays short.
const COHORT_TOGGLE_LABELS: Record<DCPlanCohort, string> = {
  all: 'All employees',
  new_hires: 'New hires',
  baseline: 'Starting census',
};

function cohortBadgeLabel(cohort: DCPlanCohort, resolvedFirstSimulationYear?: number): string {
  if (cohort === 'new_hires') {
    return `Hired during the simulation (${resolvedFirstSimulationYear ?? '?'}+)`;
  }
  if (cohort === 'baseline') {
    return 'Starting census';
  }
  return '';
}

const VALID_COHORTS: DCPlanCohort[] = ['all', 'new_hires', 'baseline'];

function isValidCohort(value: unknown): value is DCPlanCohort {
  return typeof value === 'string' && (VALID_COHORTS as string[]).includes(value);
}

// ============================================================================
// Net-of-forfeitures view (issue #444)
// ============================================================================

/** Gross is the default; the page renders exactly as it always has. */
type CostView = 'gross' | 'net';

const VALID_COST_VIEWS: CostView[] = ['gross', 'net'];

const COST_VIEW_LABELS: Record<CostView, string> = {
  gross: 'Gross',
  net: 'Net of forfeitures',
};

const VALID_POLICIES: ForfeiturePolicy[] = [
  'offset_employer_contributions',
  'pay_plan_expenses',
  'reallocate_to_participants',
];

const POLICY_LABELS: Record<ForfeiturePolicy, string> = {
  offset_employer_contributions: 'Offset employer contributions',
  pay_plan_expenses: 'Pay plan expenses',
  reallocate_to_participants: 'Reallocate to participants',
};

const POLICY_DESCRIPTIONS: Record<ForfeiturePolicy, string> = {
  offset_employer_contributions:
    "Forfeitures are applied against the next plan year's employer contributions, reducing the sponsor's outlay.",
  pay_plan_expenses:
    "Forfeitures pay plan expenses the sponsor would otherwise fund in cash, reducing the sponsor's outlay.",
  reallocate_to_participants:
    "Forfeitures are reallocated to remaining participants' accounts. The sponsor still funds the full match, so employer cost is not reduced.",
};

/** Only the first two policies reduce what the sponsor actually pays. */
const POLICY_REDUCES_EMPLOYER_COST: Record<ForfeiturePolicy, boolean> = {
  offset_employer_contributions: true,
  pay_plan_expenses: true,
  reallocate_to_participants: false,
};

const DEFAULT_VESTING_SCHEDULE: VestingScheduleType = 'graded_5_year';
const DEFAULT_FORFEITURE_POLICY: ForfeiturePolicy = 'offset_employer_contributions';

function isValidCostView(value: unknown): value is CostView {
  return typeof value === 'string' && (VALID_COST_VIEWS as string[]).includes(value);
}

function isValidPolicy(value: unknown): value is ForfeiturePolicy {
  return typeof value === 'string' && (VALID_POLICIES as string[]).includes(value);
}

// ============================================================================
// LocalStorage Helpers for Persisting Comparison Preferences
// ============================================================================

const STORAGE_KEY_PREFIX = 'planalign_comparison_';

interface ComparisonPrefs {
  selectedIds: string[];
  anchorId: string;
  cohort: DCPlanCohort;
  // #444: the net-of-forfeitures selections persist alongside the existing keys.
  costView?: CostView;
  costBreakdown?: CostBreakdown;
  vestingSchedule?: VestingScheduleType;
  forfeiturePolicy?: ForfeiturePolicy;
  grandfatherExisting?: boolean;
  grandfatherCutoffYear?: number;
  effectiveYear?: number;
}

function saveComparisonPrefs(
  workspaceId: string,
  prefs: ComparisonPrefs
) {
  try {
    localStorage.setItem(`${STORAGE_KEY_PREFIX}${workspaceId}`, JSON.stringify(prefs));
  } catch (e) {
    console.warn('Failed to save comparison preferences:', e);
  }
}

function loadComparisonPrefs(
  workspaceId: string
): {
  selectedIds: string[];
  anchorId: string;
  cohort?: unknown;
  costView?: unknown;
  costBreakdown?: unknown;
  vestingSchedule?: unknown;
  forfeiturePolicy?: unknown;
  grandfatherExisting?: unknown;
  grandfatherCutoffYear?: unknown;
  effectiveYear?: unknown;
} | null {
  try {
    const stored = localStorage.getItem(`${STORAGE_KEY_PREFIX}${workspaceId}`);
    if (stored) {
      return JSON.parse(stored);
    }
  } catch (e) {
    console.warn('Failed to load comparison preferences:', e);
  }
  return null;
}

// ============================================================================
// Sub-Components
// ============================================================================

/**
 * One-line summaries of the anchor scenario's actual employer-contribution
 * design, read from the config the page already fetches. Returns null when the
 * config has not loaded — the caller says so rather than showing a default,
 * because a wrong plan design here reads as fact.
 */
type PlanSummary = { core: string; match: string };

const PLAN_WIDE_TEXT = { core: 'Uses plan-wide core contribution', match: 'Uses plan-wide match' } as const;
const OFF_TEXT = {
  core: 'Disabled — this scenario pays no employer core contribution.',
  match: 'Disabled — this scenario pays no employer match.',
} as const;

/** One contribution's line when designs are assigned, or null when no design sets its own formula. */
const assignedBenefitSummary = (
  config: Record<string, unknown>,
  assigned: AssignedDesignDescription[],
  kind: 'core' | 'match',
): string | null => {
  if (contributionOff(config, kind)) return OFF_TEXT[kind];
  if (assigned.every(design => design[kind] === PLAN_WIDE_TEXT[kind])) return null;
  const body = assigned.length === 1
    ? `${assigned[0][kind]}.`
    : assigned.map(design => `${design.who} (${design.id}): ${design[kind]}.`).join(' ');
  const cutoff = displayedHiredOnOrAfter(config, kind);
  const noneKey = kind === 'core' ? 'coreIsNone' : 'matchIsNone';
  const paysSomeone = !assigned.every(design => design[noneKey] || design[kind] === 'Not recorded');
  return cutoff && paysSomeone ? `${body} Applies only to employees hired on or after ${cutoff}.` : body;
};

export const derivePlanSummary = (config: Record<string, any> | null): PlanSummary | null => {
  const page = pagePlanSummary(config);
  const assigned = describeAssignedDesigns(config);
  if (!assigned || !config) return page;
  // A design with no block of its own pays the page's formula, so state that formula.
  return {
    core: assignedBenefitSummary(config, assigned, 'core') ?? page?.core ?? 'Formula not recorded.',
    match: assignedBenefitSummary(config, assigned, 'match') ?? page?.match ?? 'Formula not recorded.',
  };
};

const pagePlanSummary = (config: Record<string, any> | null): PlanSummary | null => {
  const coreCutoff = displayedHiredOnOrAfter(config, 'core');
  const matchCutoff = displayedHiredOnOrAfter(config, 'match');
  const dc = config?.dc_plan;
  if (!dc) {
    if (!coreCutoff && !matchCutoff) return null;
    return {
      core: coreCutoff
        ? `Applies only to employees hired on or after ${coreCutoff} (formula not recorded).`
        : 'Formula not recorded.',
      match: matchCutoff
        ? `Applies only to employees hired on or after ${matchCutoff} (formula not recorded).`
        : 'Formula not recorded.',
    };
  }

  // Rates are stored as fractions; the naive ×100 renders 0.035 as 3.5000000000000004.
  const pct = (fraction: number | null | undefined) => +((fraction ?? 0) * 100).toFixed(2);

  const rateRange = (schedule: any[]) => {
    const rates = schedule.map(t => t.contribution_rate).filter((r): r is number => r != null);
    if (rates.length === 0) return '--';
    return `${pct(Math.min(...rates))}%–${pct(Math.max(...rates))}%`;
  };

  let core: string;
  const coreOff = contributionOff(config ?? {}, 'core');
  if (coreOff) {
    core = 'Disabled — this scenario pays no employer core contribution.';
  } else if (dc.core_status === 'graded_by_service') {
    core = `Graded by service, ${rateRange(dc.core_graded_schedule ?? [])} of eligible compensation.`;
  } else if (dc.core_status === 'points_based') {
    const minService = dc.core_points_min_service_years != null
      ? ` ${dc.core_points_pre_service_rate ?? '--'}% until ${dc.core_points_min_service_years} years of service.`
      : '';
    core = `Points-based, ${rateRange(dc.core_points_schedule ?? [])} of eligible compensation.${minService}`;
  } else if (dc.core_status === 'age_banded') {
    core = `Age-banded, ${rateRange(dc.core_age_schedule ?? [])} of eligible compensation.`;
  } else {
    core = `Flat ${dc.core_contribution_rate_percent ?? '--'}% of eligible compensation.`;
  }

  const rawIntegration = config?.employer_core_contribution?.integration;
  const integration = dc.core_integration_enabled !== undefined
    ? {
        enabled: dc.core_integration_enabled,
        levelMode: dc.core_integration_level_mode,
        levelValue: dc.core_integration_level_value,
        disparityRate: dc.core_integration_disparity_rate,
        disparityRatePercent: dc.core_integration_disparity_rate_percent,
      }
    : rawIntegration && {
        enabled: rawIntegration.enabled,
        levelMode: rawIntegration.level_mode,
        levelValue: rawIntegration.level_value,
        disparityRate: rawIntegration.disparity_rate,
        disparityRatePercent: undefined,
      };
  if (!coreOff && integration?.enabled) {
    const disparityRate = integration.disparityRatePercent ?? pct(integration.disparityRate);
    let integrationLevel = 'the Social Security wage base';
    if (integration.levelMode === 'percent_of_ss_wage_base') {
      integrationLevel = `${integration.levelValue}% of the Social Security wage base`;
    } else if (integration.levelMode === 'fixed_dollar') {
      integrationLevel = `$${Number(integration.levelValue).toLocaleString()}`;
    }
    core = `${core.slice(0, -1)}, plus ${disparityRate}% above ${integrationLevel}.`;
  }
  if (coreCutoff) {
    core = `${core} Applies only to employees hired on or after ${coreCutoff}.`;
  }

  let match: string;
  const tiers: any[] = dc.match_tiers ?? [];
  if (contributionOff(config ?? {}, 'match')) {
    match = 'Disabled — this scenario pays no employer match.';
  } else if (dc.match_status === 'deferral_based' && tiers.length === 1) {
    const tier = tiers[0];
    match = `${pct(tier.match_rate)}% on the first ${pct(tier.employee_max)}% deferred.`;
  } else if (dc.match_status === 'deferral_based' && tiers.length > 1) {
    match = `${tiers.length} deferral tiers, capped at ${pct(dc.match_cap_percent)}% of pay.`;
  } else {
    match = `${formatMatchMode(dc.match_status)}, capped at ${pct(dc.match_cap_percent)}% of pay.`;
  }
  if (matchCutoff) {
    match = `${match} Applies only to employees hired on or after ${matchCutoff}.`;
  }

  return { core, match };
};

// Custom legend that respects the order of items passed to it
interface CustomLegendProps {
  items: Array<{ name: string; color: string; opacity?: number }>;
}

const CustomLegend: React.FC<CustomLegendProps> = ({ items }) => {
  const chartTheme = useChartTheme();
  return (
    <div className="flex flex-wrap justify-center gap-4 mt-2">
      {items.map((item, index) => (
        <div key={index} className="flex items-center gap-1.5">
          <div
            className="w-3 h-3 rounded-full"
            style={{ backgroundColor: item.color, opacity: item.opacity ?? 1 }}
          />
          <span className="text-xs" style={{ color: chartTheme.legendText }}>{item.name}</span>
        </div>
      ))}
    </div>
  );
};

const EmptyState = ({ message, onRefresh }: { message: string; onRefresh?: () => void }) => (
  <div className="flex flex-col items-center justify-center h-96 text-ink-subtle">
    <AlertCircle size={48} className="mb-4" />
    <h3 className="text-lg font-semibold text-ink-muted mb-2">No Data Available</h3>
    <p className="text-sm text-ink-muted mb-4 text-center max-w-md">{message}</p>
    {onRefresh && (
      <button
        onClick={onRefresh}
        className="flex items-center px-4 py-2 bg-brand-green text-ink-inverse rounded-lg text-sm font-medium hover:bg-brand-dark transition-colors"
      >
        <RefreshCw size={16} className="mr-2" />
        Refresh Data
      </button>
    )}
  </div>
);

const ErrorState = ({ message, onRetry }: { message: string; onRetry: () => void }) => (
  <div className="flex flex-col items-center justify-center h-96 text-danger-ink">
    <AlertCircle size={48} className="mb-4" />
    <h3 className="text-lg font-semibold text-danger-ink mb-2">Failed to Load Data</h3>
    <p className="text-sm text-ink-muted mb-4 text-center max-w-md">{message}</p>
    <button
      onClick={onRetry}
      className="flex items-center px-4 py-2 bg-danger-solid text-ink-inverse rounded-lg text-sm font-medium hover:bg-danger-solid-hover transition-colors"
    >
      <RefreshCw size={16} className="mr-2" />
      Retry
    </button>
  </div>
);

// 134-new-hire-cohort (FR-009, ui-contract.md): visually distinct from the
// existing anchor/plan chips so it reads as a filter indicator, not a title.
const CohortBadge = ({ cohort, resolvedFirstSimulationYear }: {
  cohort: DCPlanCohort;
  resolvedFirstSimulationYear?: number;
}) => {
  if (cohort === 'all') return null;
  return (
    <span className="inline-flex shrink-0 items-center whitespace-nowrap rounded-full border border-info-border bg-info-surface px-2 py-1 text-[10px] font-bold uppercase leading-none tracking-wide text-info-ink">
      {cohortBadgeLabel(cohort, resolvedFirstSimulationYear)}
    </span>
  );
};

const LoadingState = () => (
  <div className="flex flex-col items-center justify-center h-96 text-ink-subtle">
    <Loader2 size={48} className="mb-4 animate-spin" />
    <h3 className="text-lg font-semibold text-ink-muted">Loading comparison data...</h3>
  </div>
);

// ============================================================================
// Main Component
// ============================================================================

const EXPORT_OPTIONS = [
  {
    format: 'xlsx',
    label: 'Excel',
    title: 'Download workforce snapshots and census for the selected scenarios (.xlsx)',
    Icon: FileSpreadsheet,
  },
  {
    format: 'hyper',
    label: 'Tableau',
    title: 'Download workforce snapshots and census for the selected scenarios (.hyper)',
    Icon: Database,
  },
  {
    format: 'parquet',
    label: 'Parquet',
    title: 'Download workforce snapshots, census, and metadata as Parquet files (.zip)',
    Icon: Database,
  },
] as const satisfies ReadonlyArray<{
  format: ComparisonExportFormat;
  label: string;
  title: string;
  Icon: typeof Database;
}>;

export default function ScenarioCostComparison() {
  const chartTheme = useChartTheme();
  // -------------------------------------------------------------------------
  // Context: Active Workspace from Layout
  // -------------------------------------------------------------------------
  const { activeWorkspace } = useOutletContext<LayoutContextType>();

  // -------------------------------------------------------------------------
  // State: Scenario Selection
  // -------------------------------------------------------------------------
  const [scenarios, setScenarios] = useState<Scenario[]>([]);
  const [selectedScenarioIds, setSelectedScenarioIds] = useState<string[]>([]);
  const [anchorScenarioId, setAnchorScenarioId] = useState<string>('');
  // Track which workspace the current selection belongs to (prevents saving stale data on workspace switch)
  const [selectionWorkspaceId, setSelectionWorkspaceId] = useState<string>('');

  // -------------------------------------------------------------------------
  // State: View Configuration
  // -------------------------------------------------------------------------
  const [viewMode, setViewMode] = useState<'annual' | 'cumulative'>('annual');
  const [searchQuery, setSearchQuery] = useState('');
  const [cohort, setCohort] = useState<DCPlanCohort>('all');

  // -------------------------------------------------------------------------
  // State: API Data & UI State
  // -------------------------------------------------------------------------
  const [comparisonData, setComparisonData] = useState<DCPlanComparisonResponse | null>(null);
  /** The request `comparisonData` or `error` answers; null while one is loading. */
  const [settledComparisonKey, setSettledComparisonKey] = useState<string | null>(null);
  const [comparisonRequests] = useState(createRequestSequence);
  const [loadingScenarios, setLoadingScenarios] = useState(true); // Start true since we fetch on mount
  const [error, setError] = useState<string | null>(null);
  const [anchorConfig, setAnchorConfig] = useState<Record<string, any> | null>(null);
  const [showPlanDesign, setShowPlanDesign] = useState(false);

  // -------------------------------------------------------------------------
  // Net of forfeitures (issue #444). Default is Gross: with this off the page
  // renders exactly the numbers it always has.
  // -------------------------------------------------------------------------
  const [costView, setCostView] = useState<CostView>('gross');
  const [costBreakdown, setCostBreakdown] = useState<CostBreakdown>('total');
  const [vestingSchedule, setVestingSchedule] = useState<VestingScheduleType>(DEFAULT_VESTING_SCHEDULE);
  const [forfeiturePolicy, setForfeiturePolicy] = useState<ForfeiturePolicy>(DEFAULT_FORFEITURE_POLICY);
  const [schedules, setSchedules] = useState<VestingScheduleInfo[]>([]);
  const [forfeitureData, setForfeitureData] = useState<ForfeitureProjectionResponse | null>(null);
  const [settledForfeitureKey, setSettledForfeitureKey] = useState<string | null>(null);
  const [forfeitureRequests] = useState(createRequestSequence);
  const [forfeitureError, setForfeitureError] = useState<string | null>(null);
  const [grandfatherExisting, setGrandfatherExisting] = useState(false);
  const splitDisabledReason = splitUnavailableReason(costView, grandfatherExisting);
  const splitActive = costBreakdown === 'split' && splitDisabledReason === null;
  const [grandfatherCutoffYear, setGrandfatherCutoffYear] = useState<number | null>(null);
  const [grandfatherData, setGrandfatherData] = useState<GrandfatheredCostComparisonResponse | null>(null);
  const [grandfatherLoading, setGrandfatherLoading] = useState(false);
  const [grandfatherError, setGrandfatherError] = useState<string | null>(null);
  // #791: null is the first simulation year, where the page is unchanged.
  const [effectiveYear, setEffectiveYear] = useState<number | null>(null);
  const effectiveYearBlocked = effectiveYearBlockedReason(grandfatherExisting, costView);
  const requestedEffectiveYear = effectiveYearBlocked === null ? effectiveYear : null;
  // Only a set effective year makes the comparison depend on the anchor.
  const effectiveAnchorId = requestedEffectiveYear === null ? '' : anchorScenarioId;

  // #1462: loading is worked out from the request the controls describe, so data
  // fetched for other settings is stale from the render that changed them.
  const comparisonKey = requestKey(
    activeWorkspace?.id, selectedScenarioIds, cohort, effectiveAnchorId, requestedEffectiveYear,
  );
  const loading = selectedScenarioIds.length > 0 && settledComparisonKey !== comparisonKey;
  const exportState = comparisonExportState({
    key: comparisonKey,
    settledKey: settledComparisonKey,
    hasData: comparisonData !== null,
    effectiveYear: requestedEffectiveYear,
  });
  const forfeitureKey = requestKey(
    activeWorkspace?.id, selectedScenarioIds, cohort, vestingSchedule, forfeiturePolicy,
  );
  const forfeitureLoading = costView === 'net' && !grandfatherExisting
    && selectedScenarioIds.length > 0 && settledForfeitureKey !== forfeitureKey;
  const [exporting, setExporting] = useState<ComparisonExportFormat | 'summary' | null>(null);
  const [reportBusy, setReportBusy] = useState<ReportExportFormat | null>(null);
  const exportsBlocked = exportsDisabled({
    state: exportState,
    selectedCount: selectedScenarioIds.length,
    busy: exporting !== null || reportBusy !== null,
  });
  const [reportSubtitle, setReportSubtitle] = useState('');
  const [reportIncludeAppendix, setReportIncludeAppendix] = useState(true);
  const [exportError, setExportError] = useState<string | null>(null);

  // -------------------------------------------------------------------------
  // Copy to Clipboard Hooks
  // -------------------------------------------------------------------------
  const { copy, copied, error: costCopyError } = useCopyToClipboard();
  const { copy: copyCompensation, copied: copiedCompensation, error: compensationCopyError } = useCopyToClipboard();

  // -------------------------------------------------------------------------
  // Derived Data: Completed Scenarios
  // -------------------------------------------------------------------------
  const completedScenarios = useMemo(() =>
    scenarios.filter(s => s.has_selected_result === true),
    [scenarios]
  );

  // -------------------------------------------------------------------------
  // Derived Data: Filtered Scenarios (search)
  // -------------------------------------------------------------------------
  const filteredScenarios = useMemo(() =>
    completedScenarios.filter(s =>
      s.name.toLowerCase().includes(searchQuery.toLowerCase())
    ),
    [completedScenarios, searchQuery]
  );

  // -------------------------------------------------------------------------
  // Derived Data: Anchor Analytics
  // -------------------------------------------------------------------------
  const anchorAnalytics = useMemo(() =>
    comparisonData?.analytics.find(a => a.scenario_id === anchorScenarioId),
    [comparisonData, anchorScenarioId]
  );

  // -------------------------------------------------------------------------
  // Derived Data: Years from comparison data
  // -------------------------------------------------------------------------
  const years = useMemo(() => comparisonYears(
    comparisonData?.analytics ?? [],
    costView === 'net' && !grandfatherExisting && !forfeitureLoading
      ? forfeitureData?.scenarios.flatMap(series => series.employer_cost_offsets)
      : undefined,
  ), [comparisonData, costView, grandfatherExisting, forfeitureLoading, forfeitureData]);

  // -------------------------------------------------------------------------
  // Derived Data: Seed ranges beside gross employer cost
  // -------------------------------------------------------------------------
  const loadedScenarioIds = useMemo(
    () => (comparisonData?.analytics ?? []).map(a => a.scenario_id),
    [comparisonData]
  );
  const ensembleRanges = useEnsembleCostRanges(activeWorkspace?.id, loadedScenarioIds, anchorScenarioId);
  const seedRanges = useMemo(() => buildSeedRangeView(ensembleRanges), [ensembleRanges]);
  /** The effective year the API applied; null when designs apply from the first year. */
  const appliedEffectiveYear = comparisonData?.effective_year ?? null;
  const effectiveYearChoices = useMemo(
    () => effectiveYearOptions(anchorAnalytics?.resolved_first_simulation_year, years),
    [anchorAnalytics, years]
  );
  // #791: a saved year outside these runs' years falls back to the first year.
  useEffect(() => {
    if (effectiveYear !== null && effectiveYearChoices.length > 0
        && !effectiveYearChoices.includes(effectiveYear)) {
      setEffectiveYear(null);
    }
  }, [effectiveYear, effectiveYearChoices]);
  const unavailableByScenario = useMemo(() => new Map(
    (comparisonData?.analytics ?? []).map(a => [a.scenario_id, unavailableYears(a)])
  ), [comparisonData]);
  const seedRangesHidden = seedRangeHiddenReason(cohort, grandfatherExisting, appliedEffectiveYear !== null);
  const seedRangeFor = (id: string) => (seedRangesHidden === null ? seedRanges.rows.get(id) : undefined);

  useEffect(() => {
    if (grandfatherCutoffYear === null && anchorAnalytics) {
      setGrandfatherCutoffYear(anchorAnalytics.resolved_first_simulation_year);
    }
  }, [anchorAnalytics, grandfatherCutoffYear]);

  const grandfatherInput = useMemo<GrandfatherInput | null>(() => grandfatherExisting
    ? { data: grandfatherData, loading: grandfatherLoading, error: grandfatherError }
    : null,
  [grandfatherExisting, grandfatherData, grandfatherLoading, grandfatherError]);

  const displayedCostFor = useCallback((
    scenarioId: string,
    yearData: ContributionYearSummary
  ): number | null => displayedCost(scenarioId, yearData, grandfatherInput).value,
  [grandfatherInput]);

  // -------------------------------------------------------------------------
  // Derived Data: Forfeiture offsets (#444)
  // -------------------------------------------------------------------------
  /** Net figures only render once the offsets and gross cost for this view have both arrived. */
  const netActive = costView === 'net' && !loading && (
    grandfatherExisting ? grandfatherData !== null : forfeitureData !== null && !forfeitureLoading
  );

  const reportView = useMemo(() => ({
    cohort,
    costView,
    vestingSchedule: costView === 'net' ? vestingSchedule : undefined,
    forfeiturePolicy: costView === 'net' ? forfeiturePolicy : undefined,
    grandfatherExisting,
    grandfatherCutoffYear: grandfatherExisting ? grandfatherCutoffYear : null,
    effectiveYear: appliedEffectiveYear,
    subtitle: reportSubtitle,
    includeAppendix: reportIncludeAppendix,
  }), [
    cohort,
    costView,
    vestingSchedule,
    forfeiturePolicy,
    grandfatherExisting,
    grandfatherCutoffYear,
    appliedEffectiveYear,
    reportSubtitle,
    reportIncludeAppendix,
  ]);
  const reportNote = reportBasisNote(reportView);

  const policyReducesCost = POLICY_REDUCES_EMPLOYER_COST[forfeiturePolicy];

  const offsetsByScenario = useMemo(() => {
    const map = new Map<string, Map<number, EmployerCostOffsetRow>>();
    const source = grandfatherExisting
      ? grandfatherData?.scenarios
      : forfeitureData?.scenarios;
    source?.forEach(series => {
      const byYear = new Map<number, EmployerCostOffsetRow>();
      series.employer_cost_offsets.forEach(row => byYear.set(row.simulation_year, row));
      map.set(series.scenario_id, byYear);
    });
    return map;
  }, [forfeitureData, grandfatherData, grandfatherExisting]);

  const offsetFor = useCallback(
    (scenarioId: string, year: number): EmployerCostOffsetRow | null =>
      offsetsByScenario.get(scenarioId)?.get(year) ?? null,
    [offsetsByScenario]
  );

  /**
   * The applied offset for one scenario-year, or null when it has no measurable
   * basis — a scenario's first year, and any year whose source terminations
   * accrued their employer money before the horizon. Null renders as a flagged
   * gap; it is never collapsed to $0.
   */
  const appliedOffset = useCallback(
    (scenarioId: string, year: number): number | null => {
      const row = offsetFor(scenarioId, year);
      if (!row || !row.basis_available) return null;
      return row.offset_amount ?? 0;
    },
    [offsetFor]
  );

  // -------------------------------------------------------------------------
  // Derived Data: Processed Chart Data
  // -------------------------------------------------------------------------
  const processedData = useMemo(() => {
    if (!comparisonData || years.length === 0) return [];

    // Build year -> scenario -> cost map
    const yearDataMap = new Map<number, Map<string, number | null>>();
    years.forEach(year => yearDataMap.set(year, new Map()));

    comparisonData.analytics.forEach(analytics => {
      const scenarioId = analytics.scenario_id;
      analytics.contribution_by_year.forEach(yearData => {
        const yearMap = yearDataMap.get(yearData.year);
        if (yearMap) {
          yearMap.set(scenarioId, displayedCostFor(scenarioId, yearData));
        }
      });
    });

    // Transform to chart data
    let data = years.map(year => {
      const yearMap = yearDataMap.get(year) || new Map();
      const row: Record<string, number | null> = { year };

      selectedScenarioIds.forEach(id => {
        row[id] = yearMap.get(id)
          ?? (grandfatherExisting || unavailableByScenario.get(id)?.has(year) ? null : 0);
        // Calculate delta from anchor
        if (anchorScenarioId && id !== anchorScenarioId) {
          const anchorValue = yearMap.get(anchorScenarioId)
            ?? (grandfatherExisting ? null : 0);
          row[`${id}_delta`] = differenceFromAnchor(row[id], anchorValue);
        }
      });

      return row;
    });

    // Apply cumulative transformation if needed
    if (viewMode === 'cumulative') {
      data = cumulativeCostRows(data, selectedScenarioIds, anchorScenarioId);
    }

    return data;
  }, [comparisonData, selectedScenarioIds, anchorScenarioId, viewMode, years,
      displayedCostFor, grandfatherExisting, unavailableByScenario]);

  // -------------------------------------------------------------------------
  // Derived Data: Chart rows augmented with offset / net series (#444)
  // -------------------------------------------------------------------------
  /**
   * In Gross view this is the same array the chart has always been given.
   * In Net view each scenario gains `<id>_offset` and `<id>_net` keys.
   *
   * Cumulative net is cumulative gross minus the offsets accumulated so far,
   * and stays null until the first year with a measurable offset — a running
   * total that silently treated unmeasurable years as zero-offset would
   * overstate the saving.
   */
  const chartData = useMemo<Array<Record<string, number | null>>>(() => {
    if (!netActive) return processedData;

    const runningOffset: Record<string, number> = {};
    const anyBasisYet: Record<string, boolean> = {};

    return processedData.map(row => {
      const year = row.year;
      if (year === null) return row;
      const augmented: Record<string, number | null> = { ...row };

      selectedScenarioIds.forEach(id => {
        const applied = appliedOffset(id, year);
        if (applied !== null) {
          runningOffset[id] = (runningOffset[id] ?? 0) + applied;
          anyBasisYet[id] = true;
        }

        const grossValue = row[id] ?? 0;
        if (viewMode === 'cumulative') {
          augmented[`${id}_offset`] = anyBasisYet[id] ? runningOffset[id] : null;
          augmented[`${id}_net`] = anyBasisYet[id]
            ? grossValue - (runningOffset[id] ?? 0)
            : null;
        } else {
          augmented[`${id}_offset`] = applied;
          augmented[`${id}_net`] = applied === null ? null : grossValue - applied;
        }
      });

      return augmented;
    });
  }, [netActive, processedData, selectedScenarioIds, appliedOffset, viewMode]);

  const costTrendData = useMemo(() => splitActive
    ? buildCostBreakdownRows(chartData, comparisonData?.analytics ?? [], selectedScenarioIds, viewMode === 'cumulative')
    : chartData,
  [splitActive, chartData, comparisonData, selectedScenarioIds, viewMode]);

  // -------------------------------------------------------------------------
  // Derived Data: Ordered Scenario IDs (anchor first, then rest in user order)
  // -------------------------------------------------------------------------
  const orderedScenarioIds = useMemo(() => {
    if (!anchorScenarioId) return selectedScenarioIds;
    const nonAnchor = selectedScenarioIds.filter(id => id !== anchorScenarioId);
    return [anchorScenarioId, ...nonAnchor];
  }, [selectedScenarioIds, anchorScenarioId]);

  // -------------------------------------------------------------------------
  // Derived Data: the cost tables, also posted as the summary workbook
  // -------------------------------------------------------------------------
  const costSummary = useMemo(() => buildCostSummary({
    analytics: comparisonData?.analytics ?? [],
    scenarioIds: orderedScenarioIds,
    anchorId: anchorScenarioId,
    years,
    cohort,
    grandfather: grandfatherInput,
    net: netActive ? { offsets: offsetsByScenario, policyReducesCost } : null,
    split: splitActive,
  }), [comparisonData, orderedScenarioIds, anchorScenarioId, years, cohort, grandfatherInput,
      netActive, offsetsByScenario, policyReducesCost, splitActive]);

  const scenarioNames = useMemo(() => Object.fromEntries(
    (comparisonData?.analytics ?? []).map(item => [
      item.scenario_id,
      comparisonData?.scenario_names[item.scenario_id] || item.scenario_name || item.scenario_id,
    ])
  ), [comparisonData]);

  const anchorSummary = useMemo(() => {
    const anchor = costSummary.find(item => item.is_anchor);
    if (!anchorAnalytics || !anchor) return null;
    return {
      name: anchorAnalytics.scenario_name,
      yearCount: anchorAnalytics.contribution_by_year.length,
      totalCost: anchor.totals.employer_cost,
      totalCostPctOfCappedCompensation: anchor.totals.cost_pct_of_capped_pay,
    };
  }, [anchorAnalytics, costSummary]);

  // -------------------------------------------------------------------------
  // Derived Data: Consistent Color Map for Scenarios
  // -------------------------------------------------------------------------
  const scenarioColorMap = useMemo(() => {
    const map: Record<string, string> = {};
    let colorIdx = 0;
    // Use orderedScenarioIds so colors are stable relative to display order
    orderedScenarioIds.forEach(id => {
      if (id !== anchorScenarioId) {
        map[id] = chartTheme.colorAt(colorIdx);
        colorIdx++;
      }
    });
    return map;
  }, [orderedScenarioIds, anchorScenarioId]);

  // -------------------------------------------------------------------------
  // API Functions
  // -------------------------------------------------------------------------
  const fetchScenarios = useCallback(async (workspaceId: string) => {
    setLoadingScenarios(true);
    try {
      const data = await listScenarios(workspaceId);
      setScenarios(data);

      const completed = data.filter(s => s.has_selected_result === true);
      const completedIds = new Set(completed.map(s => s.id));

      // Try to restore saved preferences
      const savedPrefs = loadComparisonPrefs(workspaceId);
      setCostBreakdown(restoreCostBreakdown(savedPrefs?.costBreakdown));
      if (savedPrefs) {
        // Keep scenarios that still have selected successful results.
        const validSelectedIds = savedPrefs.selectedIds.filter(id => completedIds.has(id));
        const validAnchorId = completedIds.has(savedPrefs.anchorId) ? savedPrefs.anchorId : '';
        // FR-008: an unrecognized/corrupted stored cohort value falls back to 'all'
        // rather than blocking selectedIds/anchorId restoration.
        setCohort(isValidCohort(savedPrefs.cohort) ? savedPrefs.cohort : 'all');
        // #444: same tolerance as the cohort — a corrupted value falls back to
        // the default rather than blocking the selection restore.
        const restoredCostView = isValidCostView(savedPrefs.costView) ? savedPrefs.costView : 'gross';
        setCostView(restoredCostView);
        // #791: a later effective year never restores alongside a view it can't combine with.
        setEffectiveYear(
          savedPrefs.grandfatherExisting === true || restoredCostView === 'net'
            ? null
            : restoreEffectiveYear(savedPrefs.effectiveYear)
        );
        setForfeiturePolicy(
          isValidPolicy(savedPrefs.forfeiturePolicy)
            ? savedPrefs.forfeiturePolicy
            : DEFAULT_FORFEITURE_POLICY
        );
        setGrandfatherExisting(savedPrefs.grandfatherExisting === true);
        setGrandfatherCutoffYear(
          typeof savedPrefs.grandfatherCutoffYear === 'number'
            ? savedPrefs.grandfatherCutoffYear
            : null
        );
        if (typeof savedPrefs.vestingSchedule === 'string') {
          setVestingSchedule(savedPrefs.vestingSchedule as VestingScheduleType);
        }

        if (validSelectedIds.length > 0) {
          // Restore saved selection
          setSelectedScenarioIds(validSelectedIds);
          setAnchorScenarioId(validAnchorId || validSelectedIds[0]);
          setSelectionWorkspaceId(workspaceId);
          return;
        }
      }

      // Fall back to auto-selection: find "baseline" scenario
      if (completed.length >= 1) {
        const baselineScenario = completed.find(
          s => s.name.toLowerCase() === 'baseline'
        );

        if (baselineScenario) {
          // Use "baseline" as anchor, select first other scenario too
          const others = completed.filter(s => s.id !== baselineScenario.id);
          const initialSelection = others.length > 0
            ? [baselineScenario.id, others[0].id]
            : [baselineScenario.id];
          setSelectedScenarioIds(initialSelection);
          setAnchorScenarioId(baselineScenario.id);
        } else if (completed.length >= 2) {
          // No "baseline", select first two
          setSelectedScenarioIds([completed[0].id, completed[1].id]);
          setAnchorScenarioId(completed[0].id);
        } else {
          // Only one scenario has successful results.
          setSelectedScenarioIds([completed[0].id]);
          setAnchorScenarioId(completed[0].id);
        }
        setSelectionWorkspaceId(workspaceId);
      } else {
        setSelectedScenarioIds([]);
        setAnchorScenarioId('');
        setSelectionWorkspaceId(workspaceId);
      }
    } catch (err) {
      console.error('Failed to fetch scenarios:', err);
      setScenarios([]);
    } finally {
      setLoadingScenarios(false);
    }
  }, []);

  const handleExport = useCallback(async (format: ComparisonExportFormat) => {
    if (!activeWorkspace?.id || selectedScenarioIds.length === 0) return;
    setExporting(format);
    setExportError(null);
    try {
      await downloadComparisonExport(
        activeWorkspace.id,
        selectedScenarioIds,
        format,
        selectedScenarioIds.includes(anchorScenarioId) ? anchorScenarioId : undefined,
        appliedEffectiveYear ?? undefined,
      );
    } catch (err) {
      setExportError(err instanceof Error ? err.message : 'Export failed');
    } finally {
      setExporting(null);
    }
  }, [activeWorkspace?.id, selectedScenarioIds, anchorScenarioId, appliedEffectiveYear]);

  const handleReportExport = useCallback(async (format: ReportExportFormat) => {
    const request = reportRequest(selectedScenarioIds, anchorScenarioId, format, reportView);
    if (!activeWorkspace?.id || !request) return;
    setReportBusy(format);
    setExportError(null);
    try {
      await downloadScenarioReport(activeWorkspace.id, request.scenarioId, request.options);
    } catch (err) {
      setExportError(err instanceof Error ? err.message : 'Report export failed');
    } finally {
      setReportBusy(null);
    }
  }, [activeWorkspace?.id, selectedScenarioIds, anchorScenarioId, reportView]);

  /** The workbook carries exactly the figures on screen, so wait for them to load. */
  const summaryReady = exportState === 'ready' && costSummary.length > 0
    && !grandfatherLoading && !forfeitureLoading;

  const handleSummaryExport = useCallback(async () => {
    if (!activeWorkspace?.id || costSummary.length === 0) return;
    setExporting('summary');
    setExportError(null);
    const view: CostSummaryView = {
      anchor_scenario_id: anchorScenarioId,
      cohort,
      first_simulation_year: anchorAnalytics?.resolved_first_simulation_year ?? null,
      cost_view: netActive ? 'net' : 'gross',
      breakdown: splitActive ? 'split' : 'total',
      vesting_schedule: netActive ? vestingSchedule : null,
      forfeiture_policy: netActive ? forfeiturePolicy : null,
      grandfather_cutoff_year: grandfatherExisting ? grandfatherCutoffYear : null,
      effective_year: appliedEffectiveYear,
    };
    const runIds = runIdsFromAnalytics(comparisonData?.analytics ?? []);
    try {
      await downloadComparisonSummary(
        activeWorkspace.id, toSummaryExportRequest(costSummary, view, runIds),
      );
    } catch (err) {
      setExportError(err instanceof Error ? err.message : 'Export failed');
    } finally {
      setExporting(null);
    }
  }, [activeWorkspace?.id, costSummary, anchorScenarioId, cohort, anchorAnalytics, netActive,
      splitActive, vestingSchedule, forfeiturePolicy, grandfatherExisting, grandfatherCutoffYear,
      comparisonData, appliedEffectiveYear]);

  const fetchComparison = useCallback(async () => {
    const isLatest = comparisonRequests.begin();
    if (!activeWorkspace?.id || selectedScenarioIds.length === 0) {
      setComparisonData(null);
      setSettledComparisonKey(comparisonKey);
      return;
    }

    setSettledComparisonKey(null);
    setError(null);
    try {
      const data = await compareDCPlanAnalytics(
        activeWorkspace.id,
        selectedScenarioIds,
        false,
        false,
        cohort,
        undefined,
        false,
        effectiveAnchorId && requestedEffectiveYear !== null
          ? { anchorId: effectiveAnchorId, year: requestedEffectiveYear }
          : undefined,
      );
      if (!isLatest()) return;
      setComparisonData(data);
    } catch (err) {
      if (!isLatest()) return;
      // #791: a saved year these runs can't use falls back to the first year (refetches).
      if (requestedEffectiveYear !== null && err instanceof ApiError && err.status === 400) {
        setEffectiveYear(null);
        return;
      }
      console.error('Failed to fetch comparison:', err);
      setError(err instanceof Error ? err.message : 'Failed to load comparison data');
      setComparisonData(null);
    }
    setSettledComparisonKey(comparisonKey);
  }, [activeWorkspace?.id, selectedScenarioIds, cohort, effectiveAnchorId, requestedEffectiveYear,
      comparisonKey, comparisonRequests]);

  /**
   * #444: the forfeiture offset comes from the endpoint the Vesting screens
   * already use, so the offsets shown here tie to those screens exactly. It is
   * fetched in parallel with the cost comparison and joined on
   * (scenario_id, simulation_year) — no second page visit, no new endpoint.
   */
  const fetchForfeitures = useCallback(async () => {
    const isLatest = forfeitureRequests.begin();
    if (!activeWorkspace?.id || selectedScenarioIds.length === 0) {
      setForfeitureData(null);
      return;
    }

    setSettledForfeitureKey(null);
    setForfeitureError(null);
    try {
      const data = await getForfeitureProjection(activeWorkspace.id, {
        scenarioIds: selectedScenarioIds,
        scheduleType: vestingSchedule,
        forfeiturePolicy,
        cohort,
      });
      if (!isLatest()) return;
      setForfeitureData(data);
    } catch (err) {
      if (!isLatest()) return;
      console.error('Failed to fetch forfeiture projection:', err);
      setForfeitureError(
        err instanceof Error ? err.message : 'Failed to load forfeiture projection'
      );
      setForfeitureData(null);
    }
    setSettledForfeitureKey(forfeitureKey);
  }, [activeWorkspace?.id, selectedScenarioIds, vestingSchedule, forfeiturePolicy, cohort,
      forfeitureKey, forfeitureRequests]);

  const fetchGrandfatheredCost = useCallback(async () => {
    if (!activeWorkspace?.id || !anchorScenarioId || grandfatherCutoffYear === null) {
      setGrandfatherData(null);
      return;
    }
    setGrandfatherLoading(true);
    setGrandfatherError(null);
    try {
      setGrandfatherData(await compareGrandfatheredCost(
        activeWorkspace.id,
        anchorScenarioId,
        selectedScenarioIds,
        grandfatherCutoffYear,
        vestingSchedule,
        forfeiturePolicy
      ));
    } catch (err) {
      console.error('Failed to fetch grandfathered cost:', err);
      setGrandfatherError(err instanceof Error ? err.message : 'Failed to load grandfathered cost');
      setGrandfatherData(null);
    } finally {
      setGrandfatherLoading(false);
    }
  }, [activeWorkspace?.id, anchorScenarioId, selectedScenarioIds,
      grandfatherCutoffYear, vestingSchedule, forfeiturePolicy]);

  // -------------------------------------------------------------------------
  // Effects
  // -------------------------------------------------------------------------
  useEffect(() => {
    if (activeWorkspace?.id) {
      fetchScenarios(activeWorkspace.id);
    } else {
      setScenarios([]);
      setSelectedScenarioIds([]);
      setAnchorScenarioId('');
    }
  }, [activeWorkspace?.id, fetchScenarios]);

  useEffect(() => {
    // Don't fetch comparison while scenarios are still loading
    if (loadingScenarios) return;

    fetchComparison();
  }, [fetchComparison, loadingScenarios]);

  // #444: only pay for the forfeiture projection when the Net view is showing.
  useEffect(() => {
    if (loadingScenarios) return;

    if (costView === 'net' && !grandfatherExisting && selectedScenarioIds.length > 0) {
      fetchForfeitures();
    } else {
      forfeitureRequests.cancel();
      setSettledForfeitureKey(null);
      setForfeitureData(null);
      setForfeitureError(null);
    }
  }, [costView, grandfatherExisting, selectedScenarioIds, fetchForfeitures, loadingScenarios,
      forfeitureRequests]);

  useEffect(() => {
    if (loadingScenarios) return;
    if (grandfatherExisting) fetchGrandfatheredCost();
    else {
      setGrandfatherData(null);
      setGrandfatherError(null);
    }
  }, [grandfatherExisting, fetchGrandfatheredCost, loadingScenarios]);

  useEffect(() => {
    if (!grandfatherExisting) return;
    if (cohort !== 'all') setCohort('all');
  }, [grandfatherExisting, costView, cohort]);

  // #444: schedule list for the selector, loaded once.
  useEffect(() => {
    if (costView !== 'net' || schedules.length > 0) return;
    listVestingSchedules()
      .then(result => setSchedules(result.schedules))
      .catch(err => console.error('Failed to load vesting schedules:', err));
  }, [costView, schedules.length]);

  // Fetch anchor scenario config for plan design display
  useEffect(() => {
    if (activeWorkspace?.id && anchorScenarioId) {
      getScenarioConfig(activeWorkspace.id, anchorScenarioId)
        .then(setAnchorConfig)
        .catch(err => {
          console.error('Failed to fetch anchor config:', err);
          setAnchorConfig(null);
        });
    } else {
      setAnchorConfig(null);
    }
  }, [activeWorkspace?.id, anchorScenarioId]);

  // Save comparison preferences when selection or anchor changes
  // Only save when selections belong to the current workspace (prevents saving stale data on switch)
  useEffect(() => {
    if (activeWorkspace?.id &&
        selectionWorkspaceId === activeWorkspace.id &&
        selectedScenarioIds.length > 0) {
      saveComparisonPrefs(activeWorkspace.id, {
        selectedIds: selectedScenarioIds,
        anchorId: anchorScenarioId,
        cohort,
        costView,
        costBreakdown,
        vestingSchedule,
        forfeiturePolicy,
        grandfatherExisting,
        grandfatherCutoffYear: grandfatherCutoffYear ?? undefined,
        effectiveYear: effectiveYear ?? undefined,
      });
    }
  }, [activeWorkspace?.id, selectionWorkspaceId, selectedScenarioIds, anchorScenarioId, cohort,
      costView, costBreakdown, vestingSchedule, forfeiturePolicy, grandfatherExisting, grandfatherCutoffYear,
      effectiveYear]);

  // -------------------------------------------------------------------------
  // Event Handlers
  // -------------------------------------------------------------------------
  const toggleSelection = useCallback((id: string) => {
    setSelectedScenarioIds(prev => {
      if (prev.includes(id)) {
        // Deselecting - ensure at least 1 remains
        if (prev.length > 1) {
          const newSelection = prev.filter(i => i !== id);
          // If anchor was deselected, reassign to first remaining
          if (id === anchorScenarioId) {
            setAnchorScenarioId(newSelection[0]);
          }
          return newSelection;
        }
        return prev; // Can't deselect the last one
      } else {
        // Selecting - max scenarios based on constant
        if (prev.length < MAX_SCENARIO_SELECTION) {
          return [...prev, id];
        }
        return prev;
      }
    });
  }, [anchorScenarioId]);

  const handleSetAnchor = useCallback((id: string) => {
    if (selectedScenarioIds.includes(id)) {
      setAnchorScenarioId(id);
    }
  }, [selectedScenarioIds]);

  const moveScenarioUp = useCallback((id: string) => {
    setSelectedScenarioIds(prev => {
      const idx = prev.indexOf(id);
      if (idx <= 0) return prev; // Already at top or not found
      const newArr = [...prev];
      [newArr[idx - 1], newArr[idx]] = [newArr[idx], newArr[idx - 1]];
      return newArr;
    });
  }, []);

  const moveScenarioDown = useCallback((id: string) => {
    setSelectedScenarioIds(prev => {
      const idx = prev.indexOf(id);
      if (idx < 0 || idx >= prev.length - 1) return prev; // At bottom or not found
      const newArr = [...prev];
      [newArr[idx], newArr[idx + 1]] = [newArr[idx + 1], newArr[idx]];
      return newArr;
    });
  }, []);

  // -------------------------------------------------------------------------
  // Table Data for Copy
  // -------------------------------------------------------------------------
  const tsvPreamble = useCallback((includeNet: boolean): string[] => {
    const lines: string[] = [];
    // 134-new-hire-cohort (FR-011, ui-contract.md): identifies the active
    // cohort out of UI context when the matrix is pasted elsewhere.
    if (cohort !== 'all') {
      lines.push(`# Cohort: ${cohortBadgeLabel(cohort, anchorAnalytics?.resolved_first_simulation_year)}`);
    }
    // #444: the vesting schedule and policy behind the net rows travel with them.
    if (includeNet && netActive) {
      lines.push(`# Net of forfeitures: ${vestingSchedule} schedule, ${POLICY_LABELS[forfeiturePolicy]}`);
    }
    if (appliedEffectiveYear !== null) {
      lines.push(`# Effective year: ${appliedEffectiveYear} (earlier years show ${anchorAnalytics?.scenario_name ?? 'the anchor'}'s figures)`);
    }
    return lines;
  }, [cohort, anchorAnalytics, netActive, vestingSchedule, forfeiturePolicy, appliedEffectiveYear]);

  const handleCopy = useCallback(() => {
    if (costSummary.length === 0 || years.length === 0) return;
    copy(costMatrixTSV(costSummary, years, scenarioNames, tsvPreamble(true), netActive));
  }, [costSummary, years, scenarioNames, tsvPreamble, netActive, copy]);

  const handleCompensationCopy = useCallback(() => {
    if (costSummary.length === 0 || years.length === 0) return;
    copyCompensation(compensationMatrixTSV(costSummary, years, scenarioNames, tsvPreamble(false)));
  }, [costSummary, years, scenarioNames, tsvPreamble, copyCompensation]);

  // -------------------------------------------------------------------------
  // Render
  // -------------------------------------------------------------------------
  return (
    <div className="flex h-full gap-6 animate-fadeIn">
      {/* ===== Sidebar Selector ===== */}
      <aside className="w-80 bg-surface-raised rounded-xl shadow-sm border border-border flex flex-col overflow-hidden flex-shrink-0">
        {/* Sidebar Header */}
        <div className="p-4 border-b border-border bg-surface-subtle">
          <div className="flex items-center justify-between">
            <h3 className="font-bold text-ink flex items-center">
              <Filter size={18} className="mr-2 text-ink-muted" />
              Scenarios
            </h3>
            <span className="text-[10px] font-bold bg-brand-green text-ink-inverse px-1.5 py-0.5 rounded">
              {selectedScenarioIds.length} SELECTED
            </span>
          </div>

          {/* Search Input */}
          <div className="mt-3 relative">
            <Search size={14} className="absolute left-2.5 top-2.5 text-ink-subtle" />
            <input
              type="text"
              placeholder="Search scenarios..."
              value={searchQuery}
              onChange={(e) => setSearchQuery(e.target.value)}
              className="w-full pl-8 pr-3 py-1.5 text-xs bg-surface-raised border border-border rounded-md focus:ring-1 focus:ring-brand-green outline-none"
            />
          </div>
        </div>

        {/* Scenario List */}
        <div className="flex-1 overflow-y-auto p-2 space-y-1">
          {loadingScenarios ? (
            <div className="flex items-center justify-center py-8 text-ink-subtle">
              <Loader2 size={20} className="animate-spin mr-2" />
              <span className="text-xs">Loading scenarios...</span>
            </div>
          ) : filteredScenarios.length === 0 ? (
            <div className="text-center py-8 text-ink-subtle text-xs">
              {completedScenarios.length === 0
                ? 'No successful results in this workspace'
                : 'No scenarios match your search'
              }
            </div>
          ) : (
            <>
              {/* Selected scenarios - anchor first, then rest in order */}
              {orderedScenarioIds.length > 0 && (
                <>
                  <div className="px-2 py-1 text-[10px] font-bold text-ink-subtle uppercase tracking-widest">
                    Selected ({orderedScenarioIds.length})
                  </div>
                  {orderedScenarioIds.map((id, index) => {
                    const scenario = filteredScenarios.find(s => s.id === id);
                    if (!scenario) return null;
                    const isAnchor = anchorScenarioId === id;
                    // For reorder: anchor is always index 0, non-anchor items can move
                    const canMoveUp = !isAnchor && index > 1; // Can't move above anchor (index 0)
                    const canMoveDown = !isAnchor && index < orderedScenarioIds.length - 1;

                    return (
                      <div
                        key={id}
                        className={`group w-full text-left px-3 py-2 rounded-lg flex items-center justify-between transition-all border ${isAnchor ? 'bg-info-surface border-info-border shadow-sm' : 'bg-brand-green/5 border-brand-green/20'}`}
                      >
                        <button
                          onClick={() => toggleSelection(id)}
                          className="flex items-start flex-1 min-w-0"
                        >
                          <div className="mt-1 mr-3 flex-shrink-0">
                            <CheckSquare size={16} className={isAnchor ? 'text-info-ink' : 'text-brand-ink'} />
                          </div>
                          <div className="flex-1 min-w-0">
                            <span className={`text-xs font-semibold block truncate ${isAnchor ? 'text-info-ink' : 'text-brand-ink'}`}>
                              {scenario.name}
                            </span>
                            <p className="text-[9px] text-ink-muted uppercase tracking-tight">
                              {isAnchor ? 'Baseline Anchor' : 'Scenario'}
                            </p>
                          </div>
                        </button>

                        <div className="flex items-center ml-2 space-x-1">
                          {/* Reorder buttons - only for non-anchor items */}
                          {!isAnchor && (
                            <div className="flex flex-col">
                              <button
                                onClick={() => moveScenarioUp(id)}
                                disabled={!canMoveUp}
                                className="p-0.5 rounded text-ink-subtle hover:text-ink-muted hover:bg-surface-subtle disabled:opacity-30 disabled:cursor-not-allowed transition-colors"
                                title="Move up"
                              >
                                <ArrowUp size={12} />
                              </button>
                              <button
                                onClick={() => moveScenarioDown(id)}
                                disabled={!canMoveDown}
                                className="p-0.5 rounded text-ink-subtle hover:text-ink-muted hover:bg-surface-subtle disabled:opacity-30 disabled:cursor-not-allowed transition-colors"
                                title="Move down"
                              >
                                <ArrowDown size={12} />
                              </button>
                            </div>
                          )}
                          {/* Anchor button */}
                          <button
                            onClick={() => handleSetAnchor(id)}
                            className={`p-1 rounded-md transition-colors ${isAnchor ? 'bg-info-solid text-ink-inverse' : 'text-ink-subtle hover:text-info-ink hover:bg-info-surface'}`}
                            title={isAnchor ? 'Current Anchor' : 'Set as Anchor'}
                          >
                            <Anchor size={14} />
                          </button>
                        </div>
                      </div>
                    );
                  })}
                </>
              )}

              {/* Unselected scenarios */}
              {filteredScenarios.filter(s => !selectedScenarioIds.includes(s.id)).length > 0 && (
                <>
                  <div className="px-2 py-1 mt-2 text-[10px] font-bold text-ink-subtle uppercase tracking-widest">
                    Available
                  </div>
                  {filteredScenarios.filter(s => !selectedScenarioIds.includes(s.id)).map((scenario) => {
                    const isAtLimit = selectedScenarioIds.length >= MAX_SCENARIO_SELECTION;

                    return (
                      <div
                        key={scenario.id}
                        className={`group w-full text-left px-3 py-2 rounded-lg flex items-center justify-between transition-all border ${isAtLimit ? 'bg-surface-subtle border-transparent' : 'hover:bg-surface-subtle border-transparent'}`}
                      >
                        <button
                          onClick={() => toggleSelection(scenario.id)}
                          disabled={isAtLimit}
                          title={isAtLimit ? `Maximum of ${MAX_SCENARIO_SELECTION} scenarios selected` : undefined}
                          className={`flex items-start flex-1 min-w-0 ${isAtLimit ? 'opacity-50 cursor-not-allowed' : ''}`}
                        >
                          <div className="mt-1 mr-3 flex-shrink-0">
                            <Square size={16} className={isAtLimit ? 'text-ink-subtle' : 'text-ink-subtle'} />
                          </div>
                          <div className="flex-1 min-w-0">
                            <span className="text-xs font-semibold block truncate text-ink-muted">
                              {scenario.name}
                            </span>
                            <p className="text-[9px] text-ink-muted uppercase tracking-tight">
                              Scenario
                            </p>
                          </div>
                        </button>
                      </div>
                    );
                  })}
                </>
              )}
            </>
          )}
        </div>

        {/* Sidebar Footer */}
        <div className="p-4 border-t border-border bg-surface-subtle space-y-2">
          <div className="bg-surface-raised p-3 rounded-lg border border-border">
            <div className="flex items-center text-[10px] font-bold text-ink-subtle uppercase mb-2">
              <Anchor size={10} className="mr-1" /> Active Anchor
            </div>
            <div className="text-xs font-bold text-ink truncate">
              {anchorAnalytics?.scenario_name || 'None selected'}
            </div>
          </div>
          <div className="grid grid-cols-2 gap-2">
            {EXPORT_OPTIONS.map(({ format, label, title, Icon }) => (
              <button
                key={format}
                onClick={() => handleExport(format)}
                disabled={exportsBlocked}
                title={title}
                className="py-2 bg-surface-raised border border-border-strong rounded-lg text-xs font-bold text-ink-muted hover:bg-surface-subtle flex items-center justify-center transition-colors disabled:opacity-50 disabled:cursor-not-allowed"
              >
                {exporting === format
                  ? <Loader2 size={14} className="mr-2 animate-spin" />
                  : <Icon size={14} className="mr-2" />}
                {label}
              </button>
            ))}
            <button
              onClick={handleSummaryExport}
              disabled={!summaryReady || exporting !== null || reportBusy !== null}
              title="Download the cost tables for the current view (.xlsx)"
              className="py-2 bg-surface-raised border border-border-strong rounded-lg text-xs font-bold text-ink-muted hover:bg-surface-subtle flex items-center justify-center transition-colors disabled:opacity-50 disabled:cursor-not-allowed"
            >
              {exporting === 'summary'
                ? <Loader2 size={14} className="mr-2 animate-spin" />
                : <FileSpreadsheet size={14} className="mr-2" />}
              Summary
            </button>
          </div>
          <ReportExportButtons
            onExport={handleReportExport}
            busy={reportBusy}
            disabled={exportsBlocked}
          />
          <div className="space-y-1.5 pt-1">
            <input
              type="text"
              value={reportSubtitle}
              onChange={(e) => setReportSubtitle(e.target.value)}
              maxLength={160}
              placeholder="Optional deck subtitle"
              aria-label="Optional deck subtitle"
              className="w-full px-2.5 py-1.5 text-[11px] bg-surface-raised border border-border rounded-md text-ink placeholder:text-ink-subtle focus:ring-1 focus:ring-brand-green outline-none"
            />
            <label className="flex items-center gap-1.5 text-[11px] text-ink-muted cursor-pointer select-none">
              <input
                type="checkbox"
                checked={reportIncludeAppendix}
                onChange={(e) => setReportIncludeAppendix(e.target.checked)}
                className="rounded border-border-strong accent-brand-green"
              />
              Include detailed appendix slides
            </label>
          </div>
          {exportState === 'failed' && (
            <p className="text-[11px] text-danger-ink">
              Exports need the comparison for effective year {requestedEffectiveYear}, which failed to load. Retry it first.
            </p>
          )}
          {exportState === 'ready' && reportNote && <p className="text-[11px] text-ink-subtle">{reportNote}</p>}
          {exporting === 'xlsx' && (
            <p className="text-[11px] text-ink-subtle">
              Large Excel exports can take several minutes. Tableau is much faster.
            </p>
          )}
          {exportError && <p className="text-[11px] text-danger-ink">{exportError}</p>}
        </div>
      </aside>

      {/* ===== Main Content Area ===== */}
      <div className="flex-1 space-y-6 overflow-y-auto pr-2 pb-8">
        <SelectedComparisonRuns scenarios={scenarios.filter(s => selectedScenarioIds.includes(s.id))} />
        {/* Error State */}
        {error && <ErrorState message={error} onRetry={fetchComparison} />}

        {/* Loading State */}
        {loading && !error && <LoadingState />}

        {/* Empty State */}
        {!loading && !error && selectedScenarioIds.length === 0 && (
          <EmptyState
            message="Select at least one scenario from the sidebar to view cost comparison."
          />
        )}

        {/* Single Scenario Warning */}
        {!loading && !error && selectedScenarioIds.length === 1 && completedScenarios.length === 1 && (
          <EmptyState
            message="Only one scenario has successful results. Run more simulations to enable comparison."
          />
        )}

        {/* Main Content */}
        {!loading && !error && comparisonData && selectedScenarioIds.length > 0 && (
          <>
            {/* Anchor Header Panel */}
            {anchorSummary && (
              <div className="bg-surface-raised rounded-xl shadow-sm border border-border p-6 flex flex-col md:flex-row gap-8 items-start md:items-center justify-between">
                <div className="flex-1">
                  <div className="flex items-center space-x-2 text-info-ink font-bold text-[10px] uppercase tracking-widest mb-1.5">
                    <Anchor size={12} />
                    <span>Anchored Baseline Context</span>
                  </div>
                  <h2 className="text-2xl font-extrabold text-ink tracking-tight">{anchorSummary.name}</h2>
                  <div className="flex items-center mt-3 space-x-3">
                    <span className="flex items-center text-xs font-medium text-ink-muted bg-surface-subtle px-2 py-1 rounded">
                      <Calendar size={12} className="mr-1.5" /> {anchorSummary.yearCount}-Year Plan
                    </span>
                    <span className="flex items-center text-xs font-medium text-ink-muted bg-surface-subtle px-2 py-1 rounded">
                      <DollarSign size={12} className="mr-1.5" /> {anchorSummary.totalCost === null ? (grandfatherLoading ? 'Loading…' : 'Unavailable') : formatCurrency(anchorSummary.totalCost)} Total
                    </span>
                    <span className="flex items-center text-xs font-medium text-ink-muted bg-surface-subtle px-2 py-1 rounded">
                      <Calculator size={12} className="mr-1.5" /> {anchorSummary.totalCostPctOfCappedCompensation === null ? (grandfatherLoading ? 'Loading…' : 'Unavailable') : formatPercent(anchorSummary.totalCostPctOfCappedCompensation, 2)} of Capped Compensation
                    </span>
                  </div>
                </div>

                <button
                  onClick={() => setShowPlanDesign(true)}
                  className="flex items-center gap-2 px-4 py-2.5 bg-info-surface border border-info-border rounded-xl text-info-ink hover:bg-info-surface hover:border-info-border transition-colors text-sm font-medium"
                >
                  <Eye size={16} />
                  View Plan Design
                </button>
              </div>
            )}

            {/* Like-for-like verdict per scenario against the anchor (#1180) */}
            <ComparisonIntegrityBanner
              workspaceId={activeWorkspace?.id}
              scenarioIds={selectedScenarioIds}
              anchorId={anchorScenarioId}
            />

            {/* Primary Chart: Employer Cost Trends */}
            <div className="bg-surface-raised p-6 rounded-xl shadow-sm border border-border">
              <div className="flex items-center justify-between mb-8">
                <div>
                  <h3 className="text-lg font-bold text-ink">Employer Cost Trends</h3>
                  <p className="text-sm text-ink-muted">Comparing total contributions for the selected horizon.</p>
                  {cohort !== 'all' && (
                    <div className="mt-2">
                      <CohortBadge cohort={cohort} resolvedFirstSimulationYear={anchorAnalytics?.resolved_first_simulation_year} />
                    </div>
                  )}
                </div>

                <div className="flex flex-wrap items-center justify-end gap-2">
                  {/* Cohort Control (134-new-hire-cohort, FR-001) */}
                  <div className="flex bg-surface-subtle p-1 rounded-lg">
                    {VALID_COHORTS.map((value) => (
                      <button
                        key={value}
                        onClick={() => setCohort(value)}
                        disabled={grandfatherExisting}
                        className={`px-3 py-1.5 text-xs font-bold rounded-md transition-all disabled:cursor-not-allowed disabled:opacity-50 ${cohort === value ? 'bg-surface-raised text-ink shadow-sm' : 'text-ink-muted hover:text-ink-muted'}`}
                      >
                        {COHORT_TOGGLE_LABELS[value]}
                      </button>
                    ))}
                  </div>

                  {/* View Mode Toggle */}
                  <div className="flex bg-surface-subtle p-1 rounded-lg">
                    <button
                      onClick={() => setViewMode('annual')}
                      className={`px-4 py-1.5 text-xs font-bold rounded-md transition-all ${viewMode === 'annual' ? 'bg-surface-raised text-ink shadow-sm' : 'text-ink-muted hover:text-ink-muted'}`}
                    >
                      Annual Spend
                    </button>
                    <button
                      onClick={() => setViewMode('cumulative')}
                      className={`px-4 py-1.5 text-xs font-bold rounded-md transition-all ${viewMode === 'cumulative' ? 'bg-surface-raised text-ink shadow-sm' : 'text-ink-muted hover:text-ink-muted'}`}
                    >
                      Cumulative Cost
                    </button>
                  </div>

                  {/* Gross / Net of forfeitures toggle (#444) */}
                  <div className="flex bg-surface-subtle p-1 rounded-lg">
                    {VALID_COST_VIEWS.map(value => (
                      <button
                        key={value}
                        onClick={() => setCostView(value)}
                        disabled={value === 'net' && effectiveYear !== null}
                        title={value === 'net' && effectiveYear !== null ? NET_BLOCKED : undefined}
                        className={`px-4 py-1.5 text-xs font-bold rounded-md transition-all disabled:cursor-not-allowed disabled:opacity-50 ${costView === value ? 'bg-surface-raised text-ink shadow-sm' : 'text-ink-muted hover:text-ink-muted'}`}
                      >
                        {COST_VIEW_LABELS[value]}
                      </button>
                    ))}
                  </div>
                  <div className="flex bg-surface-subtle p-1 rounded-lg" role="group" aria-label="Employer cost breakdown">
                    {(['total', 'split'] as const).map(value => (
                      <button
                        key={value}
                        onClick={() => setCostBreakdown(value)}
                        disabled={value === 'split' && splitDisabledReason !== null}
                        aria-pressed={value === (splitActive ? 'split' : 'total')}
                        aria-describedby={splitDisabledReason ? 'cost-split-unavailable' : undefined}
                        className={`px-4 py-1.5 text-xs font-bold rounded-md transition-all disabled:cursor-not-allowed disabled:opacity-50 ${value === (splitActive ? 'split' : 'total') ? 'bg-surface-raised text-ink shadow-sm' : 'text-ink-muted hover:text-ink-muted'}`}
                      >
                        {value === 'total' ? 'Total' : 'Split'}
                      </button>
                    ))}
                  </div>
                </div>
              </div>

              {splitDisabledReason && (
                <p id="cost-split-unavailable" className="text-xs text-ink-muted mb-6">
                  Split unavailable: {splitDisabledReason}
                </p>
              )}

              <div className="-mt-4 mb-6 flex flex-wrap items-center gap-4 rounded-lg border border-border bg-surface-subtle px-4 py-3">
                <label className="flex items-center gap-2 text-xs font-bold text-ink">
                  <input
                    type="checkbox"
                    checked={grandfatherExisting}
                    onChange={event => setGrandfatherExisting(event.target.checked)}
                    disabled={effectiveYear !== null && !grandfatherExisting}
                    aria-describedby={effectiveYear !== null ? 'grandfather-blocked' : undefined}
                    className="h-4 w-4 rounded border-border text-brand-ink disabled:cursor-not-allowed disabled:opacity-50"
                  />
                  Grandfather existing employees
                </label>
                {effectiveYear !== null && !grandfatherExisting && (
                  <span id="grandfather-blocked" className="text-xs text-ink-muted">{GRANDFATHER_BLOCKED}</span>
                )}
                {grandfatherExisting && (
                  <>
                    <label className="flex items-center gap-2 text-xs font-bold text-ink-muted uppercase tracking-wide">
                      New design hire year
                      <input
                        type="number"
                        min={1900}
                        max={2200}
                        value={grandfatherCutoffYear ?? ''}
                        onChange={event => {
                          const value = event.target.valueAsNumber;
                          setGrandfatherCutoffYear(Number.isFinite(value) ? value : null);
                        }}
                        className="w-24 rounded-md border border-border bg-surface-raised px-2 py-1 text-xs font-medium normal-case text-ink outline-none focus:ring-1 focus:ring-brand-green"
                      />
                    </label>
                    <span className="text-xs text-ink-muted">
                      Existing employees use the anchor design; hires in {grandfatherCutoffYear ?? 'the cutoff year'} or later use each scenario design.
                    </span>
                    {grandfatherLoading && <Loader2 size={14} className="animate-spin text-ink-muted" />}
                  </>
                )}
              </div>

              {grandfatherExisting && (
                <div className="-mt-2 mb-6 space-y-2">
                  {grandfatherError && (
                    <div className="rounded-lg border border-danger-border bg-danger-surface px-4 py-2 text-xs text-danger-ink">
                      {grandfatherError}
                    </div>
                  )}
                  {grandfatherData?.warnings.map(warning => (
                    <div key={warning} className="rounded-lg border border-warning-border bg-warning-surface px-4 py-2 text-xs text-warning-ink">
                      {warning} Population equivalence is still checked per year.
                    </div>
                  ))}
                </div>
              )}

              <EffectiveYearControl
                value={effectiveYear}
                firstYear={anchorAnalytics?.resolved_first_simulation_year}
                options={effectiveYearChoices}
                anchorName={anchorAnalytics?.scenario_name}
                blockedReason={effectiveYearBlocked}
                warnings={comparisonData.warnings ?? []}
                applied={appliedEffectiveYear !== null}
                onChange={setEffectiveYear}
              />

              {/* Vesting schedule + forfeiture policy selectors (#444) */}
              {costView === 'net' && (
                <div className="-mt-4 mb-6 flex flex-wrap items-center gap-4 rounded-lg border border-border bg-surface-subtle px-4 py-3">
                  <label className="flex items-center gap-2 text-xs font-bold text-ink-muted uppercase tracking-wide">
                    Vesting schedule
                    <select
                      value={vestingSchedule}
                      onChange={e => setVestingSchedule(e.target.value as VestingScheduleType)}
                      className="rounded-md border border-border bg-surface-raised px-2 py-1 text-xs font-medium normal-case text-ink outline-none focus:ring-1 focus:ring-brand-green"
                    >
                      {schedules.length === 0 ? (
                        <option value={vestingSchedule}>Loading…</option>
                      ) : (
                        schedules.map(schedule => (
                          <option key={schedule.schedule_type} value={schedule.schedule_type}>
                            {schedule.name}
                          </option>
                        ))
                      )}
                    </select>
                  </label>

                  <label className="flex items-center gap-2 text-xs font-bold text-ink-muted uppercase tracking-wide">
                    Forfeiture policy
                    <select
                      value={forfeiturePolicy}
                      onChange={e => setForfeiturePolicy(e.target.value as ForfeiturePolicy)}
                      className="rounded-md border border-border bg-surface-raised px-2 py-1 text-xs font-medium normal-case text-ink outline-none focus:ring-1 focus:ring-brand-green"
                    >
                      {VALID_POLICIES.map(value => (
                        <option key={value} value={value}>{POLICY_LABELS[value]}</option>
                      ))}
                    </select>
                  </label>

                  {forfeitureLoading && (
                    <span className="flex items-center text-xs text-ink-muted">
                      <Loader2 size={12} className="mr-1.5 animate-spin" /> Projecting forfeitures…
                    </span>
                  )}
                  {forfeitureError && (
                    <span className="flex items-center text-xs text-warning-ink">
                      <AlertCircle size={12} className="mr-1.5" /> {forfeitureError}
                    </span>
                  )}
                  {!policyReducesCost && (
                    <span className="rounded bg-warning-surface px-2 py-1 text-[10px] font-bold uppercase tracking-wide text-warning-ink">
                      No employer cost offset under this policy
                    </span>
                  )}
                </div>
              )}

              {/* Scenarios the forfeiture projection could not read (#444) */}
              {costView === 'net' && (forfeitureData?.skipped.length ?? 0) > 0 && (
                <div className="-mt-2 mb-6 rounded-lg border border-warning-border bg-warning-surface px-4 py-2 text-xs text-warning-ink">
                  No forfeiture projection for{' '}
                  {forfeitureData!.skipped.map(item => item.scenario_name).join(', ')} — those
                  scenarios show gross cost only.
                </div>
              )}

              <div className="h-96">
                <ResponsiveContainer width="100%" height="100%">
                  {viewMode === 'annual' ? (
                    <BarChart key={`${selectedScenarioIds.join(',')}|${netActive}|${splitActive}`} data={costTrendData} margin={{ top: 20, right: 30, left: 20, bottom: 40 }}>
                      <CartesianGrid strokeDasharray="3 3" vertical={false} stroke={chartTheme.grid.line} />
                      <XAxis dataKey="year" stroke={chartTheme.axis.line} fontSize={12} />
                      <YAxis stroke={chartTheme.axis.line} fontSize={12} tickFormatter={v => formatCurrency(v)} />
                      <Tooltip
                        cursor={chartTheme.tooltip.cursorStyle}
                        contentStyle={chartTheme.tooltip.contentStyle}
                        formatter={(value: number) => formatCurrency(value)}
                        content={splitActive ? props => <CostBreakdownTooltip {...props} scenarioIds={orderedScenarioIds} names={comparisonData.scenario_names} colors={Object.fromEntries(orderedScenarioIds.map(id => [id, id === anchorScenarioId ? chartTheme.semantic.anchor : scenarioColorMap[id]]))} /> : undefined}
                      />
                      <Legend
                        content={() => (
                          <CustomLegend
                            items={orderedScenarioIds.flatMap(id => {
                              const color = id === anchorScenarioId ? chartTheme.semantic.anchor : scenarioColorMap[id];
                              const name = comparisonData.scenario_names[id] || id;
                              const gross = { name: netActive ? `${name} (gross)` : name, color };
                              if (splitActive) return [
                                { name: `${name} — Employer match`, color },
                                { name: `${name} — Non-elective core`, color, opacity: 0.45 },
                              ];
                              return netActive
                                ? [gross, { name: `${name} (net)`, color, opacity: 0.45 }]
                                : [gross];
                            })}
                          />
                        )}
                      />
                      {splitActive && orderedScenarioIds.flatMap(id => (['match', 'core'] as const).map(component => (
                        <Bar
                          key={componentKey(id, component)}
                          dataKey={componentKey(id, component)}
                          stackId={id}
                          name={`${comparisonData.scenario_names[id] || id} — ${component === 'match' ? 'Employer match' : 'Non-elective core'}`}
                          fill={id === anchorScenarioId ? chartTheme.semantic.anchor : scenarioColorMap[id]}
                          fillOpacity={component === 'match' ? 1 : 0.45}
                          radius={component === 'core' ? [4, 4, 0, 0] : [0, 0, 0, 0]}
                          barSize={selectedScenarioIds.length > 4 ? 12 : 30}
                        />
                      )))}
                      {!splitActive && orderedScenarioIds.map((id) => (
                        <Bar
                          key={id}
                          dataKey={id}
                          name={netActive
                            ? `${comparisonData.scenario_names[id] || id} (gross)`
                            : (comparisonData.scenario_names[id] || id)}
                          fill={id === anchorScenarioId ? chartTheme.semantic.anchor : scenarioColorMap[id]}
                          radius={[4, 4, 0, 0]}
                          barSize={netActive || selectedScenarioIds.length > 4 ? 12 : 30}
                        />
                      ))}
                      {/* #444: net is an additional series; the gross bars above are untouched. */}
                      {netActive && orderedScenarioIds.map((id) => (
                        <Bar
                          key={`${id}_net`}
                          dataKey={`${id}_net`}
                          name={`${comparisonData.scenario_names[id] || id} (net)`}
                          fill={id === anchorScenarioId ? chartTheme.semantic.anchor : scenarioColorMap[id]}
                          fillOpacity={0.45}
                          radius={[4, 4, 0, 0]}
                          barSize={12}
                        />
                      ))}
                    </BarChart>
                  ) : (
                    <AreaChart key={`${selectedScenarioIds.join(',')}|${netActive}|${splitActive}`} data={costTrendData} margin={{ top: 20, right: 30, left: 20, bottom: 40 }}>
                      <CartesianGrid strokeDasharray="3 3" vertical={false} stroke={chartTheme.grid.line} />
                      <XAxis dataKey="year" stroke={chartTheme.axis.line} fontSize={12} />
                      <YAxis stroke={chartTheme.axis.line} fontSize={12} tickFormatter={v => formatCurrency(v)} />
                      <Tooltip
                        contentStyle={chartTheme.tooltip.contentStyle}
                        formatter={(value: number) => formatCurrency(value)}
                        content={splitActive ? props => <CostBreakdownTooltip {...props} scenarioIds={orderedScenarioIds} names={comparisonData.scenario_names} colors={Object.fromEntries(orderedScenarioIds.map(id => [id, id === anchorScenarioId ? chartTheme.semantic.anchor : scenarioColorMap[id]]))} /> : undefined}
                      />
                      <Legend
                        content={() => (
                          <CustomLegend
                            items={orderedScenarioIds.flatMap(id => {
                              const color = id === anchorScenarioId ? chartTheme.semantic.anchor : scenarioColorMap[id];
                              const name = comparisonData.scenario_names[id] || id;
                              const gross = { name: netActive ? `${name} (gross)` : name, color };
                              if (splitActive) return [
                                { name: `${name} — Employer match`, color },
                                { name: `${name} — Non-elective core`, color, opacity: 0.45 },
                              ];
                              return netActive
                                ? [gross, { name: `${name} (net)`, color, opacity: 0.45 }]
                                : [gross];
                            })}
                          />
                        )}
                      />
                      {splitActive && orderedScenarioIds.flatMap(id => (['match', 'core'] as const).map(component => (
                        <Area
                          key={componentKey(id, component)}
                          type="monotone"
                          dataKey={componentKey(id, component)}
                          stackId={id}
                          name={`${comparisonData.scenario_names[id] || id} — ${component === 'match' ? 'Employer match' : 'Non-elective core'}`}
                          stroke={id === anchorScenarioId ? chartTheme.semantic.anchor : scenarioColorMap[id]}
                          strokeDasharray={component === 'core' ? '5 4' : undefined}
                          fill={id === anchorScenarioId ? chartTheme.semantic.anchor : scenarioColorMap[id]}
                          fillOpacity={component === 'match' ? 0.3 : 0.12}
                          strokeWidth={id === anchorScenarioId ? 3 : 2}
                          connectNulls={false}
                        />
                      )))}
                      {!splitActive && orderedScenarioIds.map((id) => (
                        <Area
                          key={id}
                          type="monotone"
                          dataKey={id}
                          name={netActive
                            ? `${comparisonData.scenario_names[id] || id} (gross)`
                            : (comparisonData.scenario_names[id] || id)}
                          stroke={id === anchorScenarioId ? chartTheme.semantic.anchor : scenarioColorMap[id]}
                          fill={id === anchorScenarioId ? chartTheme.semantic.anchor : scenarioColorMap[id]}
                          fillOpacity={0.1}
                          strokeWidth={id === anchorScenarioId ? 3 : 2}
                        />
                      ))}
                      {/* #444: net trails gross by the cumulative forfeiture offset. */}
                      {netActive && orderedScenarioIds.map((id) => (
                        <Area
                          key={`${id}_net`}
                          type="monotone"
                          dataKey={`${id}_net`}
                          name={`${comparisonData.scenario_names[id] || id} (net)`}
                          stroke={id === anchorScenarioId ? chartTheme.semantic.anchor : scenarioColorMap[id]}
                          strokeDasharray="5 4"
                          fill="none"
                          fillOpacity={0}
                          strokeWidth={2}
                          connectNulls={false}
                        />
                      ))}
                    </AreaChart>
                  )}
                </ResponsiveContainer>
              </div>
            </div>

            {/* Secondary Chart: Incremental Costs */}
            {selectedScenarioIds.length > 1 && (
              <div className="bg-surface-raised p-6 rounded-xl shadow-sm border border-border">
                <div className="flex items-center justify-between mb-6">
                  <h3 className="text-lg font-bold text-ink flex items-center gap-2">
                    <Calculator size={18} className="mr-2 text-info-ink" />
                    Incremental Costs vs. {anchorAnalytics?.scenario_name}
                    <CohortBadge cohort={cohort} resolvedFirstSimulationYear={anchorAnalytics?.resolved_first_simulation_year} />
                  </h3>
                  <div className="px-3 py-1 bg-info-surface text-info-ink text-[10px] font-bold rounded-md uppercase tracking-wide">
                    Values represent cost delta
                  </div>
                </div>

                <div className="h-64">
                  <ResponsiveContainer width="100%" height="100%">
                    <ComposedChart key={selectedScenarioIds.join(',')} data={processedData} margin={{ bottom: 30 }}>
                      <CartesianGrid strokeDasharray="3 3" vertical={false} stroke={chartTheme.grid.line} />
                      <XAxis dataKey="year" stroke={chartTheme.axis.line} fontSize={12} />
                      <YAxis stroke={chartTheme.axis.line} fontSize={12} tickFormatter={v => formatCurrency(v)} />
                      <Tooltip
                        contentStyle={chartTheme.tooltip.contentStyle}
                        formatter={(value: number) => formatCurrency(value)}
                      />
                      <Legend
                        content={() => (
                          <CustomLegend
                            items={[
                              ...orderedScenarioIds
                                .filter(id => id !== anchorScenarioId)
                                .map(id => ({
                                  name: `Delta: ${comparisonData.scenario_names[id]}`,
                                  color: scenarioColorMap[id],
                                })),
                              { name: 'Baseline Zero', color: chartTheme.semantic.anchor },
                            ]}
                          />
                        )}
                      />
                      {orderedScenarioIds.filter(id => id !== anchorScenarioId).map((id) => (
                        <Line
                          key={`${id}_delta`}
                          type="monotone"
                          dataKey={`${id}_delta`}
                          name={`Delta: ${comparisonData.scenario_names[id]}`}
                          stroke={scenarioColorMap[id]}
                          strokeWidth={2}
                          dot={{ r: 4 }}
                        />
                      ))}
                      <Line
                        dataKey={() => 0}
                        name="Baseline Zero"
                        stroke={chartTheme.semantic.anchor}
                        strokeDasharray="5 5"
                        dot={false}
                        strokeWidth={2}
                      />
                    </ComposedChart>
                  </ResponsiveContainer>
                </div>
                <p className="mt-4 text-xs text-ink-muted italic text-center">
                  Highlights additional costs relative to the {viewMode} values of the anchored baseline.
                </p>
              </div>
            )}

            {/* Multi-Year Cost Matrix Table */}
            <div className="bg-surface-raised rounded-xl shadow-sm border border-border overflow-hidden">
              <div className="px-6 py-4 border-b border-border bg-surface-subtle flex items-center justify-between">
                <h3 className="text-sm font-bold text-ink uppercase tracking-wider flex items-center gap-2">
                  Multi-Year Cost Matrix
                  <CohortBadge cohort={cohort} resolvedFirstSimulationYear={anchorAnalytics?.resolved_first_simulation_year} />
                  {netActive && (
                    <span className="rounded bg-success-surface px-2 py-0.5 text-[9px] font-bold tracking-wide text-success-ink">
                      Net of forfeitures
                    </span>
                  )}
                </h3>
                <div className="flex items-center space-x-2">
                  <span className="text-[10px] bg-surface-raised border border-border text-ink-muted px-2 py-0.5 rounded font-bold flex items-center">
                    <DollarSign size={8} className="mr-0.5" /> VALUES IN $ &amp; %
                  </span>
                  <button
                    type="button"
                    onClick={handleCopy}
                    className={`p-1.5 rounded-md transition-colors ${copied ? 'text-success-ink bg-success-surface' : 'text-ink-subtle hover:text-ink-muted hover:bg-surface-subtle'}`}
                    title={costCopyError ?? (copied ? 'Copied!' : 'Copy to clipboard')}
                    aria-label={copied ? 'Cost matrix copied' : 'Copy cost matrix to clipboard'}
                  >
                    {copied ? <Check size={16} /> : <Copy size={16} />}
                  </button>
                </div>
              </div>
              {costCopyError && (
                <p className="border-b border-border bg-danger-surface px-6 py-2 text-xs text-danger-ink" role="alert">
                  Copy failed: {costCopyError}
                </p>
              )}
              <div className="overflow-x-auto">
                <CostMatrixTable
                  summary={costSummary}
                  years={years}
                  names={scenarioNames}
                  cohort={cohort}
                  netActive={netActive}
                  policyReducesCost={policyReducesCost}
                  grandfatherLoading={grandfatherLoading}
                  seedRangeFor={seedRangeFor}
                />
              </div>
              {(seedRanges.rows.size > 0 || seedRanges.notes.length > 0) && (
                <div className="border-t border-border bg-surface-subtle px-6 py-3 text-xs text-ink-muted space-y-1">
                  <p>{seedRangesHidden ?? SEED_RANGE_FOOTNOTE}</p>
                  {seedRangesHidden === null && seedRanges.notes.map(note => (
                    <p key={note.scenarioId}>
                      <strong>{comparisonData.scenario_names[note.scenarioId] ?? note.scenarioId}:</strong> {note.reason}
                    </p>
                  ))}
                </div>
              )}
              {netActive && (
                <div className="border-t border-border bg-surface-subtle px-6 py-3 text-xs text-ink-muted">
                  Offsets apply the year after the terminations that generated them, under
                  the <strong>{schedules.find(item => item.schedule_type === vestingSchedule)?.name ?? vestingSchedule}</strong>{' '}
                  schedule and the <strong>{POLICY_LABELS[forfeiturePolicy]}</strong> policy.
                  A year marked <em>gross only</em> has no measurable offset — it is not a $0
                  offset. The horizon total includes those years' gross cost unchanged.
                </div>
              )}
            </div>

            {/* Multi-Year Compensation Matrix Table */}
            <div className="bg-surface-raised rounded-xl shadow-sm border border-border overflow-hidden">
              <div className="px-6 py-4 border-b border-border bg-surface-subtle flex items-center justify-between">
                <h3 className="text-sm font-bold text-ink uppercase tracking-wider">Multi-Year Compensation Matrix</h3>
                <div className="flex items-center space-x-2">
                  <span className="text-[10px] bg-surface-raised border border-border text-ink-muted px-2 py-0.5 rounded font-bold flex items-center">
                    <DollarSign size={8} className="mr-0.5" /> VALUES IN $
                  </span>
                  <button
                    type="button"
                    onClick={handleCompensationCopy}
                    className={`p-1.5 rounded-md transition-colors ${copiedCompensation ? 'text-success-ink bg-success-surface' : 'text-ink-subtle hover:text-ink-muted hover:bg-surface-subtle'}`}
                    title={compensationCopyError ?? (copiedCompensation ? 'Copied!' : 'Copy to clipboard')}
                    aria-label={copiedCompensation ? 'Compensation matrix copied' : 'Copy compensation matrix to clipboard'}
                  >
                    {copiedCompensation ? <Check size={16} /> : <Copy size={16} />}
                  </button>
                </div>
              </div>
              {compensationCopyError && (
                <p className="border-b border-border bg-danger-surface px-6 py-2 text-xs text-danger-ink" role="alert">
                  Copy failed: {compensationCopyError}
                </p>
              )}
              <div className="overflow-x-auto">
                <CompensationMatrixTable summary={costSummary} years={years} names={scenarioNames} />
              </div>
            </div>

            {/* Methodology Footer Section */}
            <div className="grid grid-cols-1 md:grid-cols-2 gap-6">
              <div className="bg-surface-inverse text-ink-subtle p-6 rounded-xl border border-border-strong shadow-lg">
                <div className="flex items-center text-brand-light mb-4 font-bold">
                  <TrendingDown size={18} className="mr-2" />
                  How these figures are measured
                </div>
                <div className="space-y-4 text-sm leading-relaxed">
                  <p>
                    <span className="text-ink-inverse font-bold">Employer cost</span> is employer match
                    plus employer core, summed across every employee in the workforce snapshot for
                    each simulation year. Employee deferrals and salary are not included.
                  </p>
                  <p>
                    <span className="text-ink-inverse font-bold">Split view</span> separates gross employer
                    cost into match and non-elective core for the selected cohort. Cumulative view
                    sums each component through the displayed year. Split is unavailable for net
                    costs because forfeiture offsets are not allocated by component, and for
                    grandfathered costs because those results provide totals only.
                  </p>
                  <p>
                    <span className="text-ink-inverse font-bold">Cost as % of capped compensation</span>{' '}
                    divides employer match plus core (or the selected net/cohort cost) by prorated
                    compensation for all employees, including ineligible and terminated employees,
                    capped employee-by-employee at the applicable annual IRS 401(a)(17) limit.
                    The horizon percentage divides horizon cost by horizon capped compensation;
                    it is not an average of annual percentages.
                  </p>
                  <p>
                    <span className="text-ink-inverse font-bold">Incremental cost</span> is a scenario's
                    employer cost minus {anchorAnalytics?.scenario_name ?? 'the anchor'}'s. It
                    measures the plan change only when the scenario is like-for-like with the anchor;
                    the like-for-like check above the charts says which scenarios are, and names
                    what else differs for the rest.
                  </p>
                  {cohort !== 'all' && (
                    <p>
                      <span className="text-ink-inverse font-bold">Cohort:</span> figures reflect only
                      the <strong>{cohortBadgeLabel(cohort, anchorAnalytics?.resolved_first_simulation_year)}</strong> cohort
                      {cohort === 'new_hires'
                        ? ` — employees hired on or after ${anchorAnalytics?.resolved_first_simulation_year ?? 'the first simulation year'}.`
                        : ' — everyone else in the workforce snapshot.'}
                    </p>
                  )}
                  {costView === 'net' && (
                    <>
                      <p>
                        <span className="text-ink-inverse font-bold">Forfeiture basis.</span> A
                        terminating employee forfeits the unvested share of their{' '}
                        <strong>cumulative</strong> employer contributions — every simulation year
                        they accrued before the year they left, not just the prior year. Employer
                        money contributed <strong>before the first simulation year is outside the
                        run</strong> and is not in the basis, so forfeitures for employees hired
                        before the horizon are understated.
                      </p>
                      <p>
                        <span className="text-ink-inverse font-bold">Timing.</span> Forfeitures
                        from year N terminations are recognized and applied against year N+1
                        employer cost. A year with no measurable source — a scenario's first year,
                        and the year after it — is shown <em>gross only</em> and flagged, never as
                        a $0 offset.
                      </p>
                      <p>
                        <span className="text-ink-inverse font-bold">Policy.</span>{' '}
                        {POLICY_DESCRIPTIONS[forfeiturePolicy]}
                      </p>
                      <p>
                        <span className="text-ink-inverse font-bold">Vesting schedule.</span> Net
                        figures assume every selected scenario uses the{' '}
                        <strong>{schedules.find(item => item.schedule_type === vestingSchedule)?.name ?? vestingSchedule}</strong>{' '}
                        schedule, which is a what-if overlay on the runs — it is not read from each
                        scenario's own plan design.
                      </p>
                    </>
                  )}
                </div>
              </div>

              <div className="bg-info-surface p-6 rounded-xl border border-info-border">
                <div className="flex items-center text-info-ink mb-4 font-bold">
                  <Info size={18} className="mr-2" />
                  {anchorAnalytics?.scenario_name ?? 'Anchor'} employer contributions
                </div>
                {(() => {
                  const summary = derivePlanSummary(anchorConfig);
                  if (!summary) {
                    return (
                      <p className="text-sm text-info-ink">
                        Plan design unavailable for this scenario.
                      </p>
                    );
                  }
                  return (
                    <>
                      <ul className="space-y-3 text-sm text-info-ink">
                        <li className="flex items-start">
                          <div className="w-1.5 h-1.5 rounded-full bg-info-solid mt-1.5 mr-2 flex-shrink-0" />
                          <span><strong>Employer core:</strong> {summary.core}</span>
                        </li>
                        <li className="flex items-start">
                          <div className="w-1.5 h-1.5 rounded-full bg-info-solid mt-1.5 mr-2 flex-shrink-0" />
                          <span><strong>Employer match:</strong> {summary.match}</span>
                        </li>
                      </ul>
                      <p className="mt-4 text-xs text-info-ink">
                        Eligibility gates, vesting and the full tier schedule are in
                        {' '}<strong>View Plan Design</strong>. Other scenarios in this comparison
                        may use a different design.
                      </p>
                    </>
                  );
                })()}
              </div>
            </div>
          </>
        )}
      </div>

      {/* Plan Design Modal */}
      {showPlanDesign && (
        <PlanDesignModal config={anchorConfig} onClose={() => setShowPlanDesign(false)} />
      )}
    </div>
  );
}
