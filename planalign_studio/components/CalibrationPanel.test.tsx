import type { ReactNode } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import CalibrationPanel from './CalibrationPanel';
import { elements, mount, rendered, textOf, unmount, update } from './hookRuntime';
import type { AutoCalibrationOutcome, CalibrationRunSummary } from '../services/api';

const outlet = vi.hoisted(() => ({ activeWorkspace: { id: 'w1', name: 'First' } }));
vi.mock('react', async original => ({
  ...await original<typeof import('react')>(),
  ...(await import('./hookRuntime')).hookMocks,
}));
vi.mock('react-router-dom', () => ({ useOutletContext: () => outlet }));
vi.mock('../hooks/useChartTheme', async () => {
  const { CHART_THEMES } = await import('../theme/chartTheme');
  return { useChartTheme: () => CHART_THEMES.light };
});

const EXPAND = ['RecentCalibrations', 'RunRow', 'RunAction'];
const screen = () => textOf(EXPAND, rendered());
const buttons = (label: string) => elements(EXPAND, rendered()).filter(e => e.type === 'button' && textOf(EXPAND, e.props.children as ReactNode).trim() === label);
const button = (label: string) => {
  const [found] = buttons(label);
  if (!found) throw new Error(`No "${label}" button in: ${screen()}`);
  return found;
};
const slider = (key: string) => elements(EXPAND, rendered()).find(e => e.props.s?.key === key)!.props;
const settle = (ms = 0) => vi.advanceTimersByTimeAsync(ms);
const click = async (label: string) => {
  expect(button(label).props.disabled, `${label} is disabled`).toBeFalsy();
  button(label).props.onClick();
  await settle();
};

const context = (id: string) => ({
  workspace_id: 'w1', scenario_id: 'base', source_scenario_id: 'base', source_run_id: 'src',
  config_fingerprint: `cfg-${id}`, census_fingerprint: 'census', random_seed: 42, start_year: 2025, end_year: 2027,
});

function summary(run_id: string, overrides: Partial<CalibrationRunSummary> = {}): CalibrationRunSummary {
  return {
    run_id, kind: 'optimize', status: 'completed', created_at: '2026-12-01T10:00:00Z', completed_at: '2026-12-01T10:20:00Z',
    context: context(run_id), search_mode: 'horizon', target_workforce_growth: 0.02, target_comp_growth: 0.041,
    outcome_status: 'converged', max_abs_error_pct: 0.12, error: null, applied_at: null, matches_current: true, ...overrides,
  };
}

function outcome(overrides: Partial<AutoCalibrationOutcome> = {}): AutoCalibrationOutcome {
  return {
    achieved_comp_growth_pct: 4.1, best_params: { cola_rate: 0.011, merit_budget: 0.022 }, best_salary_growth_rate: null,
    best_scale: null, converged: true, cost_estimate: [], end_year: 2027, growth_metric: 'payroll_per_head', horizon: null,
    iterations: [], max_abs_error_pct: 0.12, message: 'Solved it.', objective: 'max_annual_error', reason: null,
    results: [{
      simulation_year: 2026, avg_compensation: 100000, yoy_growth_pct: 4.1, target_growth_pct: 4.1, growth_delta_pct: 0,
      active_avg_compensation: null, active_growth_pct: null, headcount: 100, headcount_growth_pct: 2,
      total_compensation: 1e7, total_comp_growth_pct: 6, new_hire_gap: null,
    } as AutoCalibrationOutcome['results'][number]],
    settings: { search_mode: 'horizon', target_comp_growth: 0.041, target_workforce_growth: 0.02 },
    start_year: 2025, starting_params: { cola_rate: 0.02, merit_budget: 0.03 }, status: 'converged',
    target_comp_growth_pct: 4.1, ...overrides,
  };
}

const job = (run_id: string, status: string, extra: object = {}) => ({
  run_id, kind: 'optimize', status, context: context(run_id), outcome: null, results: null, error: null, error_status: null, ...extra,
});
const finished = (run_id: string, overrides: Partial<AutoCalibrationOutcome> = {}) =>
  job(run_id, 'completed', { outcome: outcome(overrides) });

