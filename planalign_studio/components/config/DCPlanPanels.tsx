import { useState } from 'react';
import type { ReactNode, SyntheticEvent } from 'react';
import { useConfigContext } from './ConfigContext';
import { HireDateSplitPreview } from './HireDateSplitPreview';
import { InputField } from './InputField';
import { calculateMatchCap, ELIGIBILITY_DEFAULTS, ENTRY_DATE_FREQUENCY_OPTIONS } from './constants';
import type { FormData, MatchTier } from './types';

type Config = Record<string, unknown>;
const asConfig = (value: unknown): Config => value !== null && typeof value === 'object' && !Array.isArray(value) ? value as Config : {};
type Contribution = 'Match' | 'Core';

/** Overlay saved metadata for copy only; backend reconciliation remains authoritative. */
export function resolveDisplayConfig(base: Config = {}, overrides: Config = {}): Config {
  const result = { ...base };
  for (const [key, value] of Object.entries(overrides)) {
    result[key] = value && typeof value === 'object' && !Array.isArray(value)
      ? resolveDisplayConfig(asConfig(base[key]), asConfig(value))
      : value;
  }
  return result;
}

/** A failing draft remains editable; the review path reports its actual error. */
export function dcDisplayConfig(workspace: Config, original: Config, buildDraft: (() => Config) | undefined, resolved?: Config | null): Config {
  let draft: Config;
  try {
    draft = buildDraft?.() ?? original;
  } catch {
    draft = original;
  }
  const baseline = {
    employer_match: resolved?.employer_match ?? {},
    employer_core_contribution: resolved?.employer_core_contribution ?? {},
  };
  return resolveDisplayConfig(resolveDisplayConfig(baseline, workspace), draft);
}

export function DCPlanPanel({ id, title, summary, children, enabled = true, control }: {
  id: string; title: string; summary: string; children: ReactNode;
  enabled?: boolean; control?: ReactNode;
}) {
  // Native disclosure handles manual collapse. React updates `open` only when
  // enabled changes, so unrelated form edits preserve the user's choice.
  return (
    <div className="rounded-lg border border-border bg-surface-raised sm:col-span-6">
      {control && <div className="p-4 pb-0">{control}</div>}
    <details id={id} open={enabled}>
      <summary className="cursor-pointer rounded-lg p-4 focus-visible:outline-2 focus-visible:outline-brand-green">
        <span className="font-semibold text-ink">{title}</span>
        <span className="mt-1 block text-xs font-normal text-ink-muted break-words">{summary}</span>
      </summary>
      <div className="grid grid-cols-1 gap-y-6 gap-x-4 p-4 pt-0 sm:grid-cols-6 min-w-0">{children}</div>
    </details>
    </div>
  );
}

function waiverSummary(form: FormData, kind: Contribution, config: Config): string {
  const eligibility = asConfig(asConfig(config[kind === 'Match' ? 'employer_match' : 'employer_core_contribution']).eligibility);
  const dcPlan = asConfig(config.dc_plan);
  const explicitWaiver = dcPlan[`${kind.toLowerCase()}_allow_new_hires`];
  const hasUITenure = dcPlan[`${kind.toLowerCase()}_min_tenure_years`] != null;
  const waiver = explicitWaiver ?? (hasUITenure ? Number(form[`dc${kind}MinTenureYears`]) === 0 : eligibility.allow_new_hires);
  if (waiver == null) return `derived from service requirement (${Number(form[`dc${kind}MinTenureYears`]) === 0 ? 'allowed' : 'not allowed'})`;
  return `${waiver ? 'allowed' : 'not allowed'} by ${explicitWaiver != null ? 'an explicit saved override' : hasUITenure ? 'the Studio service requirement' : 'inherited configuration'}`;
}

function usesLegacyMatchPolicy(kind: Contribution, config: Config): boolean {
  return kind === 'Match' && asConfig(config.employer_match).apply_eligibility === false &&
    !Object.keys(asConfig(config.dc_plan)).some(key => /^match_(min_|require_|allow_)/.test(key));
}

function isAfterLastSimulatedYear(date: string, endYear: number): boolean {
  return /^\d{4}-\d{2}-\d{2}$/.test(date)
    && String(endYear).trim() !== ''
    && Number.isFinite(Number(endYear))
    && Number(date.slice(0, 4)) > Number(endYear);
}

