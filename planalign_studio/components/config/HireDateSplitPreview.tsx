import { useEffect, useState } from 'react';
import {
  analyzeHireDateSplit,
  type HireDateSplitGroup,
  type HireDateSplitPreview as HireDateSplitData,
} from '../../services/api';
import { useConfigContext } from './ConfigContext';

type Config = Record<string, unknown>;
type Contribution = 'Match' | 'Core';

const ISO_DATE_RE = /^\d{4}-\d{2}-\d{2}$/;
const DEBOUNCE_MS = 300;

const asRecord = (value: unknown): Config =>
  value !== null && typeof value === 'object' && !Array.isArray(value)
    ? (value as Config)
    : {};

export function isValidIsoDate(value: string): boolean {
  if (!ISO_DATE_RE.test(value)) return false;
  const parsed = new Date(`${value}T00:00:00Z`);
  return !Number.isNaN(parsed.getTime()) && parsed.toISOString().slice(0, 10) === value;
}

export function isEnforceContractsEnabled(
  config: Config,
  resolvedEngineVariables?: Config | null,
): boolean {
  const setupValue = asRecord(config.setup).enforce_contracts;
  if (typeof setupValue === 'boolean') return setupValue;
  if (typeof resolvedEngineVariables?.enforce_contracts === 'boolean') {
    return resolvedEngineVariables.enforce_contracts;
  }
  return true;
}

const formatDollars = (value: number): string =>
  `$${Math.round(value).toLocaleString('en-US')}`;

const formatPeople = (count: number): string =>
  `${count.toLocaleString('en-US')} ${count === 1 ? 'person' : 'people'}`;

const formatPayShare = (share: number): string =>
  Number.isFinite(share) ? `${(share * 100).toFixed(1)}%` : '0.0%';

function formatGroup(group: HireDateSplitGroup, hasPay: boolean): string {
  if (!hasPay) return formatPeople(group.headcount);
  return `${formatPeople(group.headcount)} · ${formatDollars(group.pay)} (${formatPayShare(group.pay_share)} of total pay)`;
}

interface PreviewState {
  key: string;
  workspaceId: string;
  censusPath: string;
  data: HireDateSplitData | null;
  error: string;
}