const config = {
  simulation: { start_year: 2025, end_year: 2027, target_growth_rate: 0.03 },
  compensation: { cola_rate: 0.02, merit_budget: 0.035, target_compensation_growth_percent: 3.5 },
  workforce: { total_termination_rate: 0.12, new_hire_termination_rate: 0.25 },
  new_hire: { shared_pay_scale: true, job_level_compensation: [{ level: 1, name: 'Staff', min_compensation: 50000, max_compensation: 80000 }] },
};

interface Call { method: string; path: string; body: any }
type Reply = unknown | (() => unknown);
let calls: Call[];
let lists: Record<string, Reply>;
let jobs: Record<string, Reply>;
let routes: Record<string, Reply>;

function reply({ method, path }: Call): unknown {
  const url = new URL(path, 'http://studio');
  const pick = (value: Reply) => (typeof value === 'function' ? value() : value);
  const route = routes[`${method} ${url.pathname}`];
  if (route !== undefined) return pick(route);
  if (url.pathname === '/api/calibration/runs') return pick(lists[url.searchParams.get('workspace_id')!] ?? []);
  const run = /^\/api\/calibration\/runs\/([^/]+)$/.exec(url.pathname);
  if (run) return pick(jobs[run[1]]);
  if (url.pathname.endsWith('/config')) return config;
  if (url.pathname.endsWith('/scenarios')) return [{ id: 'base', name: 'Baseline' }];
  return { id: 'w1', base_config: {} };
}

const called = (method: string, path: string) => calls.filter(c => c.method === method && c.path.startsWith(path));
const pollsOf = (runId: string) => called('GET', `/api/calibration/runs/${runId}`).length;

beforeEach(() => {
  vi.useFakeTimers();
  outlet.activeWorkspace = { id: 'w1', name: 'First' };
  calls = [];
  lists = {};
  jobs = {};
  routes = {};
  vi.stubGlobal('document', {});
  vi.stubGlobal('fetch', async (path: string, init?: RequestInit) => {
    const call = { method: init?.method ?? 'GET', path, body: init?.body ? JSON.parse(String(init.body)) : undefined };
    calls.push(call);
    const body = await reply(call);
    init?.signal?.throwIfAborted();
    return body instanceof Response ? body : new Response(JSON.stringify(body));
  });
});
afterEach(() => { unmount(); vi.useRealTimers(); vi.unstubAllGlobals(); });

async function open(): Promise<void> {
  mount(() => CalibrationPanel());
  await settle();
}

describe('re-attaching to a calibration in progress', () => {
  it('restores Calibrating and Cancel, then shows the result without touching the controls', async () => {
    lists.w1 = [summary('live', { status: 'running', matches_current: null })];
    jobs.live = job('live', 'running');
    await open();
    expect(screen()).toContain('Calibrating…');
    expect(button('Cancel').props.disabled).toBe(false);
    expect(pollsOf('live')).toBe(1);

    lists.w1 = [summary('live')];
    jobs.live = finished('live', { best_scale: 2.5 });
    await settle(2000);
    expect(screen()).toContain('Solved it.');
    expect(screen()).not.toContain('controls updated');
    expect(slider('workforce_growth_rate').value).toBe(0.03);
    expect(slider('target_growth_pct').value).toBe(0.035);
    expect(button('Apply to Workspace + Scenarios').props.disabled).toBe(false);
    expect(called('POST', '/api')).toHaveLength(0);
  });

  it('sends Cancel to the re-attached run', async () => {
    lists.w1 = [summary('live', { status: 'queued', matches_current: null })];
    jobs.live = job('live', 'queued');
    routes['POST /api/calibration/runs/live/cancel'] = () => (jobs.live = job('live', 'cancelled'));
    await open();
    await click('Cancel');
    await settle(2000);
    expect(screen()).toContain('Calibration cancelled.');
    expect(pollsOf('live')).toBe(2);
  });

  it('keeps a result that arrived before the Cancel request failed', async () => {
    let fail!: () => void;
    lists.w1 = [summary('live', { status: 'running', matches_current: null })];
    jobs.live = job('live', 'running');
    routes['POST /api/calibration/runs/live/cancel'] = () => new Promise((_, reject) => { fail = () => reject(new Error('Network down')); });
    await open();
    await click('Cancel');
    jobs.live = finished('live');
    lists.w1 = [summary('live')];
    await settle(2000);
    fail();
    await settle();
    expect(screen()).toContain('Solved it.');
    expect(screen()).not.toContain('No calibration result');
  });

  it('does not let a late list take over a calibration just started', async () => {
    let answer!: (runs: unknown) => void;
    lists.w1 = () => new Promise(resolve => { answer = resolve; });
    routes['POST /api/calibration/optimize'] = { run_id: 'mine', status: 'queued' };
    jobs.mine = job('mine', 'running');
    jobs.other = job('other', 'running');
    await open();
    const late = answer;
    await click('Calibrate');
    const rows = [summary('other', { status: 'running', matches_current: null }), summary('mine', { status: 'running', matches_current: null })];
    late(rows);
    answer(rows);
    await settle(4000);
    expect(pollsOf('other')).toBe(0);
    expect(pollsOf('mine')).toBeGreaterThan(1);
  });
});

