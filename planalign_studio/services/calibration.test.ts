import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  ApiError, applyCalibrationCandidate, CalibrationCancelled, CalibrationStatusUnavailable, cancelCalibrationRun,
  listCalibrationRuns, optimizeCalibration, retrieveCalibrationResult,
  type AutoCalibrationOutcome, type AutoCalibrationRequest, type CalibrationContext,
} from './api';

const completed = {
  run_id: 'autocal-test', status: 'completed',
  context: { workspace_id: 'workspace', scenario_id: 'baseline' },
  outcome: { results: [{ simulation_year: 2027 }], best_params: { cola_rate: 0.02 } },
};
const json = (body: unknown) => new Response(JSON.stringify(body));
const fetchMock = vi.fn();

beforeEach(() => {
  vi.useFakeTimers();
  vi.stubGlobal('fetch', fetchMock);
  fetchMock.mockReset();
});
afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals(); });

describe('calibration result retrieval', () => {
  it('survives network and proxy failures and returns the original candidate without another POST', async () => {
    fetchMock.mockResolvedValueOnce(json({ run_id: 'autocal-test' }))
      .mockResolvedValueOnce(json({ status: 'running' }))
      .mockRejectedValueOnce(new TypeError('Failed to fetch'))
      .mockResolvedValueOnce(new Response('Gateway timeout', { status: 504 }))
      .mockResolvedValueOnce(json(completed));
    const pending = optimizeCalibration({} as AutoCalibrationRequest);
    await vi.runAllTimersAsync();
    expect(await pending).toEqual({ run_id: completed.run_id, outcome: completed.outcome, context: completed.context });
    expect(fetchMock.mock.calls.filter(([, init]) => init.method === 'POST')).toHaveLength(1);
    for (const [url, init] of fetchMock.mock.calls.slice(1)) {
      expect(url).toContain('/calibration/runs/autocal-test');
      expect(init.cache).toBe('no-store');
      expect(init.signal).toBeInstanceOf(AbortSignal);
    }
  });

  it('retains the run ID after repeated status failures and can retrieve that same result later', async () => {
    fetchMock.mockRejectedValue(new TypeError('Disconnected'));
    const pending = retrieveCalibrationResult('autocal-test').catch(error => error);
    await vi.runAllTimersAsync();
    const error = await pending;
    expect(error).toBeInstanceOf(CalibrationStatusUnavailable);
    expect(error.runId).toBe('autocal-test');
    expect(fetchMock).toHaveBeenCalledTimes(5);
    fetchMock.mockResolvedValueOnce(json(completed));
    expect((await retrieveCalibrationResult(error.runId)).outcome).toEqual(completed.outcome);
    expect(fetchMock.mock.calls.every(([, init]) => !init.method)).toBe(true);
  });

  it('does not retry or conceal a reported engine failure', async () => {
    fetchMock.mockResolvedValue(json({ status: 'failed', error: 'Calibration job failed: error_id=abc', error_status: 500 }));
    await expect(retrieveCalibrationResult('autocal-test')).rejects.toThrow('error_id=abc');
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it('tells the user to start again when the server job is gone', async () => {
    fetchMock.mockResolvedValue(new Response(JSON.stringify({ detail: 'Run not found' }), { status: 404 }));
    const error: unknown = await retrieveCalibrationResult('autocal-test').catch((cause: unknown) => cause);
    expect(error).toBeInstanceOf(ApiError);
    expect(error).not.toBeInstanceOf(CalibrationStatusUnavailable);
    expect(error).toMatchObject({
      status: 404,
      message: 'Calibration run no longer available; start again.',
    });
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it.each([
    { ...completed, outcome: null },
    { ...completed, context: null },
    { ...completed, outcome: { ...completed.outcome, results: [] } },
  ])('rejects a completed job without an applicable result', async job => {
    fetchMock.mockResolvedValue(json(job));
    await expect(retrieveCalibrationResult('autocal-test')).rejects.toBeInstanceOf(ApiError);
  });
});

it.each([true, false])('serializes solve_salary_growth=%s in the optimizer request', async solve => {
  fetchMock.mockResolvedValueOnce(json({ run_id: 'autocal-test' }))
    .mockResolvedValueOnce(json(completed));
  const request: AutoCalibrationRequest = {
    workspace_id: 'workspace',
    settings: {
      target_workforce_growth: 0.03,
      target_comp_growth: 0.04,
      search_mode: 'new_hire_scale',
      solve_salary_growth: solve,
      base_job_level_compensation: [
        { level: 1, min_compensation: 50000, max_compensation: 80000 },
      ],
    },
  };
  const pending = optimizeCalibration(request);
  await vi.runAllTimersAsync();
  await pending;
  expect(JSON.parse(fetchMock.mock.calls[0][1].body).settings.solve_salary_growth).toBe(solve);
});

it('posts cancellation to the run endpoint and returns the job', async () => {
  const cancelled = { run_id: 'autocal-test', status: 'cancelled' };
  fetchMock.mockResolvedValueOnce(json(cancelled));
  expect(await cancelCalibrationRun('autocal-test')).toEqual(cancelled);
  expect(fetchMock).toHaveBeenCalledWith(
    expect.stringContaining('/api/calibration/runs/autocal-test/cancel'),
    expect.objectContaining({ method: 'POST' }),
  );
});

it('reports the enqueued run ID before polling', async () => {
  const onStarted = vi.fn();
  fetchMock.mockResolvedValueOnce(json({ run_id: 'autocal-test' }))
    .mockImplementationOnce(() => {
      expect(onStarted).toHaveBeenCalledExactlyOnceWith('autocal-test');
      return Promise.resolve(json(completed));
    });
  await optimizeCalibration({} as AutoCalibrationRequest, onStarted);
  expect(onStarted).toHaveBeenCalledExactlyOnceWith('autocal-test');
});

it('reports cancellation without offering result recovery', async () => {
  fetchMock.mockResolvedValueOnce(json({ status: 'cancelled' }));
  const error: unknown = await retrieveCalibrationResult('autocal-test').catch((cause: unknown) => cause);
  expect(error).toBeInstanceOf(CalibrationCancelled);
  expect(error).toBeInstanceOf(ApiError);
  expect(error).not.toBeInstanceOf(CalibrationStatusUnavailable);
  expect(error).toMatchObject({ status: 409, message: 'Calibration cancelled' });
  expect(fetchMock).toHaveBeenCalledTimes(1);
});

it('lists the runs of one scenario', async () => {
  fetchMock.mockResolvedValueOnce(json([{ run_id: 'autocal-test' }]));
  expect(await listCalibrationRuns('work space', 'base')).toEqual([{ run_id: 'autocal-test' }]);
  expect(fetchMock.mock.calls[0][0]).toBe('/api/calibration/runs?workspace_id=work+space&scenario_id=base');
});

it('sends the run ID with Apply so the run is marked applied', async () => {
  fetchMock.mockResolvedValueOnce(json({ total_applied: 1 }));
  await applyCalibrationCandidate(
    completed.context as CalibrationContext,
    { best_params: { cola_rate: 0.02 }, target_comp_growth_pct: 4 } as AutoCalibrationOutcome,
    'autocal-test',
  );
  expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual({
    context: completed.context, best_params: { cola_rate: 0.02 }, target_comp_growth_pct: 4, run_id: 'autocal-test',
  });
});

describe('aborting a calibration wait', () => {
  it('stops between polls with the abort reason and never cancels the job', async () => {
    const controller = new AbortController();
    fetchMock.mockImplementation(async () => json({ status: 'running' }));
    const pending = retrieveCalibrationResult('autocal-test', controller.signal).catch((cause: unknown) => cause);
    await vi.advanceTimersByTimeAsync(2000);
    expect(fetchMock).toHaveBeenCalledTimes(2);
    controller.abort();
    expect(await pending).toBe(controller.signal.reason);
    await vi.advanceTimersByTimeAsync(20000);
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(fetchMock.mock.calls.every(([, init]) => !init.method)).toBe(true);
  });

  it('aborts a status request in flight instead of retrying it', async () => {
    const controller = new AbortController();
    fetchMock.mockImplementation((_url, init) => new Promise((_resolve, reject) => {
      init.signal.addEventListener('abort', () => reject(init.signal.reason));
    }));
    const pending = retrieveCalibrationResult('autocal-test', controller.signal).catch((cause: unknown) => cause);
    controller.abort();
    expect(await pending).toBe(controller.signal.reason);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it('lets a start request finish, then does not poll or report it', async () => {
    const controller = new AbortController();
    const onStarted = vi.fn();
    fetchMock.mockResolvedValueOnce(json({ run_id: 'autocal-test' }));
    const pending = optimizeCalibration({} as AutoCalibrationRequest, onStarted, controller.signal).catch((cause: unknown) => cause);
    controller.abort();
    expect(await pending).toBe(controller.signal.reason);
    expect(fetchMock.mock.calls[0][1].signal).toBeUndefined();
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(onStarted).not.toHaveBeenCalled();
  });
});