/** Debounced split of the workforce a run starts with on a valid YYYY-MM-DD cutoff. */
export function useHireDateSplitPreview(
  workspaceId: string | undefined,
  censusPath: string,
  cutoffDate: string,
) {
  const validCutoff = isValidIsoDate(cutoffDate) ? cutoffDate : '';
  const key = JSON.stringify([workspaceId ?? '', censusPath, validCutoff]);
  const [state, setState] = useState<PreviewState>({
    key: '',
    workspaceId: '',
    censusPath: '',
    data: null,
    error: '',
  });

  useEffect(() => {
    const [id, path, date] = JSON.parse(key) as [string, string, string];
    if (!id || !path || !date) return;
    let cancelled = false;
    const timer = setTimeout(() => {
      analyzeHireDateSplit(id, path, date)
        .then(data => {
          if (!cancelled) setState({ key, workspaceId: id, censusPath: path, data, error: '' });
        })
        .catch((error: unknown) => {
          if (!cancelled) {
            setState({
              key,
              workspaceId: id,
              censusPath: path,
              data: null,
              error: error instanceof Error ? error.message : String(error),
            });
          }
        });
    }, DEBOUNCE_MS);
    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [key]);

  const sameCensus = state.workspaceId === (workspaceId ?? '') && state.censusPath === censusPath;
  return {
    data: sameCensus ? state.data : null,
    error: sameCensus ? state.error : '',
    pending: Boolean(workspaceId && censusPath && validCutoff) && state.key !== key,
  };
}

function MissingHireDateWarning({
  count,
  benefitLabel,
  enforceContracts,
}: {
  count: number;
  benefitLabel: string;
  enforceContracts: boolean;
}) {
  const verb = count === 1 ? 'has' : 'have';
  const outcome = enforceContracts
    ? `A census with missing hire dates stops the run at staging. With setup.enforce_contracts: false the run goes on and those employees receive no ${benefitLabel}.`
    : `With setup.enforce_contracts: false, the run will not stop at staging and those employees will receive no ${benefitLabel}.`;
  return (
    <p
      role="alert"
      className="mt-2 rounded border border-warning-border bg-warning-surface p-2 text-xs text-warning-ink"
    >
      {formatPeople(count)} on today&apos;s census {verb} no hire date, counting people the run does not start with. {outcome}
    </p>
  );
}

export function HireDateSplitCard({
  preview,
  benefitLabel,
  enforceContracts,
  pending,
}: {
  preview: HireDateSplitData;
  benefitLabel: string;
  enforceContracts: boolean;
  pending: boolean;
}) {
  const hasPay = preview.pay_column !== null;
  const missingCount = preview.census_rows_missing_hire_date;
  return (
    <div
      className="rounded-lg border border-border bg-surface-subtle p-3 text-xs text-ink-muted space-y-1.5"
      aria-label={`Today's census hire-date split for ${benefitLabel}`}
    >
      <p className="font-semibold text-ink">
        Today&apos;s census split
        {pending && <span className="ml-2 font-normal text-ink-subtle">Updating…</span>}
      </p>
      <ul className="space-y-0.5">
        <li>Hired before {preview.cutoff_date}: {formatGroup(preview.hired_before, hasPay)}</li>
        <li>Hired on or after {preview.cutoff_date}: {formatGroup(preview.hired_on_or_after, hasPay)}</li>
        <li>No hire date: {formatGroup(preview.missing_hire_date, hasPay)}</li>
      </ul>
      <p>
        Population: {preview.population} ({preview.total_headcount.toLocaleString('en-US')}).{' '}
        {preview.pay_column
          ? `Pay column: ${preview.pay_column} (${formatDollars(preview.total_pay)} total, including employees with no hire date).`
          : 'The census has no employee_gross_compensation column, so pay is not shown.'}
      </p>
      <p className="text-ink-subtle">
        Split of today&apos;s census, not projected eligibility. Service, hours, turnover, and future hires are not included.
      </p>
      {missingCount > 0 && (
        <MissingHireDateWarning
          count={missingCount}
          benefitLabel={benefitLabel}
          enforceContracts={enforceContracts}
        />
      )}
    </div>
  );
}

export function HireDateSplitPreview({
  kind,
  cutoffDate,
  config,
}: {
  kind: Contribution;
  cutoffDate: string;
  config: Config;
}) {
  const { activeWorkspace, formData, resolvedEngineVariables } = useConfigContext();
  const preview = useHireDateSplitPreview(activeWorkspace?.id, formData.censusDataPath, cutoffDate);

  if (!isValidIsoDate(cutoffDate)) return null;

  const benefitLabel = kind === 'Core' ? 'core contribution' : 'employer match';
  const enforceContracts = isEnforceContractsEnabled(config, resolvedEngineVariables);

  if (!formData.censusDataPath) {
    return (
      <div className="sm:col-span-3 sm:pt-6">
        <p className="rounded-lg border border-border bg-surface-subtle p-3 text-xs text-ink-muted">
          Choose a census in Data Sources to preview how today&apos;s census splits on this date.
        </p>
      </div>
    );
  }

  return (
    <div className="sm:col-span-3 sm:pt-6">
      {preview.data ? (
        <HireDateSplitCard
          preview={preview.data}
          benefitLabel={benefitLabel}
          enforceContracts={enforceContracts}
          pending={preview.pending}
        />
      ) : preview.error && !preview.pending ? (
        <p
          role="alert"
          className="rounded-lg border border-border bg-surface-subtle p-3 text-xs text-danger-ink"
        >
          Couldn&apos;t preview today&apos;s census: {preview.error}
        </p>
      ) : (
        <p
          role="status"
          className="rounded-lg border border-border bg-surface-subtle p-3 text-xs text-ink-muted"
        >
          Checking today&apos;s census…
        </p>
      )}
    </div>
  );
}
