// Plain-language summaries for multi-design (grandfathered) plan configurations,
// shared across Cost Comparison, PlanDesignModal, and EffectiveConfigReview.
// Mirrors planalign_api/services/report_design.py and planalign_orchestrator/config/plan_design.py.

import { contributionOff } from './planDesignLimits';

type RecordMap = Record<string, unknown>;

export interface AssignedCohort {
  id: string;
  who: string;
}

export interface AssignedDesignDescription {
  id: string;
  who: string;
  match: string;
  core: string;
  matchIsNone: boolean;
  coreIsNone: boolean;
}

const asRecord = (value: unknown): RecordMap | null =>
  value !== null && typeof value === 'object' && !Array.isArray(value) ? (value as RecordMap) : null;

const asRows = (value: unknown): RecordMap[] =>
  Array.isArray(value) ? value.map(asRecord).filter((row): row is RecordMap => row !== null) : [];

const asNum = (value: unknown): number | null =>
  typeof value === 'number' && Number.isFinite(value) ? value : null;

const nonEmpty = (value: unknown): string | null =>
  typeof value === 'string' && value.trim().length > 0 ? value.trim() : null;

const pct = (fraction: number): string => `${Number((fraction * 100).toFixed(2))}%`;
const pctPoints = (percent: number): string => `${Number(percent.toFixed(2))}%`;
const plural = (count: number, unit: string): string => `${count} ${count === 1 ? unit : `${unit}s`}`;
const bandRange = (low: unknown, high: unknown, unit: string): string =>
  high == null ? `${String(low)}+ ${unit}` : `${String(low)}–${String(high)} ${unit}`;

function cohortsFromRules(
  defaultId: string,
  rules: Array<{ cutoff: string; id: string }>,
): AssignedCohort[] {
  const descending = rules.every((rule, index) => index === 0 || rule.cutoff < rules[index - 1].cutoff);
  if (descending) {
    const cohorts: AssignedCohort[] = [
      { id: defaultId, who: `Hired before ${rules[rules.length - 1].cutoff}` },
    ];
    for (let index = rules.length - 1; index >= 1; index -= 1) {
      cohorts.push({ id: rules[index].id, who: `Hired ${rules[index].cutoff} to before ${rules[index - 1].cutoff}` });
    }
    cohorts.push({ id: rules[0].id, who: `Hired on or after ${rules[0].cutoff}` });
    return cohorts;
  }

  let earliest: string | null = null;
  const cohorts: AssignedCohort[] = [];
  for (const rule of rules) {
    if (earliest === null) {
      cohorts.push({ id: rule.id, who: `Hired on or after ${rule.cutoff}` });
      earliest = rule.cutoff;
    } else if (rule.cutoff < earliest) {
      cohorts.push({ id: rule.id, who: `Hired ${rule.cutoff} to before ${earliest}` });
      earliest = rule.cutoff;
    } else {
      cohorts.push({ id: rule.id, who: `Hired on or after ${rule.cutoff} (shadowed by earlier rule)` });
    }
  }
  cohorts.push({ id: defaultId, who: `Hired before ${earliest}` });
  return cohorts;
}

/** Extract hire-date cohorts when a config defines assignment rules with more than one design. */
export function extractAssignedCohorts(config: RecordMap | null | undefined): AssignedCohort[] | null {
  const assignment = asRecord(config?.plan_design_assignment);
  const defaultId = nonEmpty(assignment?.default_plan_design_id);
  const rawRules = Array.isArray(assignment?.rules) ? assignment.rules : [];
  if (!defaultId || rawRules.length === 0) return null;

  const rules: Array<{ cutoff: string; id: string }> = [];
  for (const item of rawRules) {
    const rule = asRecord(item);
    const cutoff = nonEmpty(rule?.cutoff);
    const id = nonEmpty(rule?.plan_design_id);
    if (cutoff && id) rules.push({ cutoff, id });
  }
  if (rules.length === 0 || new Set([defaultId, ...rules.map(rule => rule.id)]).size <= 1) return null;
  return cohortsFromRules(defaultId, rules);
}

