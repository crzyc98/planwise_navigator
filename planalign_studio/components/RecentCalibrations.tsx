import type { CalibrationRunSummary } from '../services/api';
import { isActiveRun, runApplyLabel, runDate, runStatusLabel, SOLVE_MODE_TITLES } from './calibrationHistory';
import { percentText } from './calibrationScenario';

interface Props {
  runs: CalibrationRunSummary[];
  error: string | null;
  onRetry: () => void;
  /** The run whose result is on screen. */
  shownRunId: string | null;
  /** The run being waited on. */
  followedRunId: string | null;
  busy: boolean;
  /** Reopen a finished run, or wait for one still in progress. */
  onSelect: (run: CalibrationRunSummary) => void;
}

type RowProps = Omit<Props, 'runs' | 'error' | 'onRetry'> & { run: CalibrationRunSummary };

const rate = (value: number | null) => (value === null ? '—' : `${percentText(value * 100)}%`);

function RunAction({ run, shownRunId, followedRunId, busy, onSelect }: RowProps) {
  if (run.run_id === shownRunId) return <span className="font-medium text-ink">Shown above</span>;
  if (run.run_id === followedRunId) return null;
  // Null unless the run finished with a result that can be shown.
  if (!isActiveRun(run) && run.matches_current === null) return null;
  const label = isActiveRun(run) ? 'Follow progress' : 'Show result';
  return (
    <button type="button" disabled={busy} onClick={() => onSelect(run)}
      aria-label={`${label}, calibration from ${runDate(run.created_at)}`}
      className="font-medium text-brand-ink underline hover:text-brand-ink-strong disabled:opacity-50">
      {label}
    </button>
  );
}

function RunRow({ run, ...selection }: RowProps) {
  const shown = run.run_id === selection.shownRunId;
  return (
    <tr aria-current={shown || undefined}
      className={`border-t border-border align-top ${shown ? 'bg-success-surface' : ''}`}>
      <td className="py-1.5 pr-3 whitespace-nowrap">{runDate(run.created_at)}</td>
      <td className="py-1.5 pr-3">
        {runStatusLabel(run)}
        {run.status === 'failed' && run.error && (
          <span className="block max-w-xs truncate text-danger-ink" title={run.error}>{run.error}</span>
        )}
      </td>
      <td className="py-1.5 pr-3">{run.search_mode ? SOLVE_MODE_TITLES[run.search_mode] : '—'}</td>
      <td className="py-1.5 pr-3 text-right tabular-nums">{rate(run.target_workforce_growth)}</td>
      <td className="py-1.5 pr-3 text-right tabular-nums">{rate(run.target_comp_growth)}</td>
      <td className="py-1.5 pr-3 text-right tabular-nums">
        {run.max_abs_error_pct === null ? '—' : `${run.max_abs_error_pct.toFixed(2)}pp`}
      </td>
      <td className="py-1.5 pr-3">{runApplyLabel(run) ?? '—'}</td>
      <td className="py-1.5 text-right whitespace-nowrap"><RunAction run={run} {...selection} /></td>
    </tr>
  );
}

/** Calibrations the server still has for this scenario, so a reload doesn't lose them. */
export function RecentCalibrations({ runs, error, onRetry, ...selection }: Props) {
  if (runs.length === 0 && !error) return null;
  return (
    <section aria-labelledby="recent-calibrations" className="bg-surface-raised rounded-lg shadow p-6 space-y-3">
      <h2 id="recent-calibrations" className="text-base font-semibold text-ink">Recent calibrations</h2>
      {error && (
        <p role="status" className="text-xs text-warning-ink">
          Could not load recent calibrations: {error}{' '}
          <button type="button" onClick={onRetry} className="font-medium underline">Try again</button>
        </p>
      )}
      {runs.length > 0 && (
        <div className="max-h-80 overflow-auto">
          <table className="w-full text-xs text-ink-muted">
            <thead>
              <tr className="text-left">
                <th scope="col" className="py-1 pr-3 font-medium">Started</th>
                <th scope="col" className="py-1 pr-3 font-medium">Status</th>
                <th scope="col" className="py-1 pr-3 font-medium">Solved for</th>
                <th scope="col" className="py-1 pr-3 text-right font-medium">Employee growth</th>
                <th scope="col" className="py-1 pr-3 text-right font-medium">Pay growth</th>
                <th scope="col" className="py-1 pr-3 text-right font-medium">Worst annual error</th>
                <th scope="col" className="py-1 pr-3 font-medium">Apply</th>
                <th scope="col" className="py-1"><span className="sr-only">Action</span></th>
              </tr>
            </thead>
            <tbody>
              {runs.map(run => <RunRow key={run.run_id} run={run} {...selection} />)}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}
