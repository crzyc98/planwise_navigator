import React, { useState, useEffect, useMemo, useRef } from 'react';
import { useOutletContext } from 'react-router-dom';
import {
  LineChart, Line, BarChart, Bar,
  XAxis, YAxis, CartesianGrid, Tooltip, Legend, ResponsiveContainer, ReferenceLine,
} from 'recharts';
import { SlidersHorizontal, Loader2, Database, Sparkles, Plus, X, Check } from 'lucide-react';
import {
  optimizeCalibration,
  applyCalibrationCandidate,
  AutoCalibrationOutcome,
  PerYearCompensationResult,
  getWorkspace,
  getScenario,
  getScenarioConfig,
  listScenarios,
  updateScenario,
  startSimulation,
  getSimulationStatus,
  analyzeCompensation,
  analyzeAgeDistribution,
  analyzeTurnoverRates,
  TurnoverAnalysisResult,
  type AutoCalibrationResponse,
  Workspace,
  Scenario,
} from '../services/api';
import { extractCensusPath } from './config/ConfigContext';
import { MAX_NEW_HIRE_SCALE, MIN_SEARCH_SCALE } from './config/constants';
import { RateSliderRow, typedRatesReady, type RateSlider } from './CalibrationRateSlider';
import { RecentCalibrations } from './RecentCalibrations';
import { applyBlockedReason, savedSearchLimits, SOLVE_MODE_TITLES } from './calibrationHistory';
import { useCalibrationSession } from '../hooks/useCalibrationSession';
import { useChartTheme } from '../hooks/useChartTheme';
import { useRecentCalibrations } from '../hooks/useRecentCalibrations';
import { applyNotes, baselineScenarioId, changedTerminationRates, costSummary, errorText, growthMetricSettings, horizonSummaryLines, percentRate, percentText, ratePercent, searchInputLines, searchLimitsError, searchLimitNotes, withSharedPayScale, type GrowthMetric, type SolveMode, type TerminationRates } from './calibrationScenario';

interface CalibrationOutletContext {
  activeWorkspace: Workspace | null;
}

type JobRange = {
  level: number;
  name: string;
  min_compensation: number;
  max_compensation: number;
};

/**
 * Fast Compensation Calibration panel (Feature 105, US3).
 *
 * Tunes the REAL variables a production run uses: workforce growth
 * (simulation.target_growth_rate), COLA/merit (with the same solver as the
 * Compensation page's purple Calculate Settings button), the new-hire age
 * distribution (new_hire_age_distribution dbt var), and per-level comp ranges
 * via Match Census × scale (job_level_compensation dbt var). Every lever flows
 * through the exact config key / dbt var the full simulation consumes, so a
 * calibrated value transfers verbatim.
 */

interface SliderConfig extends RateSlider {
  key: 'target_growth_pct' | 'workforce_growth_rate' | 'cola_rate' | 'merit_budget';
}

const WORKFORCE_GROWTH_SLIDER: SliderConfig = { key: 'workforce_growth_rate', label: 'Employee Growth', hint: 'headcount change each year', min: -0.05, max: 0.1, step: 0.001 };
const PAY_GROWTH_SLIDER: SliderConfig = { key: 'target_growth_pct', label: 'Average Pay Growth', hint: 'the target calibration solves for', min: 0, max: 0.1, step: 0.001 };
const POLICY_SLIDERS: SliderConfig[] = [
  { key: 'cola_rate', label: 'COLA', min: 0, max: 0.1, step: 0.001 },
  { key: 'merit_budget', label: 'Merit', min: 0, max: 0.1, step: 0.001 },
];

// A set budget travels in the merit field with COLA at zero; see CompensationSettings.
const RAISE_BUDGET_SLIDER: SliderConfig = { key: 'merit_budget', label: 'Raise Budget', min: 0, max: 0.1, step: 0.001 };


/**
 * What calibration solves for (Advanced settings): which lever we solve to hit the
 * growth target. The chosen mode is held in `searchMode`; the other lever is
 * held fixed, and controls that only apply to the other mode are hidden.
 */
const SOLVE_MODES: { key: SolveMode; title: string; description: string }[] = [
  {
    key: 'horizon',
    title: SOLVE_MODE_TITLES.horizon,
    description:
      'Solves raises, hire pay growth and hire pay against existing staff, averaged over three seeds. Needs the shared pay scale. Recommended.',
  },
  {
    key: 'new_hire_scale',
    title: SOLVE_MODE_TITLES.new_hire_scale,
    description:
      'Scale new-hire pay so hiring absorbs your compensation-growth target, holding COLA & merit fixed.',
  },
  {
    key: 'levers',
    title: SOLVE_MODE_TITLES.levers,
    description:
      'Adjust the annual COLA and merit budget to hit your target, holding new-hire salary ranges fixed.',
  },
];

interface AgeRow {
  age: number;
  weight: number;
}

// Default seed distribution (dbt/seeds/config_new_hire_age_distribution.csv).
const DEFAULT_AGE_DIST: AgeRow[] = [
  { age: 22, weight: 0.05 },
  { age: 25, weight: 0.15 },
  { age: 28, weight: 0.2 },
  { age: 32, weight: 0.25 },
  { age: 35, weight: 0.15 },
  { age: 40, weight: 0.1 },
  { age: 45, weight: 0.08 },
  { age: 50, weight: 0.02 },
];

// Config schema defaults (planalign_orchestrator/config/workforce.py).
const DEFAULT_TERMINATION: TerminationRates = { total: 0.12, newHire: 0.25 };

const pct = (v: number): string => `${(v * 100).toFixed(1)}%`;
// Rates the analyst set: an off-grid 3.25% must not read as 3.3%.
const ratePct = (v: number): string => `${percentText(v * 100)}%`;
const PAY_PER_HEAD_ASSUMPTION =
  'Assumption: average pay is total pay for the year, including people who left, divided by active headcount at year end.';

const money = (v: number | null): string =>
  v === null ? '—' : `$${Math.round(v).toLocaleString()}`;
const growthPct = (v: number | null): string =>
  v === null ? '—' : `${v.toFixed(1)}%`;
const compactMoney = (v: number | null): string => {
  if (v === null) return '—';
  if (v >= 1e9) return `$${(v / 1e9).toFixed(2)}B`;
  if (v >= 1e6) return `$${(v / 1e6).toFixed(1)}M`;
  return `$${Math.round(v).toLocaleString()}`;
};

const RUN_POLL_MS = 3000;
const NO_RESULTS: PerYearCompensationResult[] = [];

type ApplyStatus = 'idle' | 'applying' | 'applied' | 'error';

/** Feedback from Apply, tied to the run it was for so it never shows against another result. */
interface ApplyFeedback {
  runId: string;
  status: ApplyStatus;
  error?: string;
  summary?: string;
  notes?: string[];
}

const DEFAULT_START_YEAR = new Date().getFullYear();
const DEFAULT_END_YEAR = DEFAULT_START_YEAR + 1;

/** Confidence pill for census-derived rate suggestions (ported from the
 *  Workforce config Turnover section). */
function confidenceBadge(confidence: string) {
  const colors: Record<string, string> = {
    high: 'bg-success-surface text-success-ink',
    moderate: 'bg-warning-surface text-warning-ink',
    low: 'bg-danger-surface text-danger-ink',
  };
  return (
    <span className={`inline-flex items-center px-2 py-0.5 rounded text-xs font-medium ${colors[confidence] ?? colors.low}`}>
      {confidence} confidence
    </span>
  );
}

