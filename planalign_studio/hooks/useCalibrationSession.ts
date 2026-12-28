import { useCallback, useEffect, useRef, useState } from 'react';
import {
  cancelCalibrationRun,
  retrieveCalibrationResult,
  CalibrationCancelled,
  CalibrationStatusUnavailable,
  type AutoCalibrationResponse,
  type CalibrationRunSummary,
} from '../services/api';
import { isActiveRun } from '../components/calibrationHistory';
import { errorText, isMissingRunError } from '../components/calibrationScenario';

/** The result on screen. `restored`: reopened or re-attached, so the controls were left alone. */
export interface ShownCalibration extends AutoCalibrationResponse {
  restored: boolean;
}

interface SessionState {
  activity: 'calibrating' | 'opening' | null;
  /** The server run being waited on; null until the server has accepted one. */
  runId: string | null;
  cancelling: boolean;
  cancelled: boolean;
  progress: string | null;
  error: string | null;
  /** The scenario hasn't been run as configured, so there was nothing to calibrate against. */
  missingRun: boolean;
  /** A run whose status could not be read; the server may still have its result. */
  recoverable: { runId: string; restored: boolean } | null;
  shown: ShownCalibration | null;
}

const IDLE: SessionState = {
  activity: null, runId: null, cancelling: false, cancelled: false, progress: null,
  error: null, missingRun: false, recoverable: null, shown: null,
};

function failureState(e: unknown, restored: boolean): SessionState {
  if (e instanceof CalibrationCancelled) return { ...IDLE, cancelled: true };
  return {
    ...IDLE,
    error: errorText(e) || 'Calibration stopped without a result. Please try again.',
    missingRun: isMissingRunError(e),
    recoverable: e instanceof CalibrationStatusUnavailable ? { runId: e.runId, restored } : null,
  };
}

/** One stay on a workspace + scenario. Leaving aborts its signal, so nothing late can write state. */
interface Visit {
  controller: AbortController;
  busy: boolean;
  mayAutoFollow: boolean;
}

export type CalibrationWork = (
  signal: AbortSignal,
  onStarted: (runId: string) => void,
) => Promise<AutoCalibrationResponse>;

/**
 * The calibration being waited on and the result on screen, for one target.
 * New, re-attached and reopened runs all go through `run`. Leaving the target
 * or unmounting only stops waiting: the server keeps running the job.
 */
export function useCalibrationSession(target: string) {
  const [state, setState] = useState<SessionState>(IDLE);
  // Bumped whenever the server's list of runs may have changed.
  const [revision, setRevision] = useState(0);
  const visit = useRef<Visit | null>(null);
  const patch = useCallback((next: Partial<SessionState>) => setState(prev => ({ ...prev, ...next })), []);
  const historyChanged = useCallback(() => setRevision(n => n + 1), []);

  useEffect(() => {
    const controller = new AbortController();
    visit.current = { controller, busy: false, mayAutoFollow: true };
    return () => {
      controller.abort();
      visit.current = null;
      setState(IDLE);
    };
  }, [target]);

  /** Resolves to the result, or null if it failed, was refused, or the target was left. */
  const run = useCallback(async (
    work: CalibrationWork,
    { restored = false, activity = 'calibrating' }: { restored?: boolean; activity?: 'calibrating' | 'opening' } = {},
  ): Promise<AutoCalibrationResponse | null> => {
    const current = visit.current;
    if (!current || current.busy) return null;
    current.busy = true;
    current.mayAutoFollow = false;
    const { signal } = current.controller;
    setState({ ...IDLE, activity });
    const onStarted = (runId: string) => {
      if (signal.aborted) return;
      patch({ runId });
      historyChanged();
    };
    let response: AutoCalibrationResponse | null = null;
    let settled: SessionState;
    try {
      response = await work(signal, onStarted);
      settled = { ...IDLE, shown: { ...response, restored } };
    } catch (e) {
      settled = failureState(e, restored);
    }
    if (signal.aborted) return null;
    current.busy = false;
    setState(settled);
    historyChanged();
    return response;
  }, [patch, historyChanged]);

  /** Wait for a run the server already has, or reopen a finished one. */
  const follow = useCallback((
    runId: string,
    { restored = true, activity = 'calibrating' }: { restored?: boolean; activity?: 'calibrating' | 'opening' } = {},
  ) => run(
    signal => {
      patch({ runId });
      return retrieveCalibrationResult(runId, signal);
    },
    { restored, activity },
  ), [run, patch]);

  /**
   * Re-attach to a run in progress, from the first list of this visit only. A
   * later list must not replace a result on screen or a calibration just started.
   */
  const autoFollow = useCallback((runs: CalibrationRunSummary[]) => {
    const current = visit.current;
    if (!current?.mayAutoFollow) return;
    current.mayAutoFollow = false;
    const active = runs.find(isActiveRun);
    if (active) void follow(active.run_id);
  }, [follow]);

  const cancel = async () => {
    const signal = visit.current?.controller.signal;
    const { runId } = state;
    if (!signal || !runId || state.cancelling) return;
    patch({ cancelling: true });
    try {
      await cancelCalibrationRun(runId);
    } catch (e) {
      if (signal.aborted) return;
      // The run may have finished meanwhile; its result stands.
      setState(prev => (prev.runId === runId ? { ...prev, error: errorText(e), cancelling: false } : prev));
    }
  };

  /** Take the result off screen, e.g. when another solve mode is picked. */
  const clear = useCallback(
    () => patch({ shown: null, error: null, missingRun: false, recoverable: null, cancelled: false }),
    [patch],
  );
  const setProgress = useCallback((progress: string | null) => patch({ progress }), [patch]);
  const setError = useCallback((error: string | null) => patch({ error }), [patch]);

  return { ...state, revision, historyChanged, run, follow, autoFollow, cancel, clear, setProgress, setError };
}
