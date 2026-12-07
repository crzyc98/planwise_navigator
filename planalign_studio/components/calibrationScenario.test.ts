import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';
import { applyNotes, baselineScenarioId, changedTerminationRates, costSummary, withSharedPayScale, growthMetricSettings, horizonSummaryLines, isMissingRunError, percentRate, percentText, ratePercent, snapRate, stepRate, typedPercentToRate, searchLimitsError, searchInputLines, searchLimitNotes } from './calibrationScenario';
import { ApiError } from '../services/api';
import CalibrationPanel from './CalibrationPanel';

vi.mock('react-router-dom', () => ({ useOutletContext: () => ({
  activeWorkspace: { id: 'workspace', name: 'Synthetic workspace', base_config: {} },
}) }));
vi.mock('../hooks/useChartTheme', () => ({ useChartTheme: () => ({}) }));
vi.mock('./config/ConfigContext', () => ({ extractCensusPath: () => null }));

describe('growth metric settings', () => {
  it('leaves the active metric request unchanged without a budget', () => {
    expect(growthMetricSettings('active_average', true)).toEqual({});
  });

  it('sets the raise budget from the target under the active metric too', () => {
    expect(growthMetricSettings('active_average', true, true)).toEqual({ solve_raise_budget: true });
    expect(growthMetricSettings('active_average', false, true)).toEqual({});
  });

  it('sends the validated band with two-dial total pay per head and leaves limits to the analyst', () => {
    expect(growthMetricSettings('payroll_per_head', true)).toEqual({
      growth_metric: 'payroll_per_head',
      compound_band_pct: 0.04,
      stop_on_plateau: true,
      solve_raise_budget: false,
    });
  });

  it('sets the raise budget from the target only when asked', () => {
    expect(growthMetricSettings('payroll_per_head', true, true)).toMatchObject({
      solve_raise_budget: true,
    });
    expect(growthMetricSettings('payroll_per_head', false, true)).toEqual({
      growth_metric: 'payroll_per_head',
    });
  });

  it('sends only the metric when starting-pay growth is not solved', () => {
    expect(growthMetricSettings('payroll_per_head', false)).toEqual({
      growth_metric: 'payroll_per_head',
    });
  });
});

describe('search limit notes', () => {
  const limits = { scaleMax: 3, salaryGrowthMaxPct: 8 };

  it('stays quiet when no dial reached a limit', () => {
    expect(searchLimitNotes(1.4, 0.05, limits)).toEqual([]);
    expect(searchLimitNotes(null, undefined, limits)).toEqual([]);
  });

  it('names each dial that finished at its limit', () => {
    expect(searchLimitNotes(3, 0.08, limits)).toEqual([
      'New-hire scale ended at its 3.00× limit.',
      'Starting-pay growth ended at its 8.0%/yr limit.',
    ]);
  });
});

describe('cost summary', () => {
  const row = (year: number, pay: number, cost: number) => ({
    simulation_year: year,
    current_total_pay: pay,
    solved_total_pay: pay * 0.9,
    current_employer_cost: cost,
    estimated_employer_cost: cost * 0.9,
  });

  it('shows nothing when no estimate is available', () => {
    expect(costSummary([])).toBeNull();
  });

  it('reports the final year and the whole horizon', () => {
    const summary = costSummary([row(2027, 200, 20), row(2026, 100, 10)]);
    expect(summary).toMatchObject({ firstYear: 2026, lastYear: 2027, pay: [200, 180], cost: [20, 18] });
    expect(summary?.horizonCost[0]).toBeCloseTo(30);
    expect(summary?.horizonCost[1]).toBeCloseTo(27);
  });
});