const ENTRY_DATE_LABELS: Record<string, string> = {
  immediate: 'immediate',
  monthly: 'monthly',
  quarterly: 'quarterly',
  semi_annual: 'semi-annual (Jan 1 / Jul 1)',
  annual: 'Jan 1 (first day of plan year)',
};

export function eligibilitySummary(form: FormData, kind: Contribution, config: Config = {}): string {
  const prefix = `dc${kind}` as const;
  const hiredOnOrAfter = form[`${prefix}HiredOnOrAfter`];
  const hireDate = hiredOnOrAfter ? `hired on or after ${hiredOnOrAfter}; ` : '';
  const entryParts: string[] = [];
  if (Number(form[`${prefix}WaitingPeriodMonths`]) > 0) entryParts.push(`${form[`${prefix}WaitingPeriodMonths`]} months service`);
  if (Number(form[`${prefix}EntryHoursThreshold`]) > 0) entryParts.push(`${form[`${prefix}EntryHoursThreshold`]} entry hours (${form[`${prefix}EntryHoursPeriod`]})`);
  if (form[`${prefix}MinimumAge`].trim() !== '') entryParts.push(`age ${form[`${prefix}MinimumAge`]}`);
  if (form[`${prefix}EntryDateFrequency`] !== 'immediate') entryParts.push(`entry ${ENTRY_DATE_LABELS[form[`${prefix}EntryDateFrequency`]] ?? form[`${prefix}EntryDateFrequency`]}`);
  const entrySummary = entryParts.length > 0 ? `Initial entry: ${entryParts.join(', ')}; ` : '';
  if (usesLegacyMatchPolicy(kind, config)) {
    return `${hireDate}${entrySummary}${ELIGIBILITY_DEFAULTS.Match.minimum_tenure_years} years service; ${ELIGIBILITY_DEFAULTS.Match.minimum_hours_annual} annual hours; year-end employment requirement on; ` +
      'terminated hire-year exception excluded; terminated experienced-employee exception excluded; ' +
      'new-hire service waiver not applicable (no service requirement).';
  }
  return `${hireDate}${entrySummary}${form[`${prefix}MinTenureYears`]} years service; ${form[`${prefix}MinHoursAnnual`]} annual hours; ` +
    `year-end employment requirement ${form[`${prefix}RequireYearEndActive`] ? 'on, subject to exceptions' : 'off'}; ` +
    `terminated hire-year exception ${form[`${prefix}AllowTerminatedNewHires`] ? 'allowed' : 'excluded'}; ` +
    `terminated experienced-employee exception ${form[`${prefix}AllowExperiencedTerminations`] ? 'allowed' : 'excluded'}; ` +
    `new-hire service waiver ${waiverSummary(form, kind, config)}.`;
}