function inheritedMatchFamily(config: RecordMap | null | undefined): string {
  const section = asRecord(config?.employer_match);
  const raw = nonEmpty(section?.employer_match_status);
  if (!raw || raw === 'none') return 'deferral_based';
  return raw === 'tenure_based' ? 'tenure_graded' : raw;
}

function inheritedCoreFamily(config: RecordMap | null | undefined): string {
  const dc = asRecord(config?.dc_plan);
  const section = asRecord(config?.employer_core_contribution);
  const raw = dc && 'core_integration_enabled' in dc
    ? nonEmpty(dc.core_status)
    : nonEmpty(section?.status);
  return !raw || raw === 'none' ? 'flat' : raw;
}

function formatDeferralTiers(tiers: RecordMap[]): string | null {
  if (tiers.length === 0) return null;
  const parts: string[] = [];
  for (let index = 0; index < tiers.length; index += 1) {
    const low = asNum(tiers[index].employee_min);
    const high = asNum(tiers[index].employee_max);
    const rate = asNum(tiers[index].match_rate);
    if (low === null || high === null || rate === null) return null;
    const word = index === 0 ? 'the first' : 'the next';
    parts.push(`${pct(rate)} of ${word} ${pct(high - low)}`);
  }
  return `${parts.join(', then ')} deferred`;
}

function formatServiceMatchBands(bands: RecordMap[], unit: string): string | null {
  if (bands.length === 0) return null;
  const parts: string[] = [];
  for (const band of bands) {
    const rate = asNum(band.match_rate);
    const maxDef = asNum(band.max_deferral_pct);
    if (rate === null || maxDef === null || band.min_value == null) return null;
    parts.push(`${bandRange(band.min_value, band.max_value, unit)}: ${pct(rate)} of up to ${pct(maxDef)} deferred`);
  }
  return parts.join('; ');
}

/** Describe one design's `match` block from `plan_design_parameters` in plain language. */
export function formatDesignMatch(value: unknown, fallbackFamily = 'deferral_based'): string {
  const match = asRecord(value);
  if (!match) return 'Not recorded';
  const rawFamily = nonEmpty(match.family) ?? fallbackFamily;
  const family = rawFamily === 'tenure_based' ? 'tenure_graded' : rawFamily;
  if (family === 'none') return 'No match';

  if (family === 'deferral_based') {
    const tiers = asRows(match.tiers);
    const text = formatDeferralTiers(tiers);
    if (!text) return 'Not recorded';
    const cap = asNum(match.cap_percent);
    if (cap === null) return text;
    const total = tiers.reduce((sum, tier) =>
      sum + (asNum(tier.match_rate) ?? 0) * ((asNum(tier.employee_max) ?? 0) - (asNum(tier.employee_min) ?? 0)), 0);
    return `${text} (up to ${pct(Math.min(total, cap))} of pay)`;
  }
  if (family === 'graded_by_service') {
    const text = formatServiceMatchBands(asRows(match.graded_schedule), 'years');
    return text ? `By years of service: ${text}` : 'Not recorded';
  }
  if (family === 'points_based') {
    const text = formatServiceMatchBands(asRows(match.points_tiers), 'points');
    return text ? `By points (age plus years of service): ${text}` : 'Not recorded';
  }
  if (family === 'tenure_graded') {
    const bands = asRows(match.tenure_graded_bands);
    if (bands.length === 0) return 'Not recorded';
    const parts: string[] = [];
    for (const band of bands) {
      const tiers = formatDeferralTiers(asRows(band.tiers));
      if (!tiers || band.min_years == null) return 'Not recorded';
      parts.push(`${bandRange(band.min_years, band.max_years, 'years')}: ${tiers}`);
    }
    return `By years of service: ${parts.join('; ')}`;
  }
  return `${family.replaceAll('_', ' ')} match`;
}

