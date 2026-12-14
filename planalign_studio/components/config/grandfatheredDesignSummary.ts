// Plain-language descriptions of a grandfathered design for the panel summary and cohort preview.
import { existingFormula, newHireFormula } from './grandfatheredDesign';
import type { DesignFormula, FormData, GrandfatheredDesignForm } from './types';

export interface GrandfatheredCohortRow {
  who: string;
  id: string;
  match: string;
  core: string;
}

const ISO_DATE = /^\d{4}-\d{2}-\d{2}$/;
const validDate = (value: string): string => (ISO_DATE.test(value) ? value : '');

function intervalLabel(boundaries: string[], index: number): string {
  if (index === 0) return `Hired before ${boundaries[0]}`;
  if (index === boundaries.length) return `Hired on or after ${boundaries[index - 1]}`;
  return `Hired ${boundaries[index - 1]} to before ${boundaries[index]}`;
}

const range = (min: number, max: number | null, unit: string) => `${min}–${max ?? '∞'} ${unit}`;

export function matchFormulaSummary(formula: DesignFormula): string {
  switch (formula.dcMatchMode) {
    case 'none': return 'No match';
    case 'deferral_based': return formula.dcMatchTiers.map(tier => tier.deferralMin === 0
      ? `${tier.matchRate}% on the first ${tier.deferralMax}%`
      : `${tier.matchRate}% on the next ${Number((tier.deferralMax - tier.deferralMin).toFixed(2))}%`).join(', ') || 'No tiers';
    case 'graded_by_service': return `By years of service: ${formula.dcTenureMatchTiers.map(tier => `${range(tier.minYears, tier.maxYears, 'years')}: ${tier.matchRate}% match on contributions up to ${tier.maxDeferralPct}%`).join('; ')}`;
    case 'tenure_graded':
    case 'tenure_based': return `By years of service, ${formula.dcTenureGradedBands.length} bands`;
    case 'points_based': return `By age + service points: ${formula.dcPointsMatchTiers.map(tier => `${range(tier.minPoints, tier.maxPoints, 'points')}: ${tier.matchRate}% match on contributions up to ${tier.maxDeferralPct}%`).join('; ')}`;
    default: return `Saved custom mode: ${formula.dcMatchMode}`;
  }
}

export function coreFormulaSummary(formula: DesignFormula): string {
  if (formula.dcCoreStatus === 'none') return 'No core contribution';
  const integration = formula.dcCoreIntegrationEnabled ? `, plus ${formula.dcCoreIntegrationDisparityRate}% above the integration level` : '';
  switch (formula.dcCoreStatus) {
    case 'flat': return `${formula.dcCoreContributionRate}% of pay${integration}`;
    case 'graded_by_service': return `By years of service: ${formula.dcCoreGradedSchedule.map(tier => `${range(tier.serviceYearsMin, tier.serviceYearsMax, 'years')}: ${tier.rate}%`).join('; ')}${integration}`;
    case 'age_banded': return `By age: ${formula.dcCoreAgeSchedule.map(tier => `ages ${tier.minAge}–${tier.maxAge ?? '∞'}: ${tier.rate}%`).join('; ')}${integration}`;
    case 'points_based': return `By age + service points: ${formula.dcCorePointsSchedule.map(tier => `${range(tier.minPoints, tier.maxPoints, 'points')}: ${tier.rate}%`).join('; ')}${integration}`;
    default: return `Saved custom mode: ${formula.dcCoreStatus}`;
  }
}

const changes = (design: GrandfatheredDesignForm): string =>
  [(design.changeMatch || design.existingNoMatch) && 'match', (design.changeCore || design.existingNoCore) && 'core contribution']
    .filter(Boolean).join(' and ');

interface Benefit {
  enabled: boolean;
  runWideNone: boolean;
  runWideOff: string;
  limit: string;
  changed: boolean;
  existingNone: boolean;
  none: string;
  designNone: string;
  isNone: (formula: DesignFormula) => boolean;
  summary: (formula: DesignFormula) => string;
}