export function EmployerEligibilityEditor({ kind, config }: { kind: Contribution; config: Config }) {
  const { formData, inputProps, handleChange } = useConfigContext();
  const prefix = `dc${kind}` as const;
  const requireActive = formData[`${prefix}RequireYearEndActive`];
  const allowHireYear = formData[`${prefix}AllowTerminatedNewHires`];
  const allowExperienced = formData[`${prefix}AllowExperiencedTerminations`];
  const custom = requireActive ? allowHireYear || allowExperienced : !allowHireYear || !allowExperienced;
  const legacySimpleMatch = usesLegacyMatchPolicy(kind, config);
  const hireDateName = `${prefix}HiredOnOrAfter` as const;
  const hireDateId = `dcplan-${kind.toLowerCase()}-hired-on-or-after`;
  const hiredOnOrAfter = formData[hireDateName];
  const benefitLabel = kind === 'Core' ? 'core contribution' : 'employer match';
  const lateHireDate = isAfterLastSimulatedYear(hiredOnOrAfter, formData.endYear);
  // A half-typed date reports an empty value, which would otherwise save as "no limit" unnoticed.
  // Only an empty value can be incomplete, so a date loaded from outside the field clears the warning.
  const [badHireDateInput, setIncompleteHireDate] = useState(false);
  const incompleteHireDate = badHireDateInput && !hiredOnOrAfter;
  const trackIncomplete = (event: SyntheticEvent<HTMLInputElement>) => setIncompleteHireDate(event.currentTarget.validity.badInput);
  const flags = [
    ['RequireYearEndActive', 'Require active employment at year-end'],
    ['AllowTerminatedNewHires', 'Allow terminated hire-year employees'],
    ['AllowExperiencedTerminations', 'Allow terminated experienced employees'],
  ] as const;
  return <>
    <div className="sm:col-span-6 text-xs text-ink-muted space-y-1">
      <h4 className="text-sm font-semibold text-ink">{kind} eligibility</h4>
      <p>{eligibilitySummary(formData, kind, config)}</p>
      {custom && <p>Custom {legacySimpleMatch ? 'saved detailed ' : ''}policy combination. Each setting is preserved independently.</p>}
      <p>These requirements apply to the employer {kind.toLowerCase()} contribution. No separate eligibility switch is needed. Zero service or hours means no minimum for that requirement.</p>
      {legacySimpleMatch && <details><summary className="cursor-pointer">Previously saved eligibility settings</summary><p>Older detailed settings are retained in the configuration but are not in effect. The controls show the current requirements; editing them saves the complete displayed policy.</p></details>}
      <p>Global Studio settings shown. {config.plan_design_parameters
        ? 'Per-design overrides are configured; each assigned design may resolve different eligibility rules.'
        : 'Inherited eligibility is shown from the loaded configuration; backend reconciliation remains authoritative.'}</p>
    </div>
    <div className="sm:col-span-6 border-t border-border pt-3">
      <h5 className="text-xs font-semibold uppercase tracking-wide text-ink-muted">Initial entry gate</h5>
      <p className="mt-0.5 text-xs text-ink-muted">Optional service, hours, age, and plan entry date required before receiving {benefitLabel}.</p>
    </div>
    <div className="sm:col-span-3">
      <label htmlFor={`dcplan-${kind.toLowerCase()}-entry-date`} className="block text-sm font-medium text-ink-muted">{kind} entry date</label>
      <select
        id={`dcplan-${kind.toLowerCase()}-entry-date`}
        name={`${prefix}EntryDateFrequency`}
        value={formData[`${prefix}EntryDateFrequency`]}
        onChange={handleChange}
        className="mt-1 block w-full pl-3 pr-10 py-2 text-base border-border-strong focus:outline-none focus:ring-brand-green focus:border-brand-green sm:text-sm rounded-md border shadow-sm"
      >
        {ENTRY_DATE_FREQUENCY_OPTIONS.map(opt => <option key={opt.value} value={opt.value}>{opt.label}</option>)}
      </select>
      <p className="mt-1 text-xs text-ink-muted">Coincident with or next following satisfaction of initial entry rules.</p>
    </div>
    <InputField label={`${kind} initial waiting period`} {...inputProps(`${prefix}WaitingPeriodMonths`)} type="number" suffix="Months" helper="Sub-year or multi-month service wait prior to entry (0 = none)." min={0} max={120} />
    <InputField label={`${kind} entry hours threshold`} {...inputProps(`${prefix}EntryHoursThreshold`)} type="number" suffix="Hours" helper="Hours required to qualify for initial entry (e.g. 600; 0 = none)." min={0} max={3120} />
    <div className="sm:col-span-3">
      <label htmlFor={`dcplan-${kind.toLowerCase()}-entry-hours-period`} className="block text-sm font-medium text-ink-muted">{kind} entry hours basis</label>
      <select
        id={`dcplan-${kind.toLowerCase()}-entry-hours-period`}
        name={`${prefix}EntryHoursPeriod`}
        value={formData[`${prefix}EntryHoursPeriod`]}
        onChange={handleChange}
        disabled={Number(formData[`${prefix}EntryHoursThreshold`]) <= 0}
        className="mt-1 block w-full pl-3 pr-10 py-2 text-base border-border-strong focus:outline-none focus:ring-brand-green focus:border-brand-green sm:text-sm rounded-md border shadow-sm disabled:opacity-50"
      >
        <option value="annual">12-month period (standard ERISA)</option>
        <option value="cumulative">Cumulative across years</option>
      </select>
      <p className="mt-1 text-xs text-ink-muted">Annual excludes employees whose schedule cannot reach the threshold in 12 months.</p>
    </div>
    <InputField label={`${kind} minimum entry age`} {...inputProps(`${prefix}MinimumAge`)} type="number" step="0.5" integer={false} allowEmpty suffix="Years" helper="Optional minimum age prior to entry (e.g. 20.5). Leave blank for no age gate." min={0} max={65} />
    {((['monthly', 'quarterly', 'semi_annual'] as const).includes(formData[`${prefix}EntryDateFrequency`] as 'monthly' | 'quarterly' | 'semi_annual') ||
      (formData[`${prefix}EntryDateFrequency`] === 'immediate' && (
        Number(formData[`${prefix}WaitingPeriodMonths`]) > 0 ||
        Number(formData[`${prefix}EntryHoursThreshold`]) > 0 ||
        String(formData[`${prefix}MinimumAge`] ?? '').trim() !== ''
      ))) && (
      <div className="sm:col-span-6">
        <label htmlFor={`${prefix}ProrateCompFromEntryDate`} className="flex items-center gap-2 text-sm text-ink-muted">
          <input id={`${prefix}ProrateCompFromEntryDate`} name={`${prefix}ProrateCompFromEntryDate`} type="checkbox" checked={formData[`${prefix}ProrateCompFromEntryDate`]} onChange={handleChange} className="h-4 w-4 shrink-0 text-brand-ink rounded" />
          Prorate eligible compensation from mid-year entry date
        </label>
      </div>
    )}
    <div className="sm:col-span-6 border-t border-border pt-3">
      <h5 className="text-xs font-semibold uppercase tracking-wide text-ink-muted">Annual allocation requirements</h5>
    </div>
    <InputField label={`${kind} minimum service`} {...inputProps(`${prefix}MinTenureYears`)} type="number" suffix="Years" helper="Years of service required, subject to the new-hire waiver above." min={0} />
    <InputField label={`${kind} minimum annual hours`} {...inputProps(`${prefix}MinHoursAnnual`)} type="number" suffix="Hours" helper="Modeled annual hours, prorated for employment periods." min={0} />
    <div className="sm:col-span-3">
      <label htmlFor={hireDateId} className="block text-sm font-medium text-ink-muted">Only for employees hired on or after</label>
      <input
        id={hireDateId}
        type="date"
        name={hireDateName}
        value={hiredOnOrAfter}
        onChange={handleChange}
        onInput={trackIncomplete}
        onBlur={trackIncomplete}
        aria-invalid={incompleteHireDate}
        className="mt-1 block w-full pl-3 pr-3 py-2 text-base border-border-strong focus:outline-none focus:ring-brand-green focus:border-brand-green sm:text-sm rounded-md border shadow-sm"
      />
      <p className="mt-1 text-xs text-ink-muted">
        For employees hired after 2012, enter 2013-01-01. Earlier hires receive no {benefitLabel}. Leave blank for everyone.
      </p>
      {incompleteHireDate && (
        <p role="alert" className="mt-1 text-xs text-warning-ink">
          This date is incomplete, so it will be saved as no limit. Finish the date or clear it.
        </p>
      )}
      {lateHireDate && (
        <p role="note" className="mt-1 text-xs text-warning-ink">
          This date is after the last simulated year ({formData.endYear}), so no one will receive the {benefitLabel}.
        </p>
      )}
    </div>
    <HireDateSplitPreview kind={kind} cutoffDate={hiredOnOrAfter} config={config} />
    <div className="sm:col-span-6 space-y-2">
      {flags.map(([suffix, label]) => {
        const name = `${prefix}${suffix}` as const;
        return <label key={name} htmlFor={name} className="flex items-center gap-2 text-sm text-ink-muted">
          <input id={name} name={name} type="checkbox" checked={formData[name]} onChange={handleChange} className="h-4 w-4 shrink-0 text-brand-ink rounded" />
          {label}
        </label>;
      })}
      <p className="text-xs text-ink-muted">These flags are independent. Allowed exceptions can qualify despite the year-end requirement; excluded termination categories remain excluded even when that requirement is off. Service and hours rules still apply.</p>
    </div>
  </>;
}