describe('calibration scenario defaults', () => {
  it('selects the real Baseline ID even when another scenario is first', () => {
    expect(baselineScenarioId([
      { id: 'other', name: 'Core_3pc' }, { id: 'baseline-id', name: 'Baseline' },
    ])).toBe('baseline-id');
  });

  it('accepts case and surrounding whitespace but prefers the exact name', () => {
    const alternate = { id: 'alternate', name: ' baseline ' };
    expect(baselineScenarioId([alternate])).toBe('alternate');
    expect(baselineScenarioId([alternate, { id: 'exact', name: 'Baseline' }])).toBe('exact');
  });

  it('requires a selection when no Baseline exists rather than guessing', () => {
    expect(baselineScenarioId([])).toBeNull();
    expect(baselineScenarioId([{ id: 'other', name: 'Baseline 2027' }])).toBeNull();
  });

  it('renders a non-runnable placeholder while scenarios and settings load', () => {
    const html = renderToStaticMarkup(createElement(CalibrationPanel));
    expect(html).toContain('Select a scenario');
    expect(html).not.toContain('Workspace baseline');
    expect(html).toMatch(/<option[^>]*disabled=""[^>]*>Select a scenario<\/option>/);
    expect(html).toContain('Employee Growth');
    expect(html).toContain('Average Pay Growth');
    // Everything else sits in a collapsed Advanced section, on horizon search.
    expect(html).toMatch(/<details[^>]*>\s*<summary[^>]*>Advanced settings<\/summary>/);
    expect(html).not.toMatch(/<details[^>]*open/);
    expect(html).toContain('Lowest raises (%)');
    expect(html).not.toContain('Start new-hire scale at');
    const runButton = html.match(/<button\b[^>]*>.*?<\/button>/g)
      ?.find(button => button.includes('Calibrate'));
    expect(runButton).toContain('disabled=""');
  });

  it("sends termination rates only when they differ from the scenario's", () => {
    const scenario = { total: 0.12, newHire: 0.25 };
    expect(changedTerminationRates({ total: 0.12, newHire: 0.25 }, scenario))
      .toEqual({ total_termination_rate: null, new_hire_termination_rate: null });
    expect(changedTerminationRates({ total: 0.15, newHire: 0.25 }, scenario))
      .toEqual({ total_termination_rate: 0.15, new_hire_termination_rate: 0.25 });
    expect(changedTerminationRates({ total: 0.15, newHire: 0.3 }, null))
      .toEqual({ total_termination_rate: null, new_hire_termination_rate: null });
  });

  it("turns the shared pay scale on and keeps the scenario's other settings", () => {
    const overrides = {
      simulation: { start_year: 2026 },
      new_hire: { job_level_compensation: [{ level: 1 }], hire_pay_ratio: null },
    };
    expect(withSharedPayScale(overrides)).toEqual({
      simulation: { start_year: 2026 },
      new_hire: { job_level_compensation: [{ level: 1 }], hire_pay_ratio: null, shared_pay_scale: true },
    });
    expect(withSharedPayScale(undefined)).toEqual({ new_hire: { shared_pay_scale: true } });
  });

  it('recognizes only the no-matching-run 409 as offering a scenario run', () => {
    const detail = 'No completed simulation matches this workspace census, target config, seed, and horizon.';
    expect(isMissingRunError(new ApiError(409, 'Conflict', detail))).toBe(true);
    expect(isMissingRunError(new ApiError(409, 'Conflict', 'The target workspace census is missing.'))).toBe(false);
    expect(isMissingRunError(new ApiError(422, 'Unprocessable', detail))).toBe(false);
    expect(isMissingRunError(new Error(detail))).toBe(false);
  });
});

describe('rate fields', () => {
  const payGrowth = { min: 0, max: 0.1, step: 0.001 };
  const headcount = { min: -0.05, max: 0.1, step: 0.001 };

  it('keeps a typed rate as typed, without snapping or binary noise', () => {
    expect(typedPercentToRate(3.4, payGrowth)).toBe(0.034);
    expect(typedPercentToRate(3.42, payGrowth)).toBe(0.0342);
    expect(typedPercentToRate(3.45, payGrowth)).toBe(0.0345);
    expect(percentRate(3.6)).toBe(0.036);
    expect(3.6 / 100).not.toBe(0.036);
  });

  it("clamps to the slider's range and never returns -0", () => {
    expect(typedPercentToRate(12, payGrowth)).toBe(0.1);
    expect(typedPercentToRate(-7, headcount)).toBe(-0.05);
    expect(Object.is(typedPercentToRate(-0, headcount), 0)).toBe(true);
    expect(Object.is(snapRate(-0.0004, headcount), 0)).toBe(true);
  });

  it('snaps slider moves to the 0.1-point grid', () => {
    expect(snapRate(0.034000000000000002, payGrowth)).toBe(0.034);
    expect(snapRate(0.0346, payGrowth)).toBe(0.035);
    expect(snapRate(0.2, payGrowth)).toBe(0.1);
  });

  it('steps a typed rate by 0.1 point with the arrow keys, clamped', () => {
    expect(stepRate(0.034, 1, payGrowth)).toBe(0.035);
    expect(stepRate(0.0342, 1, payGrowth)).toBe(0.0352);
    expect(stepRate(0.034, -1, payGrowth)).toBe(0.033);
    expect(stepRate(0.1, 1, payGrowth)).toBe(0.1);
    expect(Object.is(stepRate(0.0005, -1, payGrowth), 0)).toBe(true);
  });

  it('shows on-grid rates with one decimal and off-grid rates in full', () => {
    expect(percentText(0.034 * 100)).toBe('3.4');
    expect(percentText(3)).toBe('3.0');
    expect(percentText(-5)).toBe('-5.0');
    expect(percentText(0.0325 * 100)).toBe('3.25');
    expect(percentText(3.4000000000000004)).toBe('3.4');
    expect(ratePercent(0.034)).toBe(3.4);
  });

  it('renders labeled rate fields beside sliders that move in 0.1-point steps', () => {
    const html = renderToStaticMarkup(createElement(CalibrationPanel));
    const field = html.match(/<label id="([^"]+)-label" for="([^"]+)"[^>]*>Average Pay Growth/);
    expect(field?.[2]).toBe(`${field?.[1]}-field`);
    expect(html).toContain(`id="${field?.[2]}"`);
    expect(html).toContain('value="3.5"');
    const rateSliders = (html.match(/<input type="range"[^>]*>/g) ?? []).filter(tag => tag.includes('aria-valuetext'));
    expect(rateSliders).toHaveLength(2);
    for (const slider of rateSliders) expect(slider).toContain('step="0.001"');
  });
});

