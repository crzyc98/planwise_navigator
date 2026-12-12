import React from 'react';
import { TimelineYearData } from '../../services/api';

const money = (value: number | null) => value == null ? '—' : value.toLocaleString(undefined, { style: 'currency', currency: 'USD' });
const percent = (value: number | null) => value == null ? '—' : `${(value * 100).toFixed(1)}%`;

const ELIGIBILITY_REASON_LABELS: Record<string, string> = {
  design_excluded: 'Plan design has no contribution',
  hired_before_cutoff: 'Hired before cutoff',
  missing_hire_date: 'Missing hire date',
  insufficient_hours: 'Under hours requirement',
  insufficient_tenure: 'Under service requirement',
  inactive_eoy: 'Not active at year end',
  backward_compatibility_simple_rule: 'Not active at year end or under 1,000 hours',
};

export function formatEligibilityReason(reason: string | null | undefined): string | null {
  if (!reason || reason === 'eligible') return null;
  if (ELIGIBILITY_REASON_LABELS[reason]) return ELIGIBILITY_REASON_LABELS[reason];
  const plain = reason.replaceAll('_', ' ');
  return plain.replace(/^./, letter => letter.toUpperCase());
}

export function formatEmployerEligibility(
  eligible: boolean | null | undefined,
  reason: string | null | undefined,
): string | null {
  // Shown only for an excluded employee, so years where nothing is withheld read as before.
  if (eligible !== false) return null;
  const label = formatEligibilityReason(reason);
  return label ? `Not eligible (${label})` : 'Not eligible';
}

export default function TimelineYear({ year }: Readonly<{ year: TimelineYearData }>) {
  const state = year.state;
  const matchEligibility = state
    ? formatEmployerEligibility(state.eligible_for_match, state.match_eligibility_reason)
    : null;
  const coreEligibility = state
    ? formatEmployerEligibility(state.eligible_for_core, state.core_eligibility_reason)
    : null;
  return (
    <section className="grid gap-4 rounded-xl border border-border bg-surface-raised p-4 lg:grid-cols-[minmax(0,2fr)_minmax(240px,1fr)]">
      <div>
        <h3 className="mb-3 text-lg font-semibold text-ink">{year.simulation_year}</h3>
        {year.events.length === 0 ? (
          <p className="rounded-lg bg-surface-subtle p-3 text-sm text-ink-muted">No events this year</p>
        ) : (
          <ol className="relative ml-2 space-y-4 border-l-2 border-brand-green/30 pl-5">
            {year.events.map((event) => (
              <li key={`${event.source}-${event.event_id}`}>
                <span className="absolute -left-1.5 mt-1.5 h-2.5 w-2.5 rounded-full bg-brand-green" />
                <div className="flex flex-wrap items-center gap-2">
                  <span className="rounded-full bg-success-surface px-2 py-0.5 text-xs font-semibold text-brand-ink">{event.event_type.replaceAll('_', ' ')}</span>
                  <time className="text-xs text-ink-muted">{event.effective_date}</time>
                </div>
                {event.event_details && (
                  <p className="mt-1 break-all text-sm text-ink-muted">{event.event_details}</p>
                )}
                <div className="mt-1 flex flex-wrap gap-x-4 text-xs text-ink-muted">
                  {event.compensation_amount != null && <span>Amount {money(event.compensation_amount)}</span>}
                  {event.previous_compensation != null && <span>Previous {money(event.previous_compensation)}</span>}
                  {event.deferral_rate != null && <span>Deferral {percent(event.deferral_rate)}</span>}
                  {event.prev_deferral_rate != null && <span>Previous deferral {percent(event.prev_deferral_rate)}</span>}
                  {event.level_id != null && <span>Level {event.level_id}</span>}
                </div>
              </li>
            ))}
          </ol>
        )}
      </div>
      <aside className="rounded-lg bg-surface-subtle p-3 text-sm">
        <h4 className="mb-2 font-semibold text-ink">Year-end state</h4>
        {!state ? <p className="text-ink-muted">No snapshot for this year</p> : (
          <dl className="grid grid-cols-2 gap-x-3 gap-y-1 text-xs">
            <dt>Status</dt><dd>{state.employment_status ?? '—'}</dd>
            <dt>Compensation</dt><dd>{money(state.current_compensation)}</dd>
            <dt>Level</dt><dd>{state.level_id ?? '—'}</dd>
            <dt>Age / tenure</dt><dd>{state.current_age ?? '—'} / {state.current_tenure ?? '—'}</dd>
            <dt>Eligibility</dt><dd>{state.eligibility_status ?? '—'}</dd>
            <dt>Enrolled</dt><dd>{state.is_enrolled == null ? '—' : state.is_enrolled ? 'Yes' : 'No'}</dd>
            <dt>Deferral</dt><dd>{percent(state.current_deferral_rate)}</dd>
            <dt>Escalations</dt><dd>{state.total_deferral_escalations ?? '—'}</dd>
            <dt>Employee</dt><dd>{money(state.ytd_contributions)}</dd>
            <dt>Estimated pre-tax</dt><dd>{money(state.pre_tax_contributions)}</dd>
            <dt>Estimated Roth</dt><dd>{money(state.roth_contributions)}</dd>
            <dt>Source policy</dt><dd>{state.contribution_source_policy.replaceAll('_', ' ')}</dd>
            <dt>Assumed Roth share</dt><dd>{percent(state.assumed_roth_fraction)}</dd>
            <dt>Roth catch-up model</dt><dd>{state.mandatory_roth_status.replaceAll('_', ' ')}</dd>
            <dt>Required Roth catch-up</dt><dd>{money(state.mandatory_roth_required)}</dd>
            <dt>Reallocated to Roth</dt><dd>{money(state.mandatory_roth_reallocated)}</dd>
            <dd className="col-span-2 mt-2 text-ink-muted">{state.contribution_source_assumptions}</dd>
            {state.prior_year_wage_basis && <>
              <dt>Prior-year employer wages</dt><dd>{money(state.prior_year_employer_fica_wages)} ({state.prior_year_wage_basis})</dd>
              <dt>Wage evidence</dt><dd className="break-words">{state.source_employer_id}, {state.source_wage_year}: {state.prior_year_wage_provenance}</dd>
            </>}
            {state.mandatory_roth_threshold != null && <>
              <dt>Wage threshold</dt><dd>{money(state.mandatory_roth_threshold)} ({state.mandatory_roth_threshold_basis})</dd>
              <dt>Rule version</dt><dd className="break-words">{state.mandatory_roth_rule_version}</dd>
            </>}
            {matchEligibility && <>
              <dt>Match eligibility</dt><dd>{matchEligibility}</dd>
            </>}
            <dt>Match</dt><dd>{money(state.employer_match_amount)}</dd>
            {coreEligibility && <>
              <dt>Core eligibility</dt><dd>{coreEligibility}</dd>
            </>}
            <dt>Core</dt><dd>{money(state.employer_core_amount)}</dd>
            <dt>IRS limit</dt><dd>{state.irs_limit_reached == null ? '—' : state.irs_limit_reached ? 'Reached' : 'Not reached'}</dd>
          </dl>
        )}
      </aside>
    </section>
  );
}