describe('a new calibration', () => {
  it('updates the controls and refreshes the list when it starts and ends', async () => {
    routes['POST /api/calibration/optimize'] = { run_id: 'mine', status: 'queued' };
    jobs.mine = job('mine', 'running');
    await open();
    expect(screen()).not.toContain('Recent calibrations');
    const before = called('GET', '/api/calibration/runs?').length;
    lists.w1 = [summary('mine', { status: 'running', matches_current: null })];
    await click('Calibrate');
    expect(called('GET', '/api/calibration/runs?')).toHaveLength(before + 1);
    jobs.mine = finished('mine');
    lists.w1 = [summary('mine')];
    await settle(2000);
    expect(called('GET', '/api/calibration/runs?')).toHaveLength(before + 2);
    expect(screen()).toContain('controls updated');
    expect(screen()).toContain('Shown above');
  });

  it('does not start for the old workspace after a switch while its scenario runs', async () => {
    routes['POST /api/calibration/optimize'] = new Response(JSON.stringify({ detail: 'No completed simulation matches' }), { status: 409 });
    routes['GET /api/scenarios/base/run/status'] = { status: 'completed', progress: 100 };
    await open();
    await click('Calibrate');
    await click('Run scenario as-is, then calibrate');
    const posts = called('POST', '/api/calibration/optimize').length;
    outlet.activeWorkspace = { id: 'w2', name: 'Second' };
    update();
    await settle(10000);
    expect(called('POST', '/api/calibration/optimize')).toHaveLength(posts);
    expect(button('Calibrate').props.disabled).toBe(false);
  });
});

describe('retrieving a result after its status could not be read', () => {
  /** Lose contact with `runId`, then get its result with the button. */
  const loseThenRetrieve = async (runId: string) => {
    jobs[runId] = () => new Response('{}', { status: 503 });
    await settle(20_000);
    expect(button('Retrieve result')).toBeTruthy();
    jobs[runId] = finished(runId);
    await click('Retrieve result');
  };

  it('loads the solved values into the controls for a calibration started here', async () => {
    routes['POST /api/calibration/optimize'] = { run_id: 'mine', status: 'queued' };
    jobs.mine = job('mine', 'running');
    await open();
    expect(screen()).toContain('Raises start at COLA 2.0%, merit 3.5%.');
    await click('Calibrate');
    await loseThenRetrieve('mine');
    expect(screen()).toContain('controls updated');
    expect(screen()).toContain('Raises start at COLA 1.1%, merit 2.2%');
  });

  it('leaves the controls alone for a re-attached calibration', async () => {
    lists.w1 = [summary('live', { status: 'running', matches_current: null })];
    jobs.live = job('live', 'running');
    await open();
    await loseThenRetrieve('live');
    expect(screen()).toContain('Solved it.');
    expect(screen()).not.toContain('controls updated');
  });
});

