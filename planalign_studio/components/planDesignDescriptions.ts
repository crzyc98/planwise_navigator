// Plain-language summaries for multi-design (grandfathered) and parameterized
// plan configurations, shared across Cost Comparison, PlanDesignModal, and
// EffectiveConfigReview. Mirrors planalign_api/services/report_design.py and
// planalign_orchestrator/config/loader.py.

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

const ISO_DATE = /^\d{4}-\d{2}-\d{2}$/;

const asRecord = (value: unknown): RecordMap | null =>
  value !== null && typeof value === 'object' && !Array.isArray(value) ? (value as RecordMap) : null;

const asRowList = (value: unknown): RecordMap[] | null => {
  if (!Array.isArray(value)) return null;
  const rows: RecordMap[] = [];
  for (const item of value) {
    const record = asRecord(item);
    if (!record) return null;
    rows.push(record);
  }
  return rows;
};

const asNum = (value: unknown): number | null =>
  typeof value === 'number' && Number.isFinite(value) ? value : null;

const asWholeInt = (value: unknown): number | null => {
  const num = asNum(value);
  return num !== null && Number.isInteger(num) ? num : null;
};

const nonEmpty = (value: unknown): string | null =>
  typeof value === 'string' && value.trim().length > 0 ? value.trim() : null;

function isoDate(value: unknown): string | null {
  const text = nonEmpty(value);
  if (!text || !ISO_DATE.test(text)) return null;
  const parsed = new Date(`${text}T00:00:00Z`);
  return !Number.isNaN(parsed.getTime()) && parsed.toISOString().startsWith(text) ? text : null;
}

const pct = (fraction: number): string => `${Number((fraction * 100).toFixed(2))}%`;
const pctPoints = (percent: number): string => `${Number(percent.toFixed(2))}%`;
const plural = (count: number, unit: string): string => `${count} ${count === 1 ? unit : `${unit}s`}`;

function boundText(value: unknown): string | null {
  const num = asNum(value);
  if (num === null) return null;
  return Number.isInteger(num) ? String(num) : String(Number(num.toFixed(6)));
}

function bandRange(low: unknown, high: unknown, unit: string): string | null {
  const lowText = boundText(low);
  if (lowText === null) return null;
  if (high === undefined || high === null) return `${lowText}+ ${unit}`;
  const highText = boundText(high);
  return highText === null ? null : `${lowText}–${highText} ${unit}`;
}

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

/**
 * Extract cohorts when a config selects >1 design OR defines `plan_design_parameters`
 * for its single assigned design. Returns null when there is one design and no
 * `plan_design_parameters`, keeping single-design displays unchanged.
 */
export function extractAssignedCohorts(config: RecordMap | null | undefined): AssignedCohort[] | null {
  const root = asRecord(config);
  if (!root) return null;
  const assignment = asRecord(root.plan_design_assignment);
  const defaultId = nonEmpty(assignment?.default_plan_design_id);
  const rawRules = Array.isArray(assignment?.rules) ? assignment.rules : [];

  const rules: Array<{ cutoff: string; id: string }> = [];
  for (const item of rawRules) {
    const rule = asRecord(item);
    const cutoff = isoDate(rule?.cutoff);
    const id = nonEmpty(rule?.plan_design_id);
    if (cutoff && id) rules.push({ cutoff, id });
  }
  if (defaultId && rules.length > 0 && new Set([defaultId, ...rules.map(rule => rule.id)]).size > 1) {
    return cohortsFromRules(defaultId, rules);
  }

  const hasParams = 'plan_design_parameters' in root && root.plan_design_parameters !== undefined && root.plan_design_parameters !== null;
  if (!hasParams) return null;
  const params = asRecord(root.plan_design_parameters);
  const singleId = defaultId ?? nonEmpty(root.plan_design_id) ?? 'default';
  if (!params || singleId in params || Object.keys(params).length > 0 || defaultId !== null) {
    return [{ id: singleId, who: 'All employees' }];
  }
  return null;
}