describe('search limits', () => {
  it('stops limits the server would refuse', () => {
    expect(searchLimitsError({ search_mode: 'horizon', salary_growth_max: 0.3 })).toBe('Keep the hire pay growth limit at 25% or lower.');
    expect(searchLimitsError({ search_mode: 'new_hire_scale', salary_growth_max: 0.3 })).toBe('Keep the hire pay growth limit at 25% or lower.');
    expect(searchLimitsError({ search_mode: 'horizon', raise_min: 0.1, raise_max: 0.05 })).toBe('Highest raises must be above lowest raises.');
    expect(searchLimitsError({ search_mode: 'horizon', hire_pay_ratio_min: 1.1, hire_pay_ratio_max: 1.0 })).toBe('Highest hire pay must be above lowest hire pay.');
  });

  it('accepts the defaults', () => {
    expect(searchLimitsError({ search_mode: 'horizon' })).toBeNull();
    expect(searchLimitsError({ search_mode: 'levers' })).toBeNull();
  });
});

describe('search input lines', () => {
  it('names every start and bound of a two-dial search', () => {
    expect(searchInputLines({
      tolerance_pct: 0.05,
      max_iterations: 8,
      search_mode: 'new_hire_scale',
      initial_scale: 1.5,
      scale_min: 0.5,
      scale_max: 4,
      solve_salary_growth: true,
      salary_growth_min: 0,
      salary_growth_max: 0.08,
      compound_band_pct: 0.04,
      solve_raise_budget: true,
      raise_budget_limit_pct: 1,
    })).toEqual([
      'Tolerance ±0.05pp, up to 8 runs.',
      'New-hire scale starts at 1.50×, searched from 0.50× to 4.00×.',
      'Starting-pay growth searched from 0.0% to 8.0%/yr.',
      'Horizon mean held within ±0.04pp of the target.',
      'Raise budget set from the target, within 1.0pp of the starting raises.',
    ]);
  });

  it('names every bound of a horizon search', () => {
    expect(searchInputLines({ search_mode: 'horizon', raise_min: 0.01, raise_max: 0.1, salary_growth_max: 0.08 })).toEqual([
      'Horizon growth within ±0.25pp, each year within ±0.50pp, on the mean of 3 seeds.',
      'Raises searched from 1.0% to 10.0%.',
      'Hire pay growth searched from 0.0% to 8.0%/yr.',
      'Hire pay searched from 90.0% to 110.0% of existing staff.',
    ]);
  });

  it('summarizes a horizon result and any limit it sits on', () => {
    const lines = horizonSummaryLines({
      cagr_pct: 5.55, cagr_error_pct: 0.05, guardrail_misses: 0, active_bounds: ['hire_pay_ratio:lower'],
      seeds: [{ seed: 42, cagr_pct: 5.59, annual_growth_pct: [] }],
    } as unknown as Parameters<typeof horizonSummaryLines>[0]);
    expect(lines).toEqual([
      'Horizon growth 5.55% (+0.05pp from target).',
      'Years outside the guardrail on the seed average: 0.',
      'By seed: 42: 5.59%.',
      'At a search limit: hire pay ratio lower.',
    ]);
  });

  it('leaves out dials a raises-only search does not use', () => {
    expect(searchInputLines({ search_mode: 'levers', tolerance_pct: 0.1, max_iterations: 4 }))
      .toEqual(['Tolerance ±0.10pp, up to 4 runs.']);
  });
});

describe('apply notes (#1398)', () => {
  it('labels each note with the workspace or the scenario name', () => {
    const result = {
      workspace_updated: true, total_applied: 2, total_failed: 0, workspace_note: 'Left out hire pay.',
      scenarios: [
        { scenario_id: 'a', success: true, error: null, note: null },
        { scenario_id: 'b', success: true, error: null, note: 'Left out hire pay.' },
      ],
    };
    expect(applyNotes(result, [{ id: 'a', name: 'Baseline' }, { id: 'b', name: 'Growth' }])).toEqual([
      'Workspace settings: Left out hire pay.',
      'Growth: Left out hire pay.',
    ]);
  });
});