describe('reopening a finished calibration', () => {
  it('is not offered when the run has no result to show', async () => {
    lists.w1 = [summary('empty', { outcome_status: null, matches_current: null })];
    await open();
    expect(screen()).toContain('Finished');
    expect(buttons('Show result')).toHaveLength(0);
    expect(screen()).not.toContain('Can be applied');
  });

  it('applies it with its own context and run ID, and keeps the Applied feedback', async () => {
    lists.w1 = [summary('done'), summary('older', { status: 'failed', error: 'Worker stopped', matches_current: null })];
    jobs.done = finished('done');
    routes['POST /api/calibration/apply'] = () => {
      lists.w1 = [summary('done', { applied_at: '2026-12-02T09:00:00Z', matches_current: false })];
      return { scenarios: [], total_applied: 2, total_failed: 0, workspace_note: null, workspace_updated: true };
    };
    await open();
    expect(screen()).toContain('Can be applied');
    expect(screen()).toContain('Worker stopped');
    expect(screen()).toContain('4.1%');
    await click('Show result');
    expect(screen()).toContain('Solved it.');
    expect(screen()).toContain('Shown above');
    await click('Apply to Workspace + Scenarios');
    expect(called('POST', '/api/calibration/apply')[0].body).toEqual({
      context: context('done'), best_params: { cola_rate: 0.011, merit_budget: 0.022 }, target_comp_growth_pct: 4.1, run_id: 'done',
    });
    expect(screen()).toContain('Applied ✓');
    expect(screen()).toContain('Updated workspace base config and 2 scenarios.');
    expect(screen()).not.toContain('Already applied');
    expect(screen()).toContain('Solved it.');
  });

  it('allows only one apply at a time', async () => {
    let answer!: (value: unknown) => void;
    lists.w1 = [summary('first'), summary('second')];
    jobs.first = finished('first');
    jobs.second = finished('second');
    routes['POST /api/calibration/apply'] = () => new Promise(resolve => { answer = resolve; });
    await open();
    await click('Show result');
    await click('Apply to Workspace + Scenarios');
    expect(button('Show result').props.disabled).toBe(true);
    expect(button('Applying…').props.disabled).toBe(true);
    answer({ scenarios: [], total_applied: 1, total_failed: 0, workspace_note: null, workspace_updated: true });
    await settle();
    expect(button('Show result').props.disabled).toBe(false);
  });

  it('blocks Apply for a stale run but still shows it, ignoring other stale runs', async () => {
    lists.w1 = [summary('good'), summary('stale', { matches_current: false })];
    jobs.good = finished('good');
    jobs.stale = finished('stale', { message: 'Old answer.' });
    await open();
    expect(screen()).toContain('Settings or census changed since');
    await click('Show result');
    expect(button('Apply to Workspace + Scenarios').props.disabled).toBe(false);
    await click('Show result');
    expect(screen()).toContain('Old answer.');
    expect(button('Apply to Workspace + Scenarios').props.disabled).toBe(true);
    expect(screen()).toContain("so it can't be applied");
    expect(button('Load these inputs to rerun').props.disabled).toBe(false);
  });

  it('says when a run was already applied instead of calling it stale', async () => {
    lists.w1 = [summary('done', { applied_at: '2026-12-02T09:00:00Z', matches_current: false })];
    jobs.done = finished('done');
    await open();
    await click('Show result');
    expect(button('Apply to Workspace + Scenarios').props.disabled).toBe(true);
    expect(screen()).toContain('Already applied on');
    expect(screen()).not.toContain('changed since');
  });

  it('notes limits from the run, not from the current controls', async () => {
    lists.w1 = [summary('done')];
    jobs.done = finished('done', {
      best_scale: 1.5, settings: { search_mode: 'new_hire_scale', scale_max: 1.5, target_comp_growth: 0.04, target_workforce_growth: 0.02 },
    });
    await open();
    await click('Show result');
    expect(screen()).toContain('New-hire scale ended at its 1.50× limit.');
  });
});