function inheritedMatchFamily(config: RecordMap | null | undefined): string {
  const section = asRecord(asRecord(config)?.employer_match);
  const raw = nonEmpty(section?.employer_match_status);
  if (!raw || raw === 'none') return 'deferral_based';
  return raw === 'tenure_based' ? 'tenure_graded' : raw;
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

function formatServiceMatchBands(bands: RecordMap[] | null, unit: string): string | null {
  if (!bands || bands.length === 0) return null;
  const parts: string[] = [];
  for (const band of bands) {
    const rate = asNum(band.match_rate);
    const maxDef = asNum(band.max_deferral_pct);
    const span = bandRange(band.min_value, band.max_value, unit);
    if (rate === null || maxDef === null || span === null) return null;
    parts.push(`${span}: ${pct(rate)} of up to ${pct(maxDef)} deferred`);
  }
  return parts.join('; ');
}

function formatTenureGradedMatch(match: RecordMap): string {
  const bands = asRowList(match.tenure_graded_bands);
  if (!bands || bands.length === 0) return 'Not recorded';
  const parts: string[] = [];
  for (const band of bands) {
    // A band with no tiers loads but the run fails once an eligible employee falls in it,
    // so it is not a formula to state.
    const tierRows = asRowList(band.tiers);
    const tiers = tierRows ? formatDeferralTiers(tierRows) : null;
    const span = bandRange(band.min_years, band.max_years, 'years');
    if (!tiers || span === null) return 'Not recorded';
    parts.push(`${span}: ${tiers}`);
  }
  return `By years of service. ${parts.join('; ')}`;
}

/** Describe one design's `match` block from `plan_design_parameters` in plain language. */
export function formatDesignMatch(value: unknown, configOrFamily?: RecordMap | string | null): string {
  const match = asRecord(value);
  if (!match) return 'Not recorded';
  if (match.family !== undefined && match.family !== null && nonEmpty(match.family) === null) {
    return 'Not recorded';
  }
  const fallback = typeof configOrFamily === 'string'
    ? configOrFamily
    : inheritedMatchFamily(asRecord(configOrFamily));
  const rawFamily = nonEmpty(match.family) ?? fallback;
  const family = rawFamily === 'tenure_based' ? 'tenure_graded' : rawFamily;
  if (family === 'none') return 'No match';

  if (family === 'deferral_based') {
    const tiers = asRowList(match.tiers);
    const text = tiers ? formatDeferralTiers(tiers) : null;
    if (!text || !tiers) return 'Not recorded';
    const rawCap = match.cap_percent;
    const cap = asNum(rawCap);
    if (rawCap !== undefined && rawCap !== null && rawCap !== '' && cap === null) return 'Not recorded';
    if (cap === null) return text;
    const total = tiers.reduce((sum, tier) =>
      sum + (asNum(tier.match_rate) ?? 0) * ((asNum(tier.employee_max) ?? 0) - (asNum(tier.employee_min) ?? 0)), 0);
    return `${text} (up to ${pct(Math.min(total, cap))} of pay)`;
  }
  if (family === 'graded_by_service') {
    const text = formatServiceMatchBands(asRowList(match.graded_schedule), 'years');
    return text ? `By years of service. ${text}` : 'Not recorded';
  }
  if (family === 'points_based') {
    const text = formatServiceMatchBands(asRowList(match.points_tiers), 'points');
    return text ? `By points (age plus years of service). ${text}` : 'Not recorded';
  }
  if (family === 'tenure_graded') return formatTenureGradedMatch(match);
  return `${family.replaceAll('_', ' ')} match`;
}

interface InheritedCoreContext {
  inheritedCore: RecordMap;
  coreFamily: string;
  integration: RecordMap;
  integrationMalformed: boolean;
}

function extractDcIntegration(dc: RecordMap): { integration: RecordMap; malformed: boolean } {
  const enabled = dc.core_integration_enabled;
  if (enabled !== undefined && enabled !== null && typeof enabled !== 'boolean') {
    return { integration: {}, malformed: true };
  }
  let disparityRate = 0;
  if ('core_integration_disparity_rate_percent' in dc) {
    const pctVal = asNum(dc.core_integration_disparity_rate_percent);
    if (pctVal === null) return { integration: {}, malformed: true };
    disparityRate = pctVal / 100;
  } else if (dc.core_integration_disparity_rate !== undefined && dc.core_integration_disparity_rate !== null && dc.core_integration_disparity_rate !== '') {
    const decVal = asNum(dc.core_integration_disparity_rate);
    if (decVal === null) return { integration: {}, malformed: true };
    disparityRate = decVal;
  }
  const rawLevel = dc.core_integration_level_value;
  const levelValue = rawLevel === undefined || rawLevel === null ? null : asNum(rawLevel);
  if (rawLevel !== undefined && rawLevel !== null && levelValue === null) {
    return { integration: {}, malformed: true };
  }
  return {
    integration: {
      enabled: Boolean(enabled),
      level_mode: nonEmpty(dc.core_integration_level_mode) ?? 'ss_wage_base',
      level_value: levelValue,
      disparity_rate: disparityRate,
    },
    malformed: false,
  };
}

function extractEngineIntegration(raw: unknown): { integration: RecordMap; malformed: boolean } {
  if (raw === undefined || raw === null) return { integration: {}, malformed: false };
  const record = asRecord(raw);
  if (!record) return { integration: {}, malformed: true };
  const enabled = record.enabled;
  const mode = record.level_mode;
  const level = record.level_value;
  const disparity = record.disparity_rate;
  const invalid = (enabled !== undefined && enabled !== null && typeof enabled !== 'boolean')
    || (mode !== undefined && mode !== null && typeof mode !== 'string')
    || (level !== undefined && level !== null && asNum(level) === null)
    || (disparity !== undefined && disparity !== null && asNum(disparity) === null);
  return invalid ? { integration: {}, malformed: true } : { integration: record, malformed: false };
}

function buildInheritedCoreContext(config: RecordMap | null | undefined): InheritedCoreContext {
  const root = asRecord(config);
  const dc = asRecord(root?.dc_plan);
  if (dc && 'core_integration_enabled' in dc) {
    const { integration, malformed } = extractDcIntegration(dc);
    const inheritedCore: RecordMap = {
      status: dc.core_status ?? 'flat',
      graded_schedule: dc.core_graded_schedule ?? [],
      points_schedule: dc.core_points_schedule ?? [],
      age_schedule: dc.core_age_schedule ?? [],
      points_min_service_years: dc.core_points_min_service_years,
      points_pre_service_rate: dc.core_points_pre_service_rate,
      integration,
    };
    const rawStatus = nonEmpty(inheritedCore.status);
    return {
      inheritedCore,
      coreFamily: !rawStatus || rawStatus === 'none' ? 'flat' : rawStatus,
      integration,
      integrationMalformed: malformed,
    };
  }
  const engineCore = asRecord(root?.employer_core_contribution) ?? {};
  const { integration, malformed } = extractEngineIntegration(engineCore.integration);
  const rawStatus = nonEmpty(engineCore.status);
  return {
    inheritedCore: engineCore,
    coreFamily: !rawStatus || rawStatus === 'none' ? 'flat' : rawStatus,
    integration,
    integrationMalformed: malformed,
  };
}

function translateInheritedCoreSchedule(
  family: string,
  inheritedCore: RecordMap,
): [string, RecordMap[]] | null | 'malformed' {
  const field = ({
    graded_by_service: 'graded_schedule',
    points_based: 'points_schedule',
    age_banded: 'age_schedule',
  } as Record<string, string | undefined>)[family];
  if (!field) return null;
  const raw = inheritedCore[field];
  if (raw === undefined || raw === null) return null;
  const rows = asRowList(raw);
  if (!rows) return 'malformed';
  const translated: RecordMap[] = [];
  for (const band of rows) {
    if (family === 'graded_by_service') {
      translated.push({
        min_years: band.min_years ?? band.service_years_min ?? 0,
        max_years: band.max_years ?? band.service_years_max ?? null,
        rate: band.contribution_rate ?? band.rate ?? 0,
      });
    } else {
      const next: RecordMap = { ...band };
      if (band.contribution_rate !== undefined && band.contribution_rate !== null) {
        const contribRate = asNum(band.contribution_rate);
        if (contribRate === null) return 'malformed';
        next.rate = contribRate * 100;
        delete next.contribution_rate;
      } else {
        next.rate = band.rate ?? 0;
      }
      translated.push(next);
    }
  }
  return [field, translated];
}

function coreBlockFieldsValid(core: RecordMap): boolean {
  const enabled = core.integration_enabled;
  if (enabled !== undefined && enabled !== null && typeof enabled !== 'boolean') return false;
  if (core.integration_level_mode !== undefined && core.integration_level_mode !== null && typeof core.integration_level_mode !== 'string') return false;
  if (core.integration_level_value !== undefined && core.integration_level_value !== null && asNum(core.integration_level_value) === null) return false;
  if (core.integration_disparity_rate !== undefined && core.integration_disparity_rate !== null && asNum(core.integration_disparity_rate) === null) return false;
  if (core.points_min_service_years !== undefined && core.points_min_service_years !== null) {
    const years = asWholeInt(core.points_min_service_years);
    if (years === null || years < 1) return false;
  }
  if (core.points_pre_service_rate !== undefined && core.points_pre_service_rate !== null && asNum(core.points_pre_service_rate) === null) return false;
  return true;
}

const CORE_SCHEDULE_FIELDS: Record<string, string | undefined> = {
  graded_by_service: 'graded_schedule',
  points_based: 'points_schedule',
  age_banded: 'age_schedule',
};

function mergeInheritedIntegration(resolved: RecordMap, core: RecordMap, integration: RecordMap): void {
  resolved.integration_enabled = core.integration_enabled !== undefined && core.integration_enabled !== null
    ? core.integration_enabled
    : Boolean(integration.enabled ?? false);
  resolved.integration_level_mode = nonEmpty(core.integration_level_mode)
    ?? nonEmpty(integration.level_mode)
    ?? 'ss_wage_base';
  resolved.integration_level_value = core.integration_level_value !== undefined && core.integration_level_value !== null
    ? core.integration_level_value
    : (integration.level_value ?? null);
  resolved.integration_disparity_rate = core.integration_disparity_rate !== undefined && core.integration_disparity_rate !== null
    ? core.integration_disparity_rate
    : (asNum(integration.disparity_rate) ?? 0);
}

/** Mirror `planalign_orchestrator.config.loader.resolve_design_core_payload`. */
function resolveDesignCore(core: RecordMap, config: RecordMap | null | undefined, fallbackFamily?: string): RecordMap | null {
  if (core.family !== undefined && core.family !== null && nonEmpty(core.family) === null) return null;
  if (core.family === 'none') return { family: 'none', integration_enabled: false };
  if (!coreBlockFieldsValid(core)) return null;

  const ctx = buildInheritedCoreContext(config);
  const family = nonEmpty(core.family) ?? fallbackFamily ?? ctx.coreFamily;
  if (family === 'none') return { family: 'none', integration_enabled: false };
  if (ctx.integrationMalformed && core.integration_enabled !== false) return null;

  const resolved: RecordMap = { ...core, family };
  const scheduleField = CORE_SCHEDULE_FIELDS[family];
  const ownSchedule = scheduleField ? resolved[scheduleField] : undefined;
  const scheduleEmpty = ownSchedule === undefined || ownSchedule === null || (Array.isArray(ownSchedule) && ownSchedule.length === 0);
  if (scheduleField && scheduleEmpty) {
    const inherited = translateInheritedCoreSchedule(family, ctx.inheritedCore);
    if (inherited === 'malformed') return null;
    if (inherited !== null) resolved[inherited[0]] = inherited[1];
  }
  if (family === 'points_based' && resolved.points_min_service_years == null && resolved.points_pre_service_rate == null) {
    resolved.points_min_service_years = ctx.inheritedCore.points_min_service_years;
    resolved.points_pre_service_rate = ctx.inheritedCore.points_pre_service_rate;
  }
  mergeInheritedIntegration(resolved, core, ctx.integration);
  return resolved;
}

function formatDesignIntegration(core: RecordMap): string {
  if (core.integration_enabled !== true) return '';
  const mode = nonEmpty(core.integration_level_mode);
  const value = asNum(core.integration_level_value);
  let level = 'the Social Security wage base';
  if (mode === 'percent_of_ss_wage_base') {
    level = value === null ? 'an integration level that is not recorded' : `${pctPoints(value)} of the Social Security wage base`;
  } else if (mode === 'fixed_dollar' || mode === 'explicit') {
    level = value === null ? 'an integration level that is not recorded' : `$${Math.round(value).toLocaleString('en-US')}`;
  }
  const disparity = asNum(core.integration_disparity_rate);
  return disparity === null
    ? `, plus an extra contribution on pay above ${level} (rate not recorded)`
    : `, plus ${pct(disparity)} of pay above ${level}`;
}

function formatCoreSchedule(
  bands: RecordMap[] | null,
  lowKey: string,
  highKey: string,
  unit: string,
  rateIsFraction: boolean,
): string | null {
  if (!bands || bands.length === 0) return null;
  const parts: string[] = [];
  for (const band of bands) {
    const rate = asNum(band.rate);
    const span = bandRange(band[lowKey], band[highKey], unit);
    if (rate === null || span === null) return null;
    const formatted = rateIsFraction ? pct(rate) : pctPoints(rate);
    parts.push(`${formatted} (${span})`);
  }
  return parts.join(', ');
}

function formatPointsCore(core: RecordMap, integration: string): string {
  const text = formatCoreSchedule(asRowList(core.points_schedule), 'min_points', 'max_points', 'points', false);
  if (!text) return 'Not recorded';
  const rawYears = core.points_min_service_years;
  const rawPre = core.points_pre_service_rate;
  if (rawYears == null && rawPre == null) {
    return `By points (age plus years of service): ${text}${integration}`;
  }
  const minYears = asWholeInt(rawYears);
  const preRate = asNum(rawPre);
  if (minYears === null || minYears < 1 || preRate === null) return 'Not recorded';
  return `By points (age plus years of service): ${pctPoints(preRate)} until ${plural(minYears, 'year')} of service, then ${text}${integration}`;
}

/** Describe one design's `employer_core` block from `plan_design_parameters` in plain language. */
export function formatDesignCore(value: unknown, configOrFamily?: RecordMap | string | null): string {
  const core = asRecord(value);
  if (!core) return 'Not recorded';
  const config = typeof configOrFamily === 'string' ? null : asRecord(configOrFamily);
  const fallback = typeof configOrFamily === 'string' ? configOrFamily : undefined;
  const resolved = resolveDesignCore(core, config, fallback);
  if (!resolved) return 'Not recorded';

  const family = nonEmpty(resolved.family) ?? 'flat';
  if (family === 'none') return 'No core contribution';

  const integration = formatDesignIntegration(resolved);
  if (family === 'flat') {
    const rate = asNum(resolved.contribution_rate);
    return rate === null ? 'Not recorded' : `${pct(rate)} of pay${integration}`;
  }
  if (family === 'graded_by_service') {
    const text = formatCoreSchedule(asRowList(resolved.graded_schedule), 'min_years', 'max_years', 'years', true);
    return text ? `By years of service: ${text}${integration}` : 'Not recorded';
  }
  if (family === 'age_banded') {
    const text = formatCoreSchedule(asRowList(resolved.age_schedule), 'min_age', 'max_age', 'age', false);
    return text ? `By age: ${text}${integration}` : 'Not recorded';
  }
  if (family === 'points_based') return formatPointsCore(resolved, integration);
  return `${family.replaceAll('_', ' ')} core${integration}`;
}

/**
 * Describe every assigned design for a multi-design or parameterized config.
 * Returns null for single-design configs with no `plan_design_parameters`.
 */
export function describeAssignedDesigns(config: RecordMap | null | undefined): AssignedDesignDescription[] | null {
  const root = asRecord(config);
  const cohorts = extractAssignedCohorts(root);
  if (!cohorts || !root) return null;

  const hasParams = 'plan_design_parameters' in root && root.plan_design_parameters !== undefined && root.plan_design_parameters !== null;
  const parameters = asRecord(root.plan_design_parameters);
  const matchOff = contributionOff(root, 'match');
  const coreOff = contributionOff(root, 'core');

  return cohorts.map(cohort => {
    const missingDesign = hasParams && (!parameters || !(cohort.id in parameters) || asRecord(parameters[cohort.id]) === null);
    const design = missingDesign ? null : asRecord(parameters?.[cohort.id]);
    const rawMatch = design?.match;
    const rawCore = design?.employer_core;
    const matchBlock = asRecord(rawMatch);
    const coreBlock = asRecord(rawCore);
    const matchIsNone = matchOff || (!missingDesign && matchBlock?.family === 'none');
    const coreIsNone = coreOff || (!missingDesign && coreBlock?.family === 'none');
    const match = matchOff
      ? 'No match (off for everyone)'
      : missingDesign || (rawMatch !== undefined && rawMatch !== null && !matchBlock)
        ? 'Not recorded'
        : matchBlock ? formatDesignMatch(matchBlock, root) : 'Uses plan-wide match';
    const core = coreOff
      ? 'No core contribution (off for everyone)'
      : missingDesign || (rawCore !== undefined && rawCore !== null && !coreBlock)
        ? 'Not recorded'
        : coreBlock ? formatDesignCore(coreBlock, root) : 'Uses plan-wide core contribution';
    return { id: cohort.id, who: cohort.who, match, core, matchIsNone, coreIsNone };
  });
}