const percent = (value: number) => Number(value.toFixed(2));
export function tierSummary(tiers: MatchTier[]): string {
  if (!tiers.length) return 'No tiers configured';
  const threshold = Math.max(0, ...tiers.filter(tier => tier.matchRate > 0).map(tier => tier.deferralMax));
  return `${tiers.map(tier => tier.deferralMin === 0
    ? `${tier.matchRate}% on the first ${tier.deferralMax}%`
    : `${tier.matchRate}% on the next ${tier.deferralMax - tier.deferralMin}% (${tier.deferralMin}–${tier.deferralMax}%)`).join('; ')}. ` +
    `Employee rate for full match: ${threshold}%; maximum employer match: ${percent(calculateMatchCap(tiers) * 100)}% of eligible compensation.`;
}

export function matchSummary(form: FormData, config: Config): string {
  if (!form.dcMatchEnabled) return 'Disabled; saved formula and eligibility settings retained.';
  if (form.dcMatchMode === 'none') return 'No match (off for everyone).';
  let schedule: string;
  switch (form.dcMatchMode) {
    case 'deferral_based': schedule = tierSummary(form.dcMatchTiers); break;
    case 'tenure_graded': schedule = form.dcTenureGradedBands.map(band => `${band.minYears}–${band.maxYears ?? '∞'} service years: ${tierSummary(band.tiers)}`).join(' '); break;
    case 'points_based': schedule = form.dcPointsMatchTiers.map(tier => `${tier.minPoints}–${tier.maxPoints ?? '∞'} points: employee ${tier.maxDeferralPct}% for full match; employer maximum ${percent(tier.maxDeferralPct * tier.matchRate / 100)}% (${tier.matchRate}% match rate)`).join('; '); break;
    default: schedule = `${form.dcMatchMode}; saved service schedule: ${JSON.stringify(asConfig(config.dc_plan).match_graded_schedule ?? asConfig(config.employer_match).graded_schedule ?? asConfig(config.employer_match).service_tiers ?? 'inherited at run time')}`;
  }
  return `${schedule} Global eligibility: ${eligibilitySummary(form, 'Match', config)}${config.plan_design_parameters ? ' Per-design overrides apply; these global rules are not universal.' : ''}`;
}