describe('loading a saved run\'s inputs', () => {
  it('restores another solve mode, its inputs and its years after the settings reload', async () => {
    lists.w1 = [summary('done', { search_mode: 'levers' })];
    jobs.done = finished('done', {
      start_year: 2026, end_year: 2029,
      settings: { search_mode: 'levers', target_comp_growth: 0.051, target_workforce_growth: 0.012, tolerance_pct: 0.2 },
      starting_params: {
        cola_rate: 0.013, merit_budget: 0.027, total_termination_rate: 0.09, new_hire_termination_rate: 0.31,
        job_level_compensation: [{ level: 1, name: 'Staff', min_compensation: 61000, max_compensation: 99000 }],
      },
    });
    routes['POST /api/calibration/optimize'] = { run_id: 'again', status: 'queued' };
    jobs.again = job('again', 'running');
    await open();
    await click('Show result');
    expect(slider('target_growth_pct').value).toBe(0.035);
    await click('Load these inputs to rerun');
    expect(slider('target_growth_pct').value).toBe(0.051);
    expect(screen()).toContain('Solved it.');
    await click('Calibrate');
    const { body } = called('POST', '/api/calibration/optimize')[0];
    expect(body).toMatchObject({
      start_year: 2026, end_year: 2029,
      settings: { search_mode: 'levers', target_comp_growth: 0.051, target_workforce_growth: 0.012, tolerance_pct: 0.2 },
      params: {
        cola_rate: 0.013, merit_budget: 0.027, total_termination_rate: 0.09, new_hire_termination_rate: 0.31,
        job_level_compensation: [{ level: 1, min_compensation: 61000, max_compensation: 99000 }],
      },
    });
  });

  it('combines COLA and merit when the scenario has since moved to a raise budget', async () => {
    lists.w1 = [summary('done')];
    jobs.done = finished('done');
    routes['GET /api/workspaces/w1/scenarios/base/config'] = { ...config, compensation: { raise_budget: 0.04 } };
    routes['POST /api/calibration/optimize'] = { run_id: 'again', status: 'queued' };
    jobs.again = job('again', 'running');
    await open();
    await click('Show result');
    await click('Load these inputs to rerun');
    await click('Calibrate');
    const { params } = called('POST', '/api/calibration/optimize')[0].body;
    expect(params.cola_rate).toBe(0);
    expect(params.merit_budget).toBeCloseTo(0.05);
  });

  it('loads them in place when the solve mode is the same', async () => {
    lists.w1 = [summary('done')];
    jobs.done = finished('done');
    await open();
    await click('Show result');
    const loads = called('GET', '/api/workspaces/w1/scenarios/base/config').length;
    await click('Load these inputs to rerun');
    expect(slider('workforce_growth_rate').value).toBe(0.02);
    expect(called('GET', '/api/workspaces/w1/scenarios/base/config')).toHaveLength(loads);
  });
});

describe('leaving while a calibration is polled', () => {
  beforeEach(async () => {
    lists.w1 = [summary('live', { status: 'running', matches_current: null })];
    jobs.live = job('live', 'running');
    await open();
  });

  it('stops polling on unmount without cancelling the job', async () => {
    unmount();
    await settle(20000);
    expect(pollsOf('live')).toBe(1);
    expect(called('POST', '/api')).toHaveLength(0);
  });

  it('drops a late answer after a workspace switch, and re-attaches on return', async () => {
    let answer!: (value: unknown) => void;
    jobs.live = () => new Promise(resolve => { answer = resolve; });
    await settle(2000);
    expect(pollsOf('live')).toBe(2);
    outlet.activeWorkspace = { id: 'w2', name: 'Second' };
    update();
    answer(finished('live'));
    await settle(20000);
    expect(screen()).not.toContain('Solved it.');
    expect(screen()).not.toContain('No calibration result');
    expect(screen()).not.toContain('Calibrating…');
    expect(button('Calibrate').props.disabled).toBe(false);
    expect(pollsOf('live')).toBe(2);
    expect(called('POST', '/api')).toHaveLength(0);

    jobs.live = job('live', 'running');
    outlet.activeWorkspace = { id: 'w1', name: 'First' };
    update();
    await settle();
    expect(screen()).toContain('Calibrating…');
    expect(pollsOf('live')).toBe(3);
  });
});

it('reports a list that failed to load, offers a retry, and still calibrates', async () => {
  lists.w1 = () => new Response(JSON.stringify({ detail: 'Disk is busy' }), { status: 500 });
  await open();
  expect(screen()).toContain('Could not load recent calibrations: Disk is busy');
  expect(button('Calibrate').props.disabled).toBe(false);
  lists.w1 = [summary('done')];
  await click('Try again');
  expect(screen()).not.toContain('Could not load');
  expect(buttons('Show result')).toHaveLength(1);
});
