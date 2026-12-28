import type { AutoCalibrationSettings, CalibrationRunSummary } from '../services/api';
import { MAX_NEW_HIRE_SCALE } from './config/constants';
import { ratePercent, type SearchLimits, type SolveMode } from './calibrationScenario';

/** Names for what calibration solves for, shared by the picker and the recent list. */
export const SOLVE_MODE_TITLES: Record<SolveMode, string> = {
  horizon: 'Raises and hire pay together',
  new_hire_scale: 'New-hire salary ranges',
  levers: 'COLA & merit',
};

export const isActiveRun = (run: CalibrationRunSummary): boolean =>
  run.status === 'queued' || run.status === 'running';

export const runDate = (iso: string): string =>
  new Date(iso).toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' });

const STATUS_LABELS: Record<CalibrationRunSummary['status'], string> = {
  queued: 'In progress',
  running: 'In progress',
  completed: 'Finished',
  failed: 'Failed',
  cancelled: 'Cancelled',
};

const OUTCOME_LABELS: Record<NonNullable<CalibrationRunSummary['outcome_status']>, string> = {
  converged: 'Met the target',
  best_achievable: 'Closest possible',
  not_converged: 'Missed the target',
  infeasible: 'Target out of reach',
};

export const runStatusLabel = (run: CalibrationRunSummary): string =>
  (run.status === 'completed' && run.outcome_status && OUTCOME_LABELS[run.outcome_status]) || STATUS_LABELS[run.status];

/** Whether a finished run can still be applied. Applying changes the settings, so check that first. */
export function runApplyLabel(run: CalibrationRunSummary): string | null {
  if (run.applied_at) return `Applied ${runDate(run.applied_at)}`;
  if (run.status !== 'completed' || run.matches_current === null) return null;
  return run.matches_current ? 'Can be applied' : 'Settings or census changed since';
}

/** Why Apply would be refused for the shown run, or null if nothing is known against it. */
export function applyBlockedReason(run: CalibrationRunSummary | undefined): string | null {
  if (run?.matches_current !== false) return null;
  if (run.applied_at) {
    return `Already applied on ${runDate(run.applied_at)}. To apply something new, calibrate again.`;
  }
  return "The settings, census or years changed since this calibration, so it can't be applied. Rerun it to get a result you can apply.";
}

/** The limits a saved search ran under, so limit notes describe that run and not today's controls. */
export const savedSearchLimits = (settings: AutoCalibrationSettings): SearchLimits => ({
  scaleMax: settings.scale_max ?? MAX_NEW_HIRE_SCALE,
  salaryGrowthMaxPct: ratePercent(settings.salary_growth_max ?? 0.08),
});