export default function CalibrationPanel() {
  const chartTheme = useChartTheme();
  const [startYear, setStartYear] = useState(DEFAULT_START_YEAR);
  const [endYear, setEndYear] = useState(DEFAULT_END_YEAR);
  const [values, setValues] = useState<Record<string, number>>({
    target_growth_pct: 0.035,
    workforce_growth_rate: 0.03,
    cola_rate: 0.02,
    merit_budget: 0.035,
    // Core termination rates (decimals) — deterministic workforce-dynamics
    // inputs; defaults match the config schema. Loaded from the workspace
    // base_config when a workspace is active.
    total_termination_rate: DEFAULT_TERMINATION.total,
    new_hire_termination_rate: DEFAULT_TERMINATION.newHire,
  });

  // New-hire age distribution (real lever: flows through the same
  // new_hire_age_distribution dbt var the full simulation consumes).
  // 'default' = scenario/seed defaults (no override sent), 'census' = derived
  // from the workspace census (same analyzer as the New Hire config page),
  // 'custom' = hand-edited weights.
  const [ageDistMode, setAgeDistMode] = useState<'default' | 'census' | 'custom'>('default');
  const [ageDist, setAgeDist] = useState<AgeRow[]>(DEFAULT_AGE_DIST);
  const [ageDistLoading, setAgeDistLoading] = useState(false);
  const [ageDistError, setAgeDistError] = useState<string | null>(null);
  const ageDistEnabled = ageDistMode !== 'default';

  const [scenarioHorizon, setScenarioHorizon] = useState<{ start: number; end: number } | null>(null);
  const [tolerancePct, setTolerancePct] = useState(0.5);
  const [maxIterations, setMaxIterations] = useState(20);
  // Every scenario opens on raises and hire pay together; other modes live
  // under Advanced, and the choice resets when another scenario is picked.
  const [searchMode, setSearchMode] = useState<SolveMode>('horizon');
  const modeChosenFor = useRef<string | null>(null);
  // The selected scenario's own termination rates and age mix (null = seed
  // default). Calibration sends neither unless Advanced changes them.
  const [scenarioTerm, setScenarioTerm] = useState<TerminationRates | null>(null);
  const [scenarioAgeDist, setScenarioAgeDist] = useState<AgeRow[] | null>(null);
  // The scenario's shared pay scale, which horizon search needs; null until loaded.
  const [payScale, setPayScale] = useState<{ shared: boolean; hasRanges: boolean } | null>(null);
  const [solveSalaryGrowth, setSolveSalaryGrowth] = useState(true);
  const [growthMetric, setGrowthMetric] = useState<GrowthMetric>('payroll_per_head');
  const [solveRaiseBudget, setSolveRaiseBudget] = useState(true);
  const [usesRaiseBudget, setUsesRaiseBudget] = useState(false);
  // Where the search starts and how far it may go. Kept apart from scaleFactor,
  // which holds the last result, so a rerun doesn't begin at a previous limit.
  const [searchStartScale, setSearchStartScale] = useState(2);
  const [configuredRaises, setConfiguredRaises] = useState<{ cola_rate: number; merit_budget: number } | null>(null);
  const [scaleMax, setScaleMax] = useState(MAX_NEW_HIRE_SCALE);
  const [salaryGrowthMaxPct, setSalaryGrowthMaxPct] = useState(8);
  const [raiseMinPct, setRaiseMinPct] = useState(1);
  const [raiseMaxPct, setRaiseMaxPct] = useState(10);
  const [ratioMinPct, setRatioMinPct] = useState(90);
  const [ratioMaxPct, setRatioMaxPct] = useState(110);
  const solvingNewHireRanges = searchMode === 'new_hire_scale';
  const horizonSearch = searchMode === 'horizon';
  const needsSharedPayScale = horizonSearch && payScale?.shared === false;
  const raiseSolved = solvingNewHireRanges && solveSalaryGrowth && solveRaiseBudget;

  // Use an actual scenario from the active workspace; prefer Baseline.
  const { activeWorkspace } = useOutletContext<CalibrationOutletContext>();
  const [censusPath, setCensusPath] = useState('');
  const [scenarioList, setScenarioList] = useState<{ workspaceId: string; items: Scenario[] } | null>(null);
  const [scenarioListError, setScenarioListError] = useState<string | null>(null);
  const [selection, setSelection] = useState<{ workspaceId: string; id: string } | null>(null);
  const [loadedTarget, setLoadedTarget] = useState<string | null>(null);
  const [targetError, setTargetError] = useState<string | null>(null);
  const scenariosLoaded = scenarioList?.workspaceId === activeWorkspace?.id && !!activeWorkspace;
  const scenarios = scenariosLoaded && scenarioList ? scenarioList.items : [];
  const selectedScenarioId = selection?.workspaceId === activeWorkspace?.id
    && scenarios.some(scenario => scenario.id === selection?.id) ? selection!.id : '';
  const targetKeyFor = (mode: SolveMode) => `${activeWorkspace?.id}/${selectedScenarioId}/${mode}`;
  const targetKey = selectedScenarioId ? targetKeyFor(searchMode) : '';
  const targetReady = !!targetKey && loadedTarget === targetKey;
  // A saved run's inputs, waiting for the settings reload its solve mode causes.
  const pendingInputs = useRef<{ targetKey: string; apply: () => void } | null>(null);

  // Auto-calibrate: iterated comp-only runs that SOLVE for COLA/merit given
  // the two targets (workforce growth is set exactly; comp growth is searched).
  const session = useCalibrationSession(`${activeWorkspace?.id}/${selectedScenarioId}`);
  const { shown, error: autoError, missingRun, recoverable, progress: runProgress, clear: clearResult } = session;
  const autoLoading = session.activity !== null;
  const calibrating = session.activity === 'calibrating';
  const autoOutcome = shown?.outcome ?? null;
  const results = autoOutcome?.results ?? NO_RESULTS;
  const history = useRecentCalibrations({
    workspaceId: activeWorkspace?.id ?? '',
    scenarioId: selectedScenarioId,
    enabled: targetReady,
    revision: session.revision,
    onLoaded: session.autoFollow,
  });
  const raisesMoved = configuredRaises != null
    && (configuredRaises.cola_rate !== values.cola_rate || configuredRaises.merit_budget !== values.merit_budget);

  // Job Level Compensation Ranges via "Match Census" x scale (Feature 105) --
  // identical to the Workforce Parameters page, so the scale transfers to the
  // real simulation.
  const [lookbackYears, setLookbackYears] = useState(4);
  const [scaleFactor, setScaleFactor] = useState(1.8);
  // Unscaled (1.0×) census-derived ranges; the displayed/sent ranges are
  // derived from these × scale, so an auto-calibrated scale applies cleanly.
  const [baseRanges, setBaseRanges] = useState<JobRange[]>([]);
  const jobRanges = useMemo<JobRange[]>(
    () =>
      baseRanges.map((r) => ({
        ...r,
        min_compensation: Math.round(r.min_compensation * scaleFactor),
        max_compensation: Math.round(r.max_compensation * scaleFactor),
      })),
    [baseRanges, scaleFactor]
  );
  const [matchLoading, setMatchLoading] = useState(false);
  const [matchError, setMatchError] = useState<string | null>(null);

  // Termination-rate "Match Census": derive experienced + new-hire termination
  // rates from the workspace census (same analyzer as the Workforce config
  // page's Turnover section). Rates are held fixed by calibration, but seeding
  // them from the census keeps the comp-growth baseline honest.
  const [termLoading, setTermLoading] = useState(false);
  const [termError, setTermError] = useState<string | null>(null);
  const [termAnalysis, setTermAnalysis] = useState<TurnoverAnalysisResult | null>(null);
  const [termAsOfYear, setTermAsOfYear] = useState('');

  const setValue = (key: string, v: number) =>
    setValues((prev) => ({ ...prev, [key]: v }));

  // Fetch only scenarios belonging to the active workspace.
  useEffect(() => {
    let cancelled = false;
    setSelection(null);
    setScenarioList(null);
    setScenarioListError(null);
    if (!activeWorkspace?.id) {
      setCensusPath('');
      return;
    }
    const workspaceId = activeWorkspace.id;
    listScenarios(workspaceId)
      .then(items => {
        if (cancelled) return;
        setScenarioList({ workspaceId, items });
        const baselineId = baselineScenarioId(items);
        setSelection(baselineId ? { workspaceId, id: baselineId } : null);
      })
      .catch(error => { if (!cancelled) setScenarioListError(errorText(error)); });
    return () => { cancelled = true; };
  }, [activeWorkspace?.id]);

  useEffect(() => {
    let cancelled = false;
    setLoadedTarget(null);
    setTargetError(null);
    setCensusPath('');
    if (pendingInputs.current?.targetKey !== targetKey) {
      pendingInputs.current = null;
      clearResult();
    }
    setScenarioHorizon(null);
    setPayScale(null);
    setScenarioTerm(null);
    setScenarioAgeDist(null);
    if (!activeWorkspace?.id || !selectedScenarioId) return;
    const seedFromConfig = (cfg: any, workspaceCfg: any) => {
      setCensusPath(extractCensusPath(workspaceCfg) ?? '');
      const simulation = (cfg?.simulation ?? {}) as Record<string, number>;
      const compensation = (cfg?.compensation ?? {}) as Record<string, number>;
      const wf = (cfg?.workforce ?? {}) as Record<string, number>;
      const newHire = cfg?.new_hire ?? {};
      setPayScale({
        shared: newHire.shared_pay_scale === true,
        hasRanges: Array.isArray(newHire.job_level_compensation) && newHire.job_level_compensation.length > 0,
      });
      const scenarioKey = `${activeWorkspace.id}/${selectedScenarioId}`;
      if (modeChosenFor.current !== scenarioKey) {
        modeChosenFor.current = scenarioKey;
        setSearchMode('horizon');
      }
      if (simulation.start_year != null) setStartYear(simulation.start_year);
      if (simulation.end_year != null) setEndYear(simulation.end_year);
      setScenarioHorizon(
        simulation.start_year != null && simulation.end_year != null
          ? { start: simulation.start_year, end: simulation.end_year }
          : null
      );
      const raiseBudget = compensation.raise_budget
        ?? (compensation.raise_budget_percent != null ? percentRate(compensation.raise_budget_percent) : null);
      setUsesRaiseBudget(raiseBudget != null);
      const configuredCola = raiseBudget != null ? 0 :
        compensation.cola_rate ??
        (compensation.cola_rate_percent != null ? percentRate(compensation.cola_rate_percent) : null);
      const configuredMerit = raiseBudget ??
        compensation.merit_budget ??
        (compensation.merit_budget_percent != null ? percentRate(compensation.merit_budget_percent) : null);
      setConfiguredRaises(configuredCola != null && configuredMerit != null
        ? { cola_rate: configuredCola, merit_budget: configuredMerit }
        : null);
      setValues((prev) => ({
        ...prev,
        target_growth_pct:
          compensation.target_compensation_growth_percent != null
            ? percentRate(compensation.target_compensation_growth_percent)
            : prev.target_growth_pct,
        workforce_growth_rate:
          simulation.target_growth_rate ?? prev.workforce_growth_rate,
        cola_rate: configuredCola ?? prev.cola_rate,
        merit_budget: configuredMerit ?? prev.merit_budget,
        total_termination_rate: wf.total_termination_rate ?? DEFAULT_TERMINATION.total,
        new_hire_termination_rate: wf.new_hire_termination_rate ?? DEFAULT_TERMINATION.newHire,
      }));
      setScenarioTerm({
        total: wf.total_termination_rate ?? DEFAULT_TERMINATION.total,
        newHire: wf.new_hire_termination_rate ?? DEFAULT_TERMINATION.newHire,
      });
      const scenarioAges: AgeRow[] | null = Array.isArray(newHire.age_distribution) ? newHire.age_distribution : null;
      setScenarioAgeDist(scenarioAges);
      setAgeDist(scenarioAges ?? DEFAULT_AGE_DIST);
      setAgeDistMode('default');
      if (!solvingNewHireRanges && Array.isArray(newHire.job_level_compensation)) {
        setBaseRanges(newHire.job_level_compensation);
        setScaleFactor(1);
      } else {
        setBaseRanges([]);
      }
    };
    Promise.all([
      getWorkspace(activeWorkspace.id),
      getScenarioConfig(activeWorkspace.id, selectedScenarioId),
    ])
      .then(([ws, targetConfig]) => {
        if (cancelled) return;
        seedFromConfig(targetConfig, ws.base_config);
        if (pendingInputs.current?.targetKey === targetKey) {
          pendingInputs.current.apply();
          pendingInputs.current = null;
        }
        setLoadedTarget(targetKey);
      })
      .catch(error => { if (!cancelled) setTargetError(errorText(error)); });
    return () => { cancelled = true; };
  }, [activeWorkspace?.id, selectedScenarioId, solvingNewHireRanges, targetKey, clearResult]);

  // Derive UNSCALED per-level ranges from the workspace census; the
  // displayed/sent ranges apply the Scale (×) input, exactly like the
  // Workforce Parameters page. Throws with a readable message on failure.
  const fetchBaseRanges = async (signal?: AbortSignal): Promise<JobRange[]> => {
    if (!activeWorkspace?.id || !censusPath) {
      throw new Error('This workspace has no census file uploaded yet.');
    }
    const result = await analyzeCompensation(activeWorkspace.id, censusPath, lookbackYears);
    signal?.throwIfAborted();
    const rows = result.has_level_data ? result.levels : result.suggested_levels;
    if (!rows || rows.length === 0) {
      throw new Error('Census analysis returned no per-level data.');
    }
    const ranges: JobRange[] = rows.map((r: any) => ({
      level: r.level,
      name: r.name,
      min_compensation: Math.round(r.min_compensation ?? r.suggested_min),
      max_compensation: Math.round(r.max_compensation ?? r.suggested_max),
    }));
    setBaseRanges(ranges);
    return ranges;
  };

  const handleMatchCensus = async () => {
    setMatchLoading(true);
    setMatchError(null);
    try {
      await fetchBaseRanges();
    } catch (e) {
      setMatchError(errorText(e));
    } finally {
      setMatchLoading(false);
    }
  };

  const handleTermMatchCensus = async () => {
    if (!activeWorkspace?.id || !censusPath) {
      setTermError('This workspace has no census file uploaded yet.');
      return;
    }
    setTermLoading(true);
    setTermError(null);
    setTermAnalysis(null);
    try {
      const result = await analyzeTurnoverRates(
        activeWorkspace.id,
        censusPath,
        termAsOfYear ? `${termAsOfYear}-12-31` : undefined,
      );
      setTermAnalysis(result);
      setTermAsOfYear(result.as_of_date.slice(0, 4));
    } catch (e) {
      setTermError(errorText(e));
    } finally {
      setTermLoading(false);
    }
  };

  // Apply census-suggested rates. Rates are already decimals (0.12), matching
  // how the panel stores them — no ×100 conversion.
  const applyTermSuggestions = () => {
    if (!termAnalysis) return;
    if (termAnalysis.experienced_rate) {
      setValue('total_termination_rate', termAnalysis.experienced_rate.rate);
    }
    if (termAnalysis.new_hire_rate) {
      setValue('new_hire_termination_rate', termAnalysis.new_hire_rate.rate);
    }
    setTermAnalysis(null);
  };

  const setAgeRow = (idx: number, patch: Partial<AgeRow>) =>
    setAgeDist((prev) => prev.map((r, i) => (i === idx ? { ...r, ...patch } : r)));

  const handleAgeDistModeChange = async (mode: 'default' | 'census' | 'custom') => {
    setAgeDistMode(mode);
    setAgeDistError(null);
    if (mode === 'default') setAgeDist(scenarioAgeDist ?? DEFAULT_AGE_DIST);
    if (mode !== 'census') return;
    if (!activeWorkspace?.id || !censusPath) {
      setAgeDistError('This workspace has no census file uploaded yet.');
      return;
    }
    setAgeDistLoading(true);
    try {
      const result = await analyzeAgeDistribution(activeWorkspace.id, censusPath);
      setAgeDist(result.distribution.map((d) => ({ age: d.age, weight: d.weight })));
    } catch (e) {
      setAgeDistError(errorText(e));
    } finally {
      setAgeDistLoading(false);
    }
  };

  const searchSettings = (scaleBases: JobRange[]) => ({
    target_workforce_growth: values.workforce_growth_rate,
    target_comp_growth: values.target_growth_pct,
    tolerance_pct: tolerancePct,
    max_iterations: maxIterations,
    search_mode: searchMode,
    ...growthMetricSettings(growthMetric, searchMode === 'new_hire_scale' && solveSalaryGrowth, solveRaiseBudget),
    ...(searchMode === 'new_hire_scale'
      ? {
          base_job_level_compensation: scaleBases,
          initial_scale: searchStartScale,
          scale_min: MIN_SEARCH_SCALE,
          scale_max: scaleMax,
          solve_salary_growth: solveSalaryGrowth,
          ...(solveSalaryGrowth ? { salary_growth_min: 0, salary_growth_max: percentRate(salaryGrowthMaxPct) } : {}),
        }
      : {}),
    ...(horizonSearch
      ? {
          raise_min: percentRate(raiseMinPct),
          raise_max: percentRate(raiseMaxPct),
          salary_growth_min: 0,
          salary_growth_max: percentRate(salaryGrowthMaxPct),
          hire_pay_ratio_min: percentRate(ratioMinPct),
          hire_pay_ratio_max: percentRate(ratioMaxPct),
        }
      : {}),
  });

  const limitsError = searchLimitsError(searchSettings(baseRanges));

  const loadSavedInputs = (outcome: AutoCalibrationOutcome) => {
    const mode = outcome.settings.search_mode ?? 'levers';
    if (mode === searchMode) {
      applySavedInputs(outcome);
      return;
    }
    // Changing the mode reloads the scenario's settings over the controls, so
    // the inputs go in once that reload is done.
    pendingInputs.current = { targetKey: targetKeyFor(mode), apply: () => applySavedInputs(outcome) };
    setSearchMode(mode);
  };

  const applySavedInputs = (outcome: AutoCalibrationOutcome) => {
    const { settings, starting_params: start } = outcome;
    setTolerancePct(settings.tolerance_pct ?? tolerancePct);
    setMaxIterations(settings.max_iterations ?? maxIterations);
    setSearchStartScale(settings.initial_scale ?? searchStartScale);
    setScaleMax(settings.scale_max ?? scaleMax);
    setSalaryGrowthMaxPct(ratePercent(settings.salary_growth_max ?? salaryGrowthMaxPct / 100));
    setRaiseMinPct(ratePercent(settings.raise_min ?? raiseMinPct / 100));
    setRaiseMaxPct(ratePercent(settings.raise_max ?? raiseMaxPct / 100));
    setRatioMinPct(ratePercent(settings.hire_pay_ratio_min ?? ratioMinPct / 100));
    setRatioMaxPct(ratePercent(settings.hire_pay_ratio_max ?? ratioMaxPct / 100));
    setSolveSalaryGrowth(settings.solve_salary_growth ?? solveSalaryGrowth);
    setSolveRaiseBudget(settings.solve_raise_budget ?? solveRaiseBudget);
    setGrowthMetric(settings.growth_metric ?? growthMetric);
    setStartYear(outcome.start_year);
    setEndYear(outcome.end_year);
    const usedRanges = settings.search_mode === 'new_hire_scale'
      ? settings.base_job_level_compensation : start.job_level_compensation;
    if (usedRanges) {
      setBaseRanges(usedRanges.map(range => ({ ...range, name: range.name ?? `Level ${range.level}` })));
      // Levers mode saves the ranges as sent, with the scale already in them.
      if (settings.search_mode !== 'new_hire_scale') setScaleFactor(1);
    }
    // Ages and termination rates are saved only when changed from the scenario's.
    setAgeDist(start.new_hire_age_distribution ?? scenarioAgeDist ?? DEFAULT_AGE_DIST);
    setAgeDistMode(start.new_hire_age_distribution ? 'custom' : 'default');
    // A raise budget travels in the merit field with COLA at zero, so a run saved
    // before the scenario had one loads as the two combined.
    const raises = usesRaiseBudget && start.merit_budget != null
      ? { cola_rate: 0, merit_budget: (start.cola_rate ?? 0) + start.merit_budget }
      : start;
    setValues((prev) => ({
      ...prev,
      target_growth_pct: settings.target_comp_growth,
      workforce_growth_rate: settings.target_workforce_growth,
      cola_rate: raises.cola_rate ?? prev.cola_rate,
      merit_budget: raises.merit_budget ?? prev.merit_budget,
      total_termination_rate: start.total_termination_rate ?? scenarioTerm?.total ?? prev.total_termination_rate,
      new_hire_termination_rate: start.new_hire_termination_rate ?? scenarioTerm?.newHire ?? prev.new_hire_termination_rate,
    }));
  };

  const useConfiguredRaises = () => {
    if (!configuredRaises) return;
    setValues((prev) => ({ ...prev, ...configuredRaises }));
  };

  const requestCalibration = async (workspaceId: string, signal: AbortSignal, onStarted: (runId: string) => void) => {
    // Scale mode NEVER silently falls back: derive the census ranges
    // automatically if Match Census hasn't been run, or fail clearly.
    const scaleBases = searchMode === 'new_hire_scale' && baseRanges.length === 0
      ? await fetchBaseRanges(signal) : baseRanges;
    return optimizeCalibration({
      start_year: startYear,
      end_year: endYear,
      workspace_id: workspaceId,
      scenario_id: selectedScenarioId,
      settings: { ...searchSettings(scaleBases) },
      params: {
        cola_rate: values.cola_rate,
        merit_budget: values.merit_budget,
        workforce_growth_rate: values.workforce_growth_rate,
        new_hire_age_distribution: ageDistEnabled ? ageDist : null,
        // In scale mode the optimizer injects the ranges itself.
        job_level_compensation:
          searchMode === 'levers' && jobRanges.length > 0 ? jobRanges : null,
        // Held fixed; sent only when changed under Advanced.
        ...changedTerminationRates(
          { total: values.total_termination_rate, newHire: values.new_hire_termination_rate },
          scenarioTerm,
        ),
      },
    }, onStarted, signal);
  };

  /** Calibrate with the current controls, after any setup the scenario needs first. */
  const runAutoCalibrate = async (prepare?: (workspaceId: string, signal: AbortSignal) => Promise<void>) => {
    if (!typedRatesReady(false)) return;
    if (!targetReady || !activeWorkspace || !selectedScenarioId) {
      session.setError('Select a scenario and wait for its settings to load before calibrating.');
      return;
    }
    const workspaceId = activeWorkspace.id;
    const response = await session.run(async (signal, onStarted) => {
      await prepare?.(workspaceId, signal);
      return requestCalibration(workspaceId, signal, onStarted);
    });
    if (response) loadSolvedLevers(response);
  };

  /** Ask again for a run whose status could not be read. */
  const retrieveResult = async ({ runId, restored }: { runId: string; restored: boolean }) => {
    const response = await session.follow(runId, { restored });
    if (response && !restored) loadSolvedLevers(response);
  };

  /** Load the solved levers into the controls, so the page matches what Apply writes. */
  const loadSolvedLevers = ({ outcome }: AutoCalibrationResponse) => {
    const { best_params: best, best_scale: bestScale } = outcome;
    setValues((prev) => ({
      ...prev,
      cola_rate: best.cola_rate ?? prev.cola_rate,
      merit_budget: best.merit_budget ?? prev.merit_budget,
    }));
    if (bestScale != null) setScaleFactor(bestScale);
  };

  // Run the selected scenario as currently configured and wait for it, so a
  // missing/stale run doesn't dead-end the user.
  const runScenario = async (signal: AbortSignal) => {
    const scenarioId = selectedScenarioId;
    session.setProgress('Starting simulation…');
    try {
      await startSimulation(scenarioId);
      for (;;) {
        await new Promise((resolve) => setTimeout(resolve, RUN_POLL_MS));
        signal.throwIfAborted();
        const run = await getSimulationStatus(scenarioId);
        signal.throwIfAborted();
        if (run.status === 'completed') break;
        if (run.status === 'failed' || run.status === 'cancelled') {
          throw new Error(run.error_message || `The scenario simulation ${run.status}.`);
        }
        session.setProgress(
          `Running scenario${run.current_year ? ` (year ${run.current_year})` : ''}… ${run.progress}%`
        );
      }
    } catch (e) {
      throw new Error(`Could not run the scenario: ${errorText(e)}`);
    }
    session.setProgress(null);
  };
  const runScenarioThenCalibrate = () => runAutoCalibrate((_, signal) => runScenario(signal));
  // Saved workspaces keep the shared pay scale off (#1075). Turn it on for this
  // scenario only, then run it: calibration needs a run under the new setting.
  const turnOnSharedPayScaleThenCalibrate = () => runAutoCalibrate(async (workspaceId, signal) => {
    try {
      const scenario = await getScenario(workspaceId, selectedScenarioId);
      signal.throwIfAborted();
      await updateScenario(workspaceId, selectedScenarioId, {
        config_overrides: withSharedPayScale(scenario.config_overrides),
      });
    } catch (e) {
      throw new Error(`Could not update the scenario: ${errorText(e)}`);
    }
    signal.throwIfAborted();
    setPayScale(previous => previous && { ...previous, shared: true });
    await runScenario(signal);
  });
  const horizonMismatch = !!scenarioHorizon
    && (scenarioHorizon.start !== startYear || scenarioHorizon.end !== endYear);

  // Apply the calibrated levers to the workspace base config AND every
  // scenario's overrides -- scenarios override these exact keys, so writing
  // base_config alone leaves runs on the old values. Merging the calibrated
  // keys into each scenario (preserving its other settings) makes "calibrate,
  // apply, run the real sim" one click.
  const [applyFeedback, setApplyFeedback] = useState<ApplyFeedback | null>(null);
  const apply = applyFeedback?.runId === shown?.run_id ? applyFeedback : null;
  const applyStatus: ApplyStatus = apply?.status ?? 'idle';
  // Any run's apply: two at once could leave the scenarios with a mix of both.
  const applyInFlight = applyFeedback?.status === 'applying';
  const applyBlocked = applyBlockedReason(history.runs.find(run => run.run_id === shown?.run_id));

  const handleApplyToWorkspace = async () => {
    if (!shown || applyInFlight) return;
    const { run_id: runId, context, outcome } = shown;
    // Another run may be applied before this one answers; its feedback stays.
    const finish = (feedback: Omit<ApplyFeedback, 'runId'>) =>
      setApplyFeedback(prev => (prev?.runId === runId ? { runId, ...feedback } : prev));
    setApplyFeedback({ runId, status: 'applying' });
    try {
      const result = await applyCalibrationCandidate(context, outcome, runId);
      const { total_applied: applied, total_failed: failed } = result;
      finish({
        status: failed > 0 ? 'error' : 'applied',
        notes: applyNotes(result, scenarios),
        summary: `Updated workspace base config and ${applied} scenario${applied === 1 ? '' : 's'}.`,
        error: failed > 0 ? `${failed} scenario${failed === 1 ? '' : 's'} could not be updated.` : undefined,
      });
    } catch (e) {
      finish({ status: 'error', error: errorText(e) });
    }
    session.historyChanged();
  };

  const selectedScenario = scenarios.find(scenario => scenario.id === selectedScenarioId);
  const termEdited = changedTerminationRates(
    { total: values.total_termination_rate, newHire: values.new_hire_termination_rate },
    scenarioTerm,
  ).total_termination_rate !== null;
  const shownAgeDist = ageDistEnabled ? ageDist : scenarioAgeDist ?? DEFAULT_AGE_DIST;

  const showsPayPerHead = results.some(row => row.active_avg_compensation !== null);
  // A saved result may predate the scenario's raise budget and carry a COLA.
  const showsRaiseBudget = usesRaiseBudget && !autoOutcome?.best_params.cola_rate;
  const cost = costSummary(autoOutcome?.cost_estimate ?? []);
  const targetLine =
    results.length > 0 && results[0].target_growth_pct !== null
      ? results[0].target_growth_pct
      : null;

  return (
    <div className="p-6 space-y-6">
      <div className="flex items-center gap-2">
        <SlidersHorizontal className="text-brand-ink" size={24} />
        <h1 className="text-2xl font-bold text-ink">Compensation Calibration</h1>
      </div>
      <p className="text-ink-muted">
        Set how fast headcount and average pay should grow. Calibration finds the raises
        and hire pay that get you there, then you apply them to the workspace.
      </p>

      <div className="bg-surface-raised rounded-lg shadow p-6 space-y-5">
        <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-sm text-ink-muted">
          <Database size={16} className="text-ink-subtle" />
          <span>Workspace: <span className="font-medium text-ink">{activeWorkspace?.name ?? '—'}</span></span>
          <span className="text-ink-subtle">|</span>
          <span>Scenario: <span className="font-medium text-ink">{selectedScenario?.name ?? '—'}</span></span>
          <span className="text-ink-subtle">|</span>
          <span>{startYear}–{endYear}</span>
          {!censusPath && targetReady && (
            <>
              <span className="text-ink-subtle">|</span>
              <span className="text-warning-ink">No census uploaded</span>
            </>
          )}
        </div>
        {scenarioListError ? (
          <p role="alert" className="text-sm text-danger-ink">Could not load scenarios: {scenarioListError}</p>
        ) : !activeWorkspace ? (
          <p className="text-sm text-ink-muted">Select a workspace to calibrate a scenario.</p>
        ) : !scenariosLoaded ? (
          <p className="text-sm text-ink-muted">Loading scenarios…</p>
        ) : scenarios.length === 0 ? (
          <p className="text-sm text-ink-muted">Create and run a scenario in this workspace before calibrating.</p>
        ) : targetError ? (
          <p role="alert" className="text-sm text-danger-ink">Could not load scenario settings: {targetError}</p>
        ) : !selectedScenarioId ? (
          <p className="text-sm text-ink-muted">No scenario is named Baseline. Pick one under Advanced settings below.</p>
        ) : !targetReady && (
          <p className="text-sm text-ink-muted">Loading scenario settings…</p>
        )}

        <div className="grid grid-cols-1 md:grid-cols-2 gap-5">
          <RateSliderRow s={WORKFORCE_GROWTH_SLIDER} value={values.workforce_growth_rate}
            onChange={(v) => setValue('workforce_growth_rate', v)} />
          <RateSliderRow s={PAY_GROWTH_SLIDER} value={values.target_growth_pct}
            onChange={(v) => setValue('target_growth_pct', v)} />
        </div>

        {targetReady && (
          <div className="rounded-md border border-border p-4 space-y-2 text-sm">
            <p className="font-medium text-ink">
              Held at {selectedScenario?.name ?? 'the scenario'}'s settings
              {(termEdited || ageDistEnabled) && <span className="ml-2 text-xs font-normal text-warning-ink">changed under Advanced settings</span>}
            </p>
            <p className="text-ink-muted">
              Termination: {pct(values.total_termination_rate)} experienced, {pct(values.new_hire_termination_rate)} new hires
              {termEdited && ' (changed)'}
            </p>
            <p className="text-ink-muted">
              New-hire ages{ageDistEnabled ? ' (changed)' : scenarioAgeDist ? '' : ' (standard mix)'}:{' '}
              {shownAgeDist.map(row => `${row.age}: ${pct(row.weight)}`).join(', ')}
            </p>
            {!horizonSearch && (
              <p className="text-warning-ink">
                Solving {solvingNewHireRanges ? 'new-hire salary ranges' : 'COLA & merit'} instead of raises and hire pay together (changed under Advanced settings).
              </p>
            )}
          </div>
        )}

        {needsSharedPayScale && payScale && (
          <div role="alert" className="rounded-md border border-warning-border bg-warning-surface p-3 text-sm text-warning-ink">
            <p className="font-semibold">This scenario doesn't use one pay scale for staff and hires</p>
            <p>
              Calibration needs it to solve raises and hire pay together. Turning it on pays
              existing staff from the same job-level ranges as hires, so this scenario's results
              will change. Other scenarios are left alone.
            </p>
            {payScale.hasRanges ? (
              <button type="button" disabled={autoLoading} onClick={() => void turnOnSharedPayScaleThenCalibrate()}
                className="mt-2 inline-flex items-center gap-2 rounded-md bg-info-solid px-3 py-1.5 text-ink-inverse font-medium hover:bg-info-solid-hover disabled:opacity-50">
                Turn it on, re-run the scenario, then calibrate
              </button>
            ) : (
              <p className="mt-1">
                Set Job Level Compensation Ranges under New Hire Strategy first, then tick
                "Use these ranges for existing staff too".
              </p>
            )}
          </div>
        )}

        {limitsError && <p role="alert" className="text-xs text-danger-ink">{limitsError} Check Advanced settings.</p>}
        <div className="flex flex-wrap items-center gap-3">
          <button
            onClick={() => void runAutoCalibrate()}
            disabled={autoLoading || !targetReady || endYear <= startYear || limitsError !== null || needsSharedPayScale}
            title={needsSharedPayScale ? 'Turn on the shared pay scale first' : limitsError ?? (!targetReady ? 'Wait for the scenario settings to load' : endYear <= startYear ? 'Needs a multi-year range to measure YoY growth' : undefined)}
            className="inline-flex items-center gap-2 rounded-md bg-info-solid px-4 py-2 text-ink-inverse text-sm font-medium hover:bg-info-solid-hover disabled:opacity-50"
          >
            {calibrating ? <Loader2 className="animate-spin" size={16} /> : <Sparkles size={16} />}
            {runProgress ? 'Running scenario…' : calibrating ? 'Calibrating…' : 'Calibrate'}
          </button>
          {calibrating && (
            <button
              type="button"
              onClick={() => void session.cancel()}
              disabled={!session.runId || session.cancelling}
              className="inline-flex items-center gap-2 rounded-md border border-border-strong bg-surface-raised px-4 py-2 text-sm font-medium text-ink-muted hover:bg-surface-subtle disabled:opacity-50"
            >
              <X size={16} />
              {session.cancelling ? 'Cancelling…' : 'Cancel'}
            </button>
          )}
          <span className="text-xs text-ink-muted">
            {horizonSearch ? 'Each setting runs three times, so expect 15 minutes or more.' : 'Typically 3–6 runs (a few minutes).'}
          </span>
        </div>
        <div>
          {session.activity === 'opening' && (
            <p role="status" className="mt-3 text-sm text-ink-muted">Opening the saved result…</p>
          )}
          {session.cancelled && (
            <p role="status" className="mt-3 text-sm text-ink-muted">Calibration cancelled.</p>
          )}
          {runProgress && (
            <p role="status" className="mt-3 text-sm text-info-ink">{runProgress}</p>
          )}
          {autoError && missingRun ? (
            <div role="alert" className="mt-3 rounded-md border border-warning-border bg-warning-surface p-3 text-sm text-warning-ink">
              <p className="font-semibold">This scenario hasn't been run with its current settings</p>
              {horizonMismatch && scenarioHorizon ? (
                <>
                  <p>
                    Calibration years ({startYear}–{endYear}) differ from the scenario's
                    ({scenarioHorizon.start}–{scenarioHorizon.end}). Match them, or change the
                    scenario's years, so a run can be calibrated against.
                  </p>
                  <button type="button" onClick={() => { setStartYear(scenarioHorizon.start); setEndYear(scenarioHorizon.end); }}
                    className="mt-1 underline font-medium">
                    Use the scenario's years
                  </button>
                </>
              ) : (
                <>
                  <p>Calibration needs a completed run of the selected scenario as it's configured now.</p>
                  <button type="button" disabled={autoLoading || needsSharedPayScale} onClick={() => void runScenarioThenCalibrate()}
                    className="mt-2 inline-flex items-center gap-2 rounded-md bg-info-solid px-3 py-1.5 text-ink-inverse font-medium hover:bg-info-solid-hover disabled:opacity-50">
                    Run scenario as-is, then calibrate
                  </button>
                </>
              )}
            </div>
          ) : autoError && (
            <div role="alert" className="mt-3 rounded-md border border-danger-border bg-danger-surface p-3 text-sm text-danger-ink">
              <p className="font-semibold">No calibration result is available to apply</p>
              <p>{autoError}</p>
              {recoverable && (
                <button type="button" disabled={autoLoading} onClick={() => void retrieveResult(recoverable)}
                  className="mt-2 underline font-medium disabled:opacity-50">
                  Retrieve result
                </button>
              )}
            </div>
          )}
          {autoOutcome && (
            <div className="mt-3">
              <p className={`text-xs font-medium ${autoOutcome.status === 'converged' ? 'text-success-ink' : autoOutcome.status === 'best_achievable' ? 'text-info-ink' : 'text-warning-ink'}`}>
                {autoOutcome.message}
              </p>
              {autoOutcome.reason && (
                <p className={`mt-1 text-xs ${autoOutcome.status === 'converged' || autoOutcome.status === 'best_achievable' ? 'text-info-ink' : 'text-warning-ink'}`}>
                  {autoOutcome.reason}
                </p>
              )}
              <p className="mt-1 text-xs text-info-ink">
                Horizon {autoOutcome.start_year}–{autoOutcome.end_year}; maximum annual error{' '}
                {autoOutcome.max_abs_error_pct.toFixed(2)}pp.
              </p>
              <p className="mt-1 text-xs text-info-ink">
                {showsRaiseBudget
                  ? <>Best config: raise budget {pct(autoOutcome.best_params.merit_budget ?? 0)}</>
                  : <>Best config: COLA {pct(autoOutcome.best_params.cola_rate ?? 0)}, merit {pct(autoOutcome.best_params.merit_budget ?? 0)}</>}
                {autoOutcome.best_salary_growth_rate != null && (
                  <>, Starting-pay growth: {(autoOutcome.best_salary_growth_rate * 100).toFixed(1)}%/yr</>
                )}
                {autoOutcome.best_scale != null && (
                  <>, new-hire range scale {autoOutcome.best_scale.toFixed(2)}×</>
                )}{' '}
                {!shown?.restored
                  ? '— controls updated; use “Apply to Workspace” to persist, then run the full simulation.'
                  : !applyBlocked && '— a saved result, so the controls were left as they are; use “Apply to Workspace” to persist it, then run the full simulation.'}
              </p>
              {autoOutcome.horizon && (
                <ul className="mt-1 list-disc pl-4 text-xs text-ink-muted">
                  {horizonSummaryLines(autoOutcome.horizon).map(line => <li key={line}>{line}</li>)}
                </ul>
              )}
              {searchLimitNotes(autoOutcome.best_scale, autoOutcome.best_salary_growth_rate, savedSearchLimits(autoOutcome.settings)).map(note => (
                <p key={note} className="mt-1 text-xs font-medium text-info-ink">
                  {note} Raise the limit and rerun to see if it was holding the result back.
                </p>
              ))}
              <details className="mt-1 text-xs text-info-ink">
                <summary className="cursor-pointer">Inputs this result used</summary>
                <ul className="mt-1 list-disc pl-4">
                  <li>
                    Raises started at COLA {ratePct(autoOutcome.starting_params.cola_rate ?? 0)}, merit{' '}
                    {ratePct(autoOutcome.starting_params.merit_budget ?? 0)}.
                  </li>
                  {searchInputLines(autoOutcome.settings).map(line => <li key={line}>{line}</li>)}
                </ul>
                <button type="button" disabled={autoLoading || !targetReady} onClick={() => loadSavedInputs(autoOutcome)}
                  className="mt-1 underline disabled:opacity-50">
                  Load these inputs to rerun
                </button>
              </details>
              <table className="mt-2 text-xs w-full max-w-lg">
                <thead className="text-info-ink">
                  <tr>
                    <th className="text-left">Run</th>
                    {!showsRaiseBudget && <th className="text-right">COLA</th>}
                    <th className="text-right">{showsRaiseBudget ? 'Raise Budget' : 'Merit'}</th>
                    <th className="text-right">Scale</th>
                    <th className="text-right">Starting-Pay Growth</th>
                    <th className="text-right">Comp Growth</th>
                    <th className="text-right">Worst annual error</th>
                  </tr>
                </thead>
                <tbody>
                  {autoOutcome.iterations.map((it) => (
                    <tr key={it.iteration} className="border-t border-info-border">
                      <td>{it.iteration}</td>
                      {!showsRaiseBudget && <td className="text-right">{pct(it.cola_rate)}</td>}
                      <td className="text-right">{pct(it.merit_budget)}</td>
                      <td className="text-right">{it.scale != null ? `${it.scale.toFixed(2)}×` : '—'}</td>
                      <td className="text-right">{it.salary_growth_rate != null ? pct(it.salary_growth_rate) : '—'}</td>
                      <td className="text-right">{it.achieved_growth_pct.toFixed(2)}%</td>
                      <td className="text-right">{it.max_abs_error_pct.toFixed(2)}pp</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>

          {cost && (
            <div className="rounded-md border border-border p-3 text-sm">
              <div className="mb-1 font-medium text-ink">Cost of these changes</div>
              <table className="w-full text-xs text-ink-muted">
                <thead>
                  <tr>
                    <th className="text-left font-medium">Measure</th>
                    <th className="text-right font-medium">Current settings</th>
                    <th className="text-right font-medium">After calibration</th>
                    <th className="text-right font-medium">Change</th>
                  </tr>
                </thead>
                <tbody>
                  {[
                    { label: `Total pay, ${cost.lastYear}`, values: cost.pay },
                    { label: `Employer contributions, ${cost.lastYear} (estimate)`, values: cost.cost },
                    { label: `Employer contributions, ${cost.firstYear}–${cost.lastYear} (estimate)`, values: cost.horizonCost },
                  ].map(({ label, values }) => (
                    <tr key={label} className="border-t border-border">
                      <td className="py-1">{label}</td>
                      <td className="text-right">{compactMoney(values[0])}</td>
                      <td className="text-right">{compactMoney(values[1])}</td>
                      <td className="text-right">{values[1] >= values[0] ? '+' : '−'}{compactMoney(Math.abs(values[1] - values[0]))}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
              <p className="mt-2 text-xs text-ink-muted">
                Estimate: employer contributions stay the same share of pay as the current run. In testing this was within 1% of a full run. Run the scenario after applying for the exact cost.
              </p>
            </div>
          )}

          {/* Apply the calibrated levers to the workspace base config AND every
              scenario's overrides (which otherwise shadow the base). */}
          <div className="space-y-2">
            <div className="flex flex-wrap items-center gap-3">
              <button
                onClick={handleApplyToWorkspace}
                disabled={autoLoading || applyInFlight || results.length === 0 || applyBlocked !== null}
                aria-describedby={applyBlocked && applyStatus !== 'applied' ? 'apply-blocked' : undefined}
                title={results.length === 0 ? 'Calibrate first' : applyBlocked ?? 'Write these levers to the workspace base config and all its scenarios'}
                className="inline-flex items-center gap-2 rounded bg-brand-green px-4 py-2 text-ink-inverse font-medium hover:bg-brand-dark disabled:opacity-50"
              >
                {applyStatus === 'applying' ? <Loader2 className="animate-spin" size={18} /> : <Database size={18} />}
                {applyStatus === 'applying'
                  ? 'Applying…'
                  : applyStatus === 'applied'
                  ? 'Applied ✓'
                  : 'Apply to Workspace + Scenarios'}
              </button>
              {applyStatus === 'applied' && (
                <span className="text-xs text-ink-muted">
                  {apply?.summary} Run the full simulation to make it official.
                </span>
              )}
              {applyStatus === 'error' && (
                <span className="text-xs text-danger-ink">{apply?.error}</span>
              )}
              {applyBlocked && applyStatus !== 'applied' && (
                <span id="apply-blocked" className="text-xs text-warning-ink">{applyBlocked}</span>
              )}
            </div>
            {!!apply?.notes?.length && (
              <ul className="list-disc pl-5 text-xs text-ink-muted">
                {apply.notes.map(line => <li key={line}>{line}</li>)}
              </ul>
            )}
            <p className="text-xs text-ink-muted">
              Writes the solved raises and both growth targets into the workspace and every
              scenario, leaving their other settings alone. Hire pay is written only where
              &ldquo;Use these ranges for existing staff too&rdquo; is on. Termination rates and
              new-hire ages are written only if you changed them under Advanced settings.
            </p>
          </div>
      </div>

      <RecentCalibrations runs={history.runs} error={history.error} onRetry={history.retry}
        shownRunId={shown?.run_id ?? null} followedRunId={session.runId} busy={autoLoading || applyInFlight || !targetReady}
        onSelect={run => void session.follow(run.run_id, { activity: run.status === 'completed' ? 'opening' : 'calibrating' })} />

      {results.length > 0 && (
        <>
          <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
            <div className="bg-surface-raised rounded-lg shadow p-4">
              <h2 className="font-semibold text-ink mb-2">{showsPayPerHead ? 'Pay per Head' : 'Average Compensation'}</h2>
              <ResponsiveContainer width="100%" height={260}>
                <LineChart data={results}>
                  <CartesianGrid strokeDasharray="3 3" stroke={chartTheme.grid.line} />
                  <XAxis dataKey="simulation_year" stroke={chartTheme.axis.line} />
                  <YAxis stroke={chartTheme.axis.line} tickFormatter={(v) => `$${(v / 1000).toFixed(0)}K`} />
                  <Tooltip contentStyle={chartTheme.tooltip.contentStyle} formatter={(v: number) => money(v)} />
                  <Legend formatter={(value) => <span style={{ color: chartTheme.legendText }}>{value}</span>} />
                  <Line
                    type="monotone"
                    dataKey="avg_compensation"
                    name={showsPayPerHead ? 'Pay per Head' : 'Avg Comp'}
                    stroke={chartTheme.semantic.primary}
                    strokeWidth={2}
                  />
                </LineChart>
              </ResponsiveContainer>
            </div>

            <div className="bg-surface-raised rounded-lg shadow p-4">
              <h2 className="font-semibold text-ink mb-2">YoY Growth vs. Target</h2>
              <ResponsiveContainer width="100%" height={260}>
                <BarChart data={results}>
                  <CartesianGrid strokeDasharray="3 3" stroke={chartTheme.grid.line} />
                  <XAxis dataKey="simulation_year" stroke={chartTheme.axis.line} />
                  <YAxis stroke={chartTheme.axis.line} tickFormatter={(v) => `${v}%`} />
                  <Tooltip contentStyle={chartTheme.tooltip.contentStyle} formatter={(v: number) => `${v?.toFixed(2)}%`} />
                  <Legend formatter={(value) => <span style={{ color: chartTheme.legendText }}>{value}</span>} />
                  {targetLine !== null && (
                    <ReferenceLine
                      y={targetLine}
                      stroke={chartTheme.semantic.warning}
                      strokeDasharray="4 4"
                      label={{ value: `Target ${percentText(targetLine)}%`, position: 'right' }}
                    />
                  )}
                  <Bar dataKey="yoy_growth_pct" name="YoY Growth" fill={chartTheme.semantic.positive} />
                </BarChart>
              </ResponsiveContainer>
            </div>
          </div>

          {showsPayPerHead && (
            <p className="text-xs text-ink-muted">{PAY_PER_HEAD_ASSUMPTION}</p>
          )}

          {/* Per-year table */}
          <div className="bg-surface-raised rounded-lg shadow overflow-x-auto">
            <table className="min-w-full text-sm">
              <thead className="bg-surface-subtle text-ink-muted">
                <tr>
                  <th className="px-4 py-2 text-left">Year</th>
                  <th className="px-4 py-2 text-right">{showsPayPerHead ? 'Pay per Head' : 'Avg Comp'}</th>
                  <th className="px-4 py-2 text-right">{showsPayPerHead ? 'Growth' : 'Avg Growth'}</th>
                  {showsPayPerHead && <th className="px-4 py-2 text-right">Active Avg</th>}
                  {showsPayPerHead && <th className="px-4 py-2 text-right">Active Growth</th>}
                  <th className="px-4 py-2 text-right">Δ vs Target</th>
                  <th className="px-4 py-2 text-right">Headcount</th>
                  <th className="px-4 py-2 text-right">HC Growth</th>
                  <th className="px-4 py-2 text-right">Total Comp</th>
                  <th className="px-4 py-2 text-right">Total Growth</th>
                  <th className="px-4 py-2 text-right" title="New-hire vs existing average pay, on full-year-equivalent rates (not prorated)">NH Rate Gap</th>
                </tr>
              </thead>
              <tbody>
                {results.map((r) => (
                  <tr key={r.simulation_year} className="border-t">
                    <td className="px-4 py-2">{r.simulation_year}</td>
                    <td className="px-4 py-2 text-right">{money(r.avg_compensation)}</td>
                    <td className="px-4 py-2 text-right">{growthPct(r.yoy_growth_pct)}</td>
                    {showsPayPerHead && <td className="px-4 py-2 text-right">{money(r.active_avg_compensation)}</td>}
                    {showsPayPerHead && <td className="px-4 py-2 text-right">{growthPct(r.active_growth_pct)}</td>}
                    <td className="px-4 py-2 text-right">
                      {r.growth_delta_pct === null
                        ? '—'
                        : `${r.growth_delta_pct >= 0 ? '+' : ''}${r.growth_delta_pct.toFixed(1)}%`}
                    </td>
                    <td className="px-4 py-2 text-right">{r.headcount.toLocaleString()}</td>
                    <td className="px-4 py-2 text-right">{growthPct(r.headcount_growth_pct)}</td>
                    <td className="px-4 py-2 text-right">{compactMoney(r.total_compensation)}</td>
                    <td className="px-4 py-2 text-right">{growthPct(r.total_comp_growth_pct)}</td>
                    <td className="px-4 py-2 text-right">{money(r.new_hire_gap)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </>
      )}

      <details className="bg-surface-raised rounded-lg shadow p-6">
        <summary className="cursor-pointer text-base font-semibold text-ink">Advanced settings</summary>
        <div className="mt-4 space-y-4">
          <p className="text-sm text-ink-muted">
            Most calibrations don't need these. Changes here apply to the next calibration.
          </p>
          <label className="block">
            <span className="text-sm font-medium text-ink-muted">Scenario to calibrate</span>
            <select
              value={selectedScenarioId}
              onChange={(event) => setSelection({ workspaceId: activeWorkspace!.id, id: event.target.value })}
              disabled={!scenariosLoaded || scenarios.length === 0 || autoLoading}
              className="mt-1 w-full rounded-md border border-border-strong bg-surface-raised p-2 text-sm shadow-sm focus:border-brand-green focus:ring-brand-green"
            >
              <option value="" disabled>Select a scenario</option>
              {scenarios.map((scenario) => (
                <option key={scenario.id} value={scenario.id}>{scenario.name}</option>
              ))}
            </select>
          </label>

          <div>
            <p className="text-sm font-medium text-ink-muted mb-2">What calibration solves for</p>
            <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
              {SOLVE_MODES.map((m) => {
                const selected = searchMode === m.key;
                return (
                  <button
                    key={m.key}
                    type="button"
                    onClick={() => setSearchMode(m.key)}
                    disabled={autoLoading}
                    className={`text-left rounded-lg border p-4 transition ${
                      selected
                        ? 'border-brand-green ring-2 ring-brand-green/30 bg-success-surface'
                        : 'border-border hover:border-border-strong'
                    }`}
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="text-sm font-semibold text-ink">{m.title}</span>
                      {selected && <Check size={16} className="text-brand-ink shrink-0" />}
                    </div>
                    <p className="mt-1 text-xs text-ink-muted">{m.description}</p>
                  </button>
                );
              })}
            </div>
          </div>

          {/* Job Level Compensation Ranges. When calibration is solving these,
              the editor is collapsed to a label — the analyst shouldn't fill in
              something the solver derives. When held fixed, the full editor shows. */}
          {horizonSearch ? null : solvingNewHireRanges ? (
            <div className="rounded-md border border-dashed border-border-strong bg-surface-subtle p-4 flex items-start gap-2">
              <Sparkles size={16} className="mt-0.5 shrink-0 text-brand-ink" />
              <div className="text-sm text-ink-muted">
                <span className="font-medium text-ink">Job Level Compensation Ranges — solved automatically.</span>{' '}
                Calibration scales census-derived new-hire ranges to hit your target,
                so there's nothing to set here. Pick “COLA &amp; merit” above if you'd
                rather set the ranges by hand.
              </div>
            </div>
          ) : (
            <div className="rounded-md border border-border p-4">
              <div className="text-sm font-medium text-ink-muted mb-2 flex flex-wrap items-center gap-2">
                Job Level Compensation Ranges
                <span className="rounded-full bg-surface-subtle px-2 py-0.5 text-xs font-medium text-ink-muted">
                  Held fixed
                </span>
                <span className="text-xs font-normal text-ink-muted">
                  used as-is; set your starting point below
                </span>
              </div>
              <div className="flex flex-wrap items-end gap-4">
                <label className="block">
                  <span className="text-xs text-ink-muted">Scale (×)</span>
                  <input
                    type="number" step="0.1" min={0.1} max={MAX_NEW_HIRE_SCALE} value={scaleFactor}
                    onChange={(e) => setScaleFactor(Number(e.target.value))}
                    className="mt-1 w-24 rounded-md border border-border-strong p-1.5 text-sm shadow-sm focus:border-brand-green focus:ring-brand-green"
                  />
                </label>
                <label className="block">
                  <span className="text-xs text-ink-muted">Lookback (years)</span>
                  <input
                    type="number" min={0} max={20} value={lookbackYears}
                    onChange={(e) => setLookbackYears(Number(e.target.value))}
                    className="mt-1 w-28 rounded-md border border-border-strong p-1.5 text-sm shadow-sm focus:border-brand-green focus:ring-brand-green"
                  />
                </label>
                <button
                  onClick={handleMatchCensus}
                  disabled={matchLoading || !censusPath}
                  className="inline-flex items-center gap-2 rounded bg-surface-disabled px-3 py-2 text-ink-inverse text-sm font-medium hover:bg-surface-inverse disabled:opacity-50"
                >
                  {matchLoading ? <Loader2 className="animate-spin" size={16} /> : <Database size={16} />}
                  Match Census
                </button>
              </div>
              {matchError && (
                <p className="mt-2 text-xs text-danger-ink">{matchError}</p>
              )}
              {jobRanges.length > 0 && (
                <table className="mt-3 text-xs w-full max-w-md">
                  <thead className="text-ink-muted">
                    <tr><th className="text-left">Level</th><th className="text-right">Min</th><th className="text-right">Max</th></tr>
                  </thead>
                  <tbody>
                    {jobRanges.map((r) => (
                      <tr key={r.level} className="border-t">
                        <td>{r.level} {r.name}</td>
                        <td className="text-right">{money(r.min_compensation)}</td>
                        <td className="text-right">{money(r.max_compensation)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
              {jobRanges.length === 0 && (
                <p className="mt-2 text-xs text-ink-muted">
                  No ranges set — calibration uses the scenario/config's existing ranges.
                </p>
              )}
            </div>
          )}

          {/* New-hire age distribution — flows through the same
              new_hire_age_distribution dbt var the full simulation uses. */}
          <div className="rounded-md border border-border p-4">
            <div className="text-sm font-medium text-ink-muted mb-2">New-Hire Age Distribution</div>
            <div className="flex flex-wrap gap-4">
              <label className="flex items-center gap-1.5 text-sm text-ink-muted">
                <input
                  type="radio"
                  name="ageDistMode"
                  checked={ageDistMode === 'default'}
                  onChange={() => handleAgeDistModeChange('default')}
                  className="accent-brand-green"
                />
                Scenario setting
              </label>
              <label className="flex items-center gap-1.5 text-sm text-ink-muted">
                <input
                  type="radio"
                  name="ageDistMode"
                  checked={ageDistMode === 'census'}
                  onChange={() => handleAgeDistModeChange('census')}
                  disabled={!censusPath}
                  className="accent-brand-green"
                />
                Match census
                {ageDistLoading && ageDistMode === 'census' && (
                  <Loader2 className="animate-spin text-ink-subtle" size={14} />
                )}
              </label>
              <label className="flex items-center gap-1.5 text-sm text-ink-muted">
                <input
                  type="radio"
                  name="ageDistMode"
                  checked={ageDistMode === 'custom'}
                  onChange={() => handleAgeDistModeChange('custom')}
                  className="accent-brand-green"
                />
                Custom
              </label>
            </div>
            {!censusPath && (
              <p className="mt-1 text-xs text-ink-muted">
                Upload a census to this workspace to enable "Match census".
              </p>
            )}
            {ageDistError && <p className="mt-2 text-xs text-danger-ink">{ageDistError}</p>}
            {ageDistEnabled && (
              <div className="mt-3 space-y-2">
                {ageDist.map((row, idx) => (
                  <div key={idx} className="flex items-center gap-3">
                    <label className="flex items-center gap-1 text-xs text-ink-muted">
                      Age
                      <input
                        type="number" min={21} max={80} value={row.age}
                        onChange={(e) => setAgeRow(idx, { age: Number(e.target.value) })}
                        className="w-16 rounded-md border border-border-strong p-1 text-xs shadow-sm focus:border-brand-green focus:ring-brand-green"
                      />
                    </label>
                    <input
                      type="range" min={0} max={0.5} step={0.01} value={row.weight}
                      onChange={(e) => setAgeRow(idx, { weight: Number(e.target.value) })}
                      className="flex-1 accent-brand-green"
                    />
                    <span className="w-12 text-right text-xs text-ink-muted">{pct(row.weight)}</span>
                    <button
                      onClick={() => setAgeDist((prev) => prev.filter((_, i) => i !== idx))}
                      disabled={ageDist.length <= 1}
                      className="text-ink-subtle hover:text-danger-ink disabled:opacity-30"
                      title="Remove age bucket"
                    >
                      <X size={14} />
                    </button>
                  </div>
                ))}
                <div className="flex items-center justify-between">
                  <button
                    onClick={() =>
                      setAgeDist((prev) => [
                        ...prev,
                        { age: (prev[prev.length - 1]?.age ?? 30) + 5, weight: 0.05 },
                      ])
                    }
                    className="inline-flex items-center gap-1 text-xs text-brand-ink hover:text-brand-ink-strong"
                  >
                    <Plus size={14} /> Add age bucket
                  </button>
                  <span className="text-xs text-ink-muted">
                    Total weight: {pct(ageDist.reduce((s, r) => s + r.weight, 0))}
                  </span>
                </div>
              </div>
            )}
          </div>

          {/* Core termination rates — deterministic workforce-dynamics inputs,
              always held fixed by calibration. Higher attrition replaces tenured
              staff with lower-paid hires, diluting avg-comp growth. */}
          <div className="rounded-md border border-border p-4">
            <div className="mb-2 flex flex-wrap items-center gap-2">
              <span className="text-sm font-medium text-ink-muted">Termination Rates</span>
              <span className="rounded-full bg-surface-subtle px-2 py-0.5 text-xs font-medium text-ink-muted">
                Held fixed
              </span>
              <span className="text-xs font-normal text-ink-muted">
                attrition dilutes avg comp, so it shapes salary growth
              </span>
              <label className="ml-auto text-xs text-ink-muted">Census year
                <input value={termAsOfYear} onChange={(event) => setTermAsOfYear(event.target.value)} placeholder="Inferred" inputMode="numeric" className="ml-1 w-20 rounded border border-border-strong px-1 py-0.5" />
              </label>
              <button
                onClick={handleTermMatchCensus}
                disabled={termLoading || !censusPath}
                title={!censusPath ? 'Upload a census to this workspace first' : 'Derive termination rates from the census'}
                className="inline-flex items-center gap-2 rounded bg-surface-disabled px-3 py-1.5 text-ink-inverse text-sm font-medium hover:bg-surface-inverse disabled:opacity-50"
              >
                {termLoading ? <Loader2 className="animate-spin" size={16} /> : <Database size={16} />}
                Match Census
              </button>
            </div>
            {termError && <p className="mb-2 text-xs text-danger-ink">{termError}</p>}

            {/* Census-derived suggestion panel (suggested vs. current + confidence). */}
            {termAnalysis && (
              <div className="mb-3 rounded-lg border border-info-border bg-info-surface p-3">
                <div className="flex items-start justify-between gap-3">
                  <div>
                    <h4 className="text-sm font-medium text-info-ink">Suggested Termination Rates</h4>
                    <p className="mt-0.5 text-xs text-info-ink">
                      Based on {termAnalysis.total_employees.toLocaleString()} employees
                      {' '}({termAnalysis.total_terminated.toLocaleString()} terminated)
                      {' '}as of {termAnalysis.as_of_date} ({termAnalysis.as_of_date_source})
                    </p>
                  </div>
                  <div className="flex shrink-0 gap-2">
                    <button
                      onClick={() => setTermAnalysis(null)}
                      className="rounded border border-border-strong bg-surface-raised px-3 py-1 text-xs text-ink-muted hover:bg-surface-subtle"
                    >
                      Cancel
                    </button>
                    {(termAnalysis.experienced_rate || termAnalysis.new_hire_rate) && (
                      <button
                        onClick={applyTermSuggestions}
                        className="rounded bg-info-solid px-3 py-1 text-xs font-medium text-ink-inverse hover:bg-info-solid-hover"
                      >
                        Apply Suggestions
                      </button>
                    )}
                  </div>
                </div>
                {(termAnalysis.experienced_rate || termAnalysis.new_hire_rate) ? (
                  <table className="mt-2 w-full text-xs">
                    <thead className="text-info-ink">
                      <tr className="border-b border-info-border">
                        <th className="py-1 text-left font-medium">Rate</th>
                        <th className="py-1 text-right font-medium">Suggested</th>
                        <th className="py-1 text-right font-medium">Current</th>
                        <th className="py-1 text-right font-medium">Sample</th>
                        <th className="py-1 pl-3 text-left font-medium">Confidence</th>
                      </tr>
                    </thead>
                    <tbody>
                      {termAnalysis.experienced_rate && (
                        <tr className="border-b border-info-border">
                          <td className="py-1 text-info-ink">Experienced</td>
                          <td className="py-1 text-right font-semibold text-info-ink">{pct(termAnalysis.experienced_rate.rate)}</td>
                          <td className="py-1 text-right text-ink-muted">{pct(values.total_termination_rate)}</td>
                          <td className="py-1 text-right text-info-ink">
                            {termAnalysis.experienced_rate.terminated_count} / {termAnalysis.experienced_rate.sample_size}
                          </td>
                          <td className="py-1 pl-3">{confidenceBadge(termAnalysis.experienced_rate.confidence)}</td>
                        </tr>
                      )}
                      {termAnalysis.new_hire_rate && (
                        <tr>
                          <td className="py-1 text-info-ink">New Hire</td>
                          <td className="py-1 text-right font-semibold text-info-ink">{pct(termAnalysis.new_hire_rate.rate)}</td>
                          <td className="py-1 text-right text-ink-muted">{pct(values.new_hire_termination_rate)}</td>
                          <td className="py-1 text-right text-info-ink">
                            {termAnalysis.new_hire_rate.terminated_count} / {termAnalysis.new_hire_rate.sample_size}
                          </td>
                          <td className="py-1 pl-3">{confidenceBadge(termAnalysis.new_hire_rate.confidence)}</td>
                        </tr>
                      )}
                    </tbody>
                  </table>
                ) : (
                  <p className="mt-2 rounded bg-warning-surface p-2 text-xs text-warning-ink">
                    {termAnalysis.message ?? 'The census had no termination data to derive rates from.'}
                  </p>
                )}
                {termAnalysis.message && (termAnalysis.experienced_rate || termAnalysis.new_hire_rate) && (
                  <p className="mt-2 text-xs italic text-info-ink">{termAnalysis.message}</p>
                )}
              </div>
            )}

            <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
              <label className="block">
                <span className="text-xs text-ink-muted">Total (experienced) termination</span>
                <div className="mt-1 flex items-center gap-1">
                  <input
                    type="number" step="0.1" min={0} max={100}
                    value={Number((values.total_termination_rate * 100).toFixed(1))}
                    onChange={(e) => setValue('total_termination_rate', percentRate(Number(e.target.value)))}
                    className="w-24 rounded-md border border-border-strong p-1.5 text-sm shadow-sm focus:border-brand-green focus:ring-brand-green"
                  />
                  <span className="text-xs text-ink-muted">%</span>
                </div>
              </label>
              <label className="block">
                <span className="text-xs text-ink-muted">New-hire termination</span>
                <div className="mt-1 flex items-center gap-1">
                  <input
                    type="number" step="0.1" min={0} max={100}
                    value={Number((values.new_hire_termination_rate * 100).toFixed(1))}
                    onChange={(e) => setValue('new_hire_termination_rate', percentRate(Number(e.target.value)))}
                    className="w-24 rounded-md border border-border-strong p-1.5 text-sm shadow-sm focus:border-brand-green focus:ring-brand-green"
                  />
                  <span className="text-xs text-ink-muted">%</span>
                </div>
              </label>
            </div>
            {values.new_hire_termination_rate < values.total_termination_rate && (
              <p className="mt-2 text-xs text-warning-ink">
                New-hire termination is normally ≥ total termination — the engine expects this.
              </p>
            )}
          </div>

          {/* COLA & merit: a fixed policy input when calibration is solving
              new-hire ranges; collapsed to a label when they're the chosen lever. */}
          {solvingNewHireRanges ? (
            <div className="rounded-md border border-border p-4">
              <div className="text-sm font-medium text-ink-muted mb-2 flex flex-wrap items-center gap-2">
                {usesRaiseBudget ? 'Raise Budget' : <>COLA &amp; Merit</>}
                <span className="rounded-full bg-surface-subtle px-2 py-0.5 text-xs font-medium text-ink-muted">
                  {raiseSolved ? 'Starting point' : 'Held fixed'}
                </span>
                <span className="text-xs font-normal text-ink-muted">
                  {raiseSolved
                    ? 'calibration sets this from the target, within 1pp, then scales new-hire ranges'
                    : 'the annual policy calibration keeps constant while it scales new-hire ranges'}
                </span>
              </div>
              <div className="grid grid-cols-1 md:grid-cols-2 gap-5">
                {(usesRaiseBudget ? [RAISE_BUDGET_SLIDER] : POLICY_SLIDERS).map((s) => (
                  <RateSliderRow
                    key={s.key}
                    s={s}
                    value={values[s.key]}
                    onChange={(v) => setValue(s.key, v)}
                  />
                ))}
              </div>
            </div>
          ) : (
            <div className="rounded-md border border-dashed border-border-strong bg-surface-subtle p-4 flex items-start gap-2">
              <Sparkles size={16} className="mt-0.5 shrink-0 text-brand-ink" />
              <div className="text-sm text-ink-muted">
                <span className="font-medium text-ink">COLA &amp; merit — solved automatically.</span>{' '}
                Calibration finds the COLA and merit budget that hit your Average Pay
                Growth, so there's nothing to set here.
              </div>
            </div>
          )}

          <div className="rounded-md border border-info-border bg-info-surface p-4 space-y-3">
            <label className="block text-sm text-info-ink">
              Average pay means
              <select
                value={growthMetric}
                disabled={autoLoading}
                onChange={event => setGrowthMetric(event.target.value as GrowthMetric)}
                className="mt-1 block w-full max-w-sm rounded-md border border-border-strong bg-surface-raised p-2 text-sm text-ink shadow-sm focus:border-brand-green focus:ring-brand-green"
              >
                <option value="payroll_per_head">Total pay ÷ year-end headcount</option>
                <option value="active_average">Average pay of active employees</option>
              </select>
            </label>
            {growthMetric === 'payroll_per_head' && (
              <p className="text-xs text-info-ink">{PAY_PER_HEAD_ASSUMPTION}</p>
            )}
            {solvingNewHireRanges && (
              <label className="flex items-center gap-2 text-sm text-info-ink">
                <input type="checkbox" checked={solveSalaryGrowth} disabled={autoLoading}
                  onChange={event => setSolveSalaryGrowth(event.target.checked)} />
                Also solve starting-pay growth
              </label>
            )}
            {solvingNewHireRanges && solveSalaryGrowth && (
              <label className="flex items-center gap-2 text-sm text-info-ink">
                <input type="checkbox" checked={solveRaiseBudget} disabled={autoLoading}
                  onChange={event => setSolveRaiseBudget(event.target.checked)} />
                Set the raise budget from the target (within 1pp of configured)
              </label>
            )}
            {horizonSearch && (
              <div className="flex flex-wrap items-end gap-4">
                {([
                  ['Lowest raises (%)', raiseMinPct, setRaiseMinPct, 0, 25, 0.1],
                  ['Highest raises (%)', raiseMaxPct, setRaiseMaxPct, 0, 25, 0.1],
                  ['Highest hire pay growth (%/yr)', salaryGrowthMaxPct, setSalaryGrowthMaxPct, 0.5, 25, 0.1],
                  ['Lowest hire pay vs. staff (%)', ratioMinPct, setRatioMinPct, 50, 150, 0.5],
                  ['Highest hire pay vs. staff (%)', ratioMaxPct, setRatioMaxPct, 50, 150, 0.5],
                ] as const).map(([label, value, setValue, min, max, step]) => (
                  <label key={label} className="block text-xs text-info-ink">
                    {label}
                    <input type="number" step={step} min={min} max={max} value={value} disabled={autoLoading}
                      onChange={event => setValue(Number(event.target.value))}
                      className="mt-1 w-24 rounded-md border border-border-strong bg-surface-raised p-1.5 text-sm shadow-sm" />
                  </label>
                ))}
              </div>
            )}
            {solvingNewHireRanges && (
              <div className="flex flex-wrap items-end gap-4">
                <label className="block text-xs text-info-ink">
                  Start new-hire scale at (×)
                  <input type="number" step="0.1" min={MIN_SEARCH_SCALE} max={scaleMax} value={searchStartScale} disabled={autoLoading}
                    onChange={event => setSearchStartScale(Number(event.target.value))}
                    className="mt-1 w-24 rounded-md border border-border-strong bg-surface-raised p-1.5 text-sm shadow-sm" />
                </label>
                <label className="block text-xs text-info-ink">
                  New-hire scale limit (×)
                  <input type="number" step="0.1" min={1} max={MAX_NEW_HIRE_SCALE} value={scaleMax} disabled={autoLoading}
                    onChange={event => setScaleMax(Number(event.target.value))}
                    className="mt-1 w-24 rounded-md border border-border-strong bg-surface-raised p-1.5 text-sm shadow-sm" />
                </label>
                {solveSalaryGrowth && (
                  <label className="block text-xs text-info-ink">
                    Starting-pay growth limit (%/yr)
                    <input type="number" step="0.1" min={0.5} max={25} value={salaryGrowthMaxPct} disabled={autoLoading}
                      onChange={event => setSalaryGrowthMaxPct(Number(event.target.value))}
                      className="mt-1 w-24 rounded-md border border-border-strong bg-surface-raised p-1.5 text-sm shadow-sm" />
                  </label>
                )}
              </div>
            )}
            {solvingNewHireRanges && baseRanges.length === 0 && (
              <p className="text-xs text-ink-muted">
                {censusPath
                  ? 'Census ranges will be derived automatically (Match Census).'
                  : 'Needs a census — upload one to this workspace first.'}
              </p>
            )}
            <div className="text-xs text-info-ink">
              <p className="font-medium">This search will use:</p>
              <ul className="mt-1 list-disc pl-4">
                <li>
                  Raises start at {usesRaiseBudget
                    ? `a ${ratePct(values.merit_budget)} raise budget`
                    : `COLA ${ratePct(values.cola_rate)}, merit ${ratePct(values.merit_budget)}`}
                  {raisesMoved && ' — carried over from the last result, not the configured raises'}.
                  {raisesMoved && (
                    <button type="button" disabled={autoLoading} onClick={useConfiguredRaises}
                      className="ml-2 underline disabled:opacity-50">
                      Use configured raises
                    </button>
                  )}
                </li>
                {searchInputLines(searchSettings(baseRanges)).map(line => <li key={line}>{line}</li>)}
              </ul>
            </div>
            <div className="flex flex-wrap items-end gap-4">
              <label className="block">
                <span className="text-xs font-medium text-info-ink">Tolerance (± pp)</span>
                <input
                  type="number" step="0.01" min={0.01} max={1} value={tolerancePct}
                  onChange={(e) => setTolerancePct(Number(e.target.value))}
                  className="mt-1 w-28 rounded-md border border-info-border p-1.5 text-sm shadow-sm focus:border-info-border focus:ring-focus"
                />
              </label>
              <label className="block">
                <span className="text-xs font-medium text-info-ink">Max runs</span>
                <input
                  type="number" min={1} max={25} value={maxIterations}
                  onChange={(e) => setMaxIterations(Number(e.target.value))}
                  className="mt-1 w-24 rounded-md border border-info-border p-1.5 text-sm shadow-sm focus:border-info-border focus:ring-focus"
                />
              </label>
            </div>
          </div>
        </div>
      </details>
    </div>
  );
}