function benefitCell(benefit: Benefit, formula: DesignFormula, start: string | null, isNewHire: boolean): string {
  if (benefit.runWideNone) return benefit.runWideOff;
  if (!benefit.enabled) return 'Off';
  if (benefit.limit && (start === null || start < benefit.limit)) return benefit.none;
  if (benefit.isNone(formula)) return benefit.designNone;
  if (isNewHire && !benefit.changed && !benefit.existingNone && !benefit.limit) return 'Same as existing employees';
  return benefit.summary(formula);
}

// The new-hire design before its cutoff is entered: where it falls among the hire-date limits is not known yet.
function pendingCell(benefit: Benefit, newHire: DesignFormula): string {
  if (benefit.runWideNone) return benefit.runWideOff;
  if (benefit.enabled && benefit.isNone(newHire)) return benefit.designNone;
  const text = benefitCell({ ...benefit, limit: '' }, newHire, null, true);
  return benefit.enabled && benefit.limit ? `${text}, if hired on or after ${benefit.limit}` : text;
}

export function grandfatheredCohortRows(
  form: FormData,
  design: GrandfatheredDesignForm,
): GrandfatheredCohortRow[] {
  const existing = existingFormula(form, design);
  const newHire = newHireFormula(form, design);
  const cutoff = validDate(design.cutoff);
  const matchRunWideNone = form.dcMatchMode === 'none';
  const coreRunWideNone = form.dcCoreStatus === 'none';
  const match: Benefit = {
    enabled: form.dcMatchEnabled,
    runWideNone: matchRunWideNone,
    runWideOff: 'No match (off for everyone)',
    limit: form.dcMatchEnabled && !matchRunWideNone ? validDate(form.dcMatchHiredOnOrAfter) : '',
    changed: design.changeMatch,
    existingNone: design.existingNoMatch,
    none: 'No employer match',
    designNone: 'No match',
    isNone: formula => formula.dcMatchMode === 'none',
    summary: matchFormulaSummary,
  };
  const core: Benefit = {
    enabled: form.dcCoreEnabled,
    runWideNone: coreRunWideNone,
    runWideOff: 'No core contribution (off for everyone)',
    limit: form.dcCoreEnabled && !coreRunWideNone ? validDate(form.dcCoreHiredOnOrAfter) : '',
    changed: design.changeCore,
    existingNone: design.existingNoCore,
    none: 'No core contribution',
    designNone: 'No core contribution',
    isNone: formula => formula.dcCoreStatus === 'none',
    summary: coreFormulaSummary,
  };
  const boundaries = [...new Set([cutoff, match.limit, core.limit].filter(Boolean))].sort();

  const rows = Array.from({ length: boundaries.length + 1 }, (_, index) => {
    const start = index > 0 ? boundaries[index - 1] : null;
    const isNewHire = Boolean(cutoff && start !== null && start >= cutoff);
    const formula = isNewHire ? newHire : existing;
    return {
      who: boundaries.length ? intervalLabel(boundaries, index) : 'Hired before the cutoff',
      id: isNewHire ? design.newHireDesignId : design.existingDesignId,
      match: benefitCell(match, formula, start, isNewHire),
      core: benefitCell(core, formula, start, isNewHire),
    };
  });
  if (cutoff) return rows;
  return [...rows, { who: 'Hired on or after the cutoff', id: design.newHireDesignId,
    match: pendingCell(match, newHire), core: pendingCell(core, newHire) }];
}

export function grandfatheredDesignSummary(form: FormData, locked: boolean, ruleOrderWarning: string | null = null): string {
  const design = form.dcGrandfather;
  if (locked) {
    const base = 'Plan designs were set up outside this editor. Studio keeps them unchanged when you save.';
    return ruleOrderWarning ? `${base} Assignment rules are out of order; this run will fail until reordered newest cutoff first.` : base;
  }
  if (!design?.enabled) {
    return design?.savedActive
      ? 'Off. Saving removes the new-hire design; everyone will use the plan on this page.'
      : 'Off. Everyone uses the plan on this page.';
  }
  const different = changes(design);
  return `Employees hired on or after ${design.cutoff || '(no date)'} get “${design.newHireDesignId}”${different ? ` with a different ${different}` : ''}; everyone hired earlier keeps “${design.existingDesignId}”.`;
}