function formatDesignIntegration(core: RecordMap): string {
  if (core.integration_enabled !== true) return '';
  const mode = nonEmpty(core.integration_level_mode);
  const value = asNum(core.integration_level_value);
  let level = 'the Social Security wage base';
  if (mode === 'percent_of_ss_wage_base') {
    level = value === null ? 'an unrecorded integration level' : `${pctPoints(value)} of the Social Security wage base`;
  } else if (mode === 'fixed_dollar' || mode === 'explicit') {
    level = value === null ? 'an unrecorded integration level' : `$${value.toLocaleString()}`;
  }
  const disparity = asNum(core.integration_disparity_rate);
  return disparity === null
    ? `, plus an extra contribution above ${level}`
    : `, plus ${pct(disparity)} of pay above ${level}`;
}

function formatCoreSchedule(
  bands: RecordMap[],
  lowKey: string,
  highKey: string,
  unit: string,
  rateIsFraction: boolean,
): string | null {
  if (bands.length === 0) return null;
  const parts: string[] = [];
  for (const band of bands) {
    const rate = asNum(band.rate);
    if (rate === null || band[lowKey] == null) return null;
    const formatted = rateIsFraction ? pct(rate) : pctPoints(rate);
    parts.push(`${formatted} (${bandRange(band[lowKey], band[highKey], unit)})`);
  }
  return parts.join(', ');
}

/** Describe one design's `employer_core` block from `plan_design_parameters` in plain language. */
export function formatDesignCore(value: unknown, fallbackFamily = 'flat'): string {
  const core = asRecord(value);
  if (!core) return 'Not recorded';
  const family = nonEmpty(core.family) ?? fallbackFamily;
  if (family === 'none') return 'No core contribution';

  const integration = formatDesignIntegration(core);
  if (family === 'flat') {
    const rate = asNum(core.contribution_rate);
    return rate === null ? 'Not recorded' : `${pct(rate)} of pay${integration}`;
  }
  if (family === 'graded_by_service') {
    const text = formatCoreSchedule(asRows(core.graded_schedule), 'min_years', 'max_years', 'years', true);
    return text ? `By years of service: ${text}${integration}` : 'Not recorded';
  }
  if (family === 'age_banded') {
    const text = formatCoreSchedule(asRows(core.age_schedule), 'min_age', 'max_age', 'age', false);
    return text ? `By age: ${text}${integration}` : 'Not recorded';
  }
  if (family === 'points_based') {
    const text = formatCoreSchedule(asRows(core.points_schedule), 'min_points', 'max_points', 'points', false);
    if (!text) return 'Not recorded';
    const minYears = asNum(core.points_min_service_years);
    const preRate = asNum(core.points_pre_service_rate);
    const prefix = minYears !== null && preRate !== null
      ? `${pctPoints(preRate)} until ${plural(minYears, 'year')} of service, then `
      : '';
    return `By points (age plus years of service): ${prefix}${text}${integration}`;
  }
  return `${family.replaceAll('_', ' ')} core${integration}`;
}

/**
 * Describe every assigned design for a multi-design (grandfathered) config.
 * Returns null for single-design configs so existing display paths stay unchanged.
 */
export function describeAssignedDesigns(config: RecordMap | null | undefined): AssignedDesignDescription[] | null {
  const cohorts = extractAssignedCohorts(config);
  if (!cohorts || !config) return null;

  const parameters = asRecord(config.plan_design_parameters);
  const matchOff = contributionOff(config, 'match');
  const coreOff = contributionOff(config, 'core');
  const defaultMatchFamily = inheritedMatchFamily(config);
  const defaultCoreFamily = inheritedCoreFamily(config);

  return cohorts.map(cohort => {
    const design = asRecord(parameters?.[cohort.id]);
    const matchBlock = asRecord(design?.match);
    const coreBlock = asRecord(design?.employer_core);
    const matchIsNone = matchOff || matchBlock?.family === 'none';
    const coreIsNone = coreOff || coreBlock?.family === 'none';
    const match = matchOff
      ? 'No match (off for everyone)'
      : matchBlock ? formatDesignMatch(matchBlock, defaultMatchFamily) : 'Uses plan-wide match';
    const core = coreOff
      ? 'No core contribution (off for everyone)'
      : coreBlock ? formatDesignCore(coreBlock, defaultCoreFamily) : 'Uses plan-wide core contribution';
    return { id: cohort.id, who: cohort.who, match, core, matchIsNone, coreIsNone };
  });
}
