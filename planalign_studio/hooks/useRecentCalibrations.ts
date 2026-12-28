import { useCallback, useEffect, useRef, useState } from 'react';
import { listCalibrationRuns, type CalibrationRunSummary } from '../services/api';
import { errorText } from '../components/calibrationScenario';

interface Options {
  workspaceId: string;
  scenarioId: string;
  /** Wait until the target's settings have loaded. */
  enabled: boolean;
  /** Change it to reload. */
  revision: number;
  /** Called with each list that arrives while its target is still selected. */
  onLoaded: (runs: CalibrationRunSummary[]) => void;
}

interface History {
  target: string;
  runs: CalibrationRunSummary[];
  error: string | null;
}

const NO_RUNS: CalibrationRunSummary[] = [];

/** The target's recent calibrations, newest first. A failed reload keeps the last list. */
export function useRecentCalibrations({ workspaceId, scenarioId, enabled, revision, onLoaded }: Options) {
  const target = `${workspaceId}/${scenarioId}`;
  const [history, setHistory] = useState<History | null>(null);
  const [retries, setRetries] = useState(0);
  const notify = useRef(onLoaded);
  useEffect(() => { notify.current = onLoaded; }, [onLoaded]);

  useEffect(() => {
    if (!enabled) return;
    const controller = new AbortController();
    listCalibrationRuns(workspaceId, scenarioId, controller.signal)
      .then(all => {
        if (controller.signal.aborted) return;
        const runs = all.filter(run => run.kind === 'optimize');
        setHistory({ target, runs, error: null });
        notify.current(runs);
      })
      .catch(e => {
        if (controller.signal.aborted) return;
        setHistory(prev => ({ target, runs: prev?.target === target ? prev.runs : NO_RUNS, error: errorText(e) }));
      });
    return () => controller.abort();
  }, [workspaceId, scenarioId, target, enabled, revision, retries]);

  const current = history?.target === target ? history : null;
  const retry = useCallback(() => setRetries(n => n + 1), []);
  return { runs: current?.runs ?? NO_RUNS, error: current?.error ?? null, retry };
}