export function coreSummary(form: FormData, config: Config = {}): string {
  if (!form.dcCoreEnabled) return 'Disabled; saved schedules and eligibility settings retained.';
  if (form.dcCoreStatus === 'none') return 'No core contribution (off for everyone).';
  let schedule: string;
  switch (form.dcCoreStatus) {
    case 'flat': schedule = `${form.dcCoreContributionRate}% of eligible compensation`; break;
    case 'graded_by_service': schedule = form.dcCoreGradedSchedule.map(tier => `${tier.serviceYearsMin}–${tier.serviceYearsMax ?? '∞'} service years: ${tier.rate}%`).join('; '); break;
    case 'points_based': schedule = (form.dcCorePointsMinServiceEnabled ? `${form.dcCorePointsPreServiceRate}% until ${form.dcCorePointsMinServiceYears} years of service, then ` : '')
      + form.dcCorePointsSchedule.map(tier => `${tier.minPoints}–${tier.maxPoints ?? '∞'} points: ${tier.rate}%`).join('; '); break;
    case 'age_banded': schedule = form.dcCoreAgeSchedule.map(tier => `${tier.minAge}–${tier.maxAge ?? '∞'} age: ${tier.rate}%`).join('; '); break;
    default: schedule = `Saved custom mode: ${form.dcCoreStatus}`;
  }
  const integrationLevel = form.dcCoreIntegrationLevelMode === 'ss_wage_base' ? 'Social Security wage base'
    : form.dcCoreIntegrationLevelMode === 'percent_of_ss_wage_base' ? `${form.dcCoreIntegrationLevelValue}% of Social Security wage base`
      : `$${form.dcCoreIntegrationLevelValue} fixed level`;
  return `${schedule}. Integration ${form.dcCoreIntegrationEnabled ? `on (${integrationLevel}, +${form.dcCoreIntegrationDisparityRate}%)` : 'off'}. Global eligibility: ${eligibilitySummary(form, 'Core', config)}${config.plan_design_parameters ? ' Per-design overrides apply; these global rules are not universal.' : ''}`;
}
