import React, { createContext, useContext, useState, useEffect, useMemo, useCallback, useRef } from 'react';
import { flushSync } from 'react-dom';
import type { FormData, DeferralSegmentKey, VoluntaryDeferralBaseRates } from './types';
import { DEFERRAL_AGE_SEGMENTS, DEFERRAL_INCOME_SEGMENTS } from './types';
import { DEFAULT_FORM_DATA } from './constants';
import { buildConfigPayload } from './buildConfigPayload';
import {
  applyConfigEdits, dropHirePayRatioWithoutSharedScale, preserveDisplayedMatchEligibility, synchronizeCompensationAliases,
} from './configEdits';
import { applyResolvedFormData } from './resolvedFormData';
import { participantBehaviorFormFields, validateBelowDefaultSettings, validateEasyEnrollSettings, validateDeferralRateChangeSettings } from './participantBehaviorConfig';
import { validateNumericInputs } from './NumericInput';
import { extractCensusPath, resolveCensusFields } from './censusConfig';
import { minimumWageFromConfig, minimumWageSaveErrors } from './minimumWage';
import { hazardBandMismatches } from './hazardBands';
import { acquisitionSaveErrors, acquisitionsFromConfig } from './acquisitions';
import { grandfatheredDesignFromConfig, inheritedDesignIds, mergedDesignConfig } from './grandfatheredDesign';
import { grandfatheredDesignErrors } from './grandfatheredDesignValidation';
export { extractCensusPath } from './censusConfig';
import {
  updateWorkspace as apiUpdateWorkspace,
  getWorkspace,
  getScenario,
  getScenarioConfig,
  previewConfiguration,
  updateScenario,
  Scenario,
  Workspace,
  validateFilePath,
  getBandConfigs,
  BandConfig,
  BandValidationError,
  Band,
  getPromotionHazardConfig,
  PromotionHazardConfig,
  type ConfigPreview,
} from '../../services/api';

// --- Context Type ---

function enrollmentRateMode(config: Record<string, any>, key: string): 'inherit' | 'demographic' | 'specified' {
  if (!Object.prototype.hasOwnProperty.call(config.dc_plan ?? {}, key)) return 'inherit';
  return config.dc_plan[key] === null ? 'demographic' : 'specified';
}

export interface ConfigContextType {
  resolutionWarning: string;
  resolvedEngineVariables: ConfigPreview['engine_variables'];
  // Form state
  formData: FormData;
  setFormData: React.Dispatch<React.SetStateAction<FormData>>;
  savedFormData: FormData | null;

  // Seed config state (needed for dirty-tracking)
  promotionHazardConfig: PromotionHazardConfig | null;
  setPromotionHazardConfig: React.Dispatch<React.SetStateAction<PromotionHazardConfig | null>>;
  savedPromotionHazardConfig: PromotionHazardConfig | null;
  bandConfig: BandConfig | null;
  setBandConfig: React.Dispatch<React.SetStateAction<BandConfig | null>>;
  savedBandConfig: BandConfig | null;

  // Dirty tracking
  dirtySections: Set<string>;
  isDirty: boolean;

  // Save
  handleSaveConfig: () => Promise<boolean>;
  saveStatus: 'idle' | 'saving' | 'success' | 'error';
  saveMessage: string;
  /** Replace this scenario's editor state with another scenario's config (unsaved). */
  copyScenarioConfig: (sourceScenarioId: string) => Promise<void>;

  // Generic handlers
  handleChange: (e: React.ChangeEvent<HTMLInputElement | HTMLSelectElement>) => void;
  inputProps: (name: string) => { name: string; value: any; onChange: (e: React.ChangeEvent<HTMLInputElement | HTMLSelectElement>) => void };

  // Route/workspace context
  activeWorkspace: Workspace;
  currentScenario: Scenario | null;
  scenarioId: string | undefined;
  scenarioLoading: boolean;
  originalConfig: Record<string, any>;
  workspaceConfig: Record<string, any>;
  buildDraftConfig: () => Record<string, any>;
}

/** Every DC control belongs to the same unsaved section marker. */
export function hasDcPlanChanges(current: FormData, saved: FormData): boolean {
  return (Object.keys(current) as (keyof FormData)[])
    .filter(key => key.startsWith('dc'))
    .some(key => JSON.stringify(current[key]) !== JSON.stringify(saved[key]));
}

const ConfigContext = createContext<ConfigContextType | null>(null);

export function useConfigContext(): ConfigContextType {
  const ctx = useContext(ConfigContext);
  if (!ctx) throw new Error('useConfigContext must be used within a ConfigProvider');
  return ctx;
}

// --- Config-to-FormData mapping helpers ---
// Extracted to reduce cognitive complexity in useEffect hooks.

/** Map simulation, workforce, and data-source config fields to FormData. */
function mapSimulationFields(cfg: any, prev: FormData): Partial<FormData> {
  return {
    name: cfg.simulation?.name || prev.name,
    startYear: cfg.simulation?.start_year || prev.startYear,
    endYear: cfg.simulation?.end_year || prev.endYear,
    seed: cfg.simulation?.random_seed || prev.seed,
    targetGrowthRate: cfg.simulation?.target_growth_rate != null
      ? Number((cfg.simulation.target_growth_rate * 100).toFixed(10))
      : prev.targetGrowthRate,
    totalTerminationRate: cfg.workforce?.total_termination_rate != null
      ? Number((cfg.workforce.total_termination_rate * 100).toFixed(10))
      : prev.totalTerminationRate,
    newHireTerminationRate: cfg.workforce?.new_hire_termination_rate != null
      ? Number((cfg.workforce.new_hire_termination_rate * 100).toFixed(10))
      : prev.newHireTerminationRate,
    partTimeNewHirePct: cfg.workforce?.part_time_new_hire_pct != null
      ? Number((cfg.workforce.part_time_new_hire_pct * 100).toFixed(10))
      : prev.partTimeNewHirePct,
    newHireHoursDistribution: Array.isArray(cfg.workforce?.new_hire_hours_distribution)
      ? cfg.workforce.new_hire_hours_distribution.map((row: any) => ({
          annualHours: Number(row.annual_hours ?? 2080),
          weight: Number(row.weight ?? 0),
          payFactor: Number(row.pay_factor ?? Math.min(1, Number(row.annual_hours ?? 2080) / 2080)),
          label: typeof row.label === 'string' ? row.label : `${Math.round(Number(row.annual_hours ?? 2080))} hrs/yr`,
        }))
      : cfg.workforce && 'new_hire_hours_distribution' in cfg.workforce && cfg.workforce.new_hire_hours_distribution === null
        ? []
        : prev.newHireHoursDistribution,
    scaleNewHirePayByHours: cfg.workforce?.scale_new_hire_pay_by_hours ?? prev.scaleNewHirePayByHours,
    matchReplacementHours: cfg.workforce?.match_replacement_hours ?? prev.matchReplacementHours,
    acquisitions: acquisitionsFromConfig(cfg.workforce?.acquisitions) ?? prev.acquisitions,
    // The simulation engine resolves census paths from setup.census_parquet_path.
    censusDataPath: extractCensusPath(cfg) || prev.censusDataPath,
    censusDataStatus: extractCensusPath(cfg) ? 'validating' as const : prev.censusDataStatus,
  };
}

/** Map compensation config fields to FormData. */
function mapCompensationFields(cfg: any, prev: FormData): Partial<FormData> {
  const percent = (key: string, fallback: number) => cfg.compensation?.[key] != null
    ? Number((cfg.compensation[key] * 100).toFixed(10)) : cfg.compensation?.[`${key}_percent`] ?? fallback;
  const promotionPercent = (key: string, nestedKey: string, sentinel: number, fallback: number) => {
    const flat = percent(key, sentinel * 100);
    return flat !== sentinel * 100 ? flat
      : cfg.compensation?.promotion_compensation?.[nestedKey] != null
        ? Number((cfg.compensation.promotion_compensation[nestedKey] * 100).toFixed(10)) : fallback;
  };
  return {
    targetCompensationGrowth: cfg.compensation?.target_compensation_growth_percent ?? prev.targetCompensationGrowth,
    meritBudget: percent('merit_budget', prev.meritBudget),
    colaRate: percent('cola_rate', prev.colaRate),
    raiseBudgetEnabled: cfg.compensation?.raise_budget != null || cfg.compensation?.raise_budget_percent != null,
    raiseBudget: percent('raise_budget', prev.raiseBudget),
    raiseCoverage: percent('raise_coverage', prev.raiseCoverage),
    promoIncrease: promotionPercent('promotion_increase', 'base_increase_pct', 0.125, prev.promoIncrease),
    promoDistributionRange: promotionPercent('promotion_distribution_range', 'distribution_range', 0.05, prev.promoDistributionRange),
    promoBudget: percent('promotion_budget', prev.promoBudget),
    promoRateMultiplier: cfg.compensation?.promotion_rate_multiplier ?? prev.promoRateMultiplier,
    minimumWage: minimumWageFromConfig(cfg.compensation?.minimum_wage) ?? prev.minimumWage,
  };
}

/** Map new-hire config fields to FormData. */
function mapNewHireFields(cfg: any, prev: FormData): Partial<FormData> {
  return {
    newHireStrategy: cfg.new_hire?.strategy || prev.newHireStrategy,
    targetPercentile: cfg.new_hire?.target_percentile ?? prev.targetPercentile,
    newHireCompVariance: cfg.new_hire?.compensation_variance_percent ?? prev.newHireCompVariance,
    sharedPayScale: cfg.new_hire && 'shared_pay_scale' in cfg.new_hire
      ? cfg.new_hire.shared_pay_scale === true : prev.sharedPayScale,
    hirePayRatioPercent: cfg.new_hire && 'hire_pay_ratio' in cfg.new_hire
      ? (typeof cfg.new_hire.hire_pay_ratio === 'number' ? cfg.new_hire.hire_pay_ratio * 100 : null)
      : prev.hirePayRatioPercent,
    newHireSalaryGrowthPercent: (cfg.new_hire?.salary_growth_rate ?? 0) * 100,
    newHireAgeDistribution: cfg.new_hire?.age_distribution
      ? cfg.new_hire.age_distribution.map((d: any, idx: number) => ({
          age: d.age, weight: d.weight,
          description: prev.newHireAgeDistribution[idx]?.description || '',
        }))
      : prev.newHireAgeDistribution,
    jobLevelCompensation: cfg.new_hire?.job_level_compensation
      ? cfg.new_hire.job_level_compensation.map((d: any) => ({
          level: d.level, name: d.name, minComp: d.min_compensation, maxComp: d.max_compensation,
        }))
      : prev.jobLevelCompensation,
    marketScenario: (['conservative', 'baseline', 'competitive', 'aggressive'].includes(cfg.new_hire?.market_scenario)
      ? cfg.new_hire.market_scenario : prev.marketScenario),
    levelMarketAdjustments: cfg.new_hire?.level_market_adjustments
      ? cfg.new_hire.level_market_adjustments.map((d: any) => ({ level: d.level, adjustment: d.adjustment_percent }))
      : prev.levelMarketAdjustments,
  };
}

/**
 * Read a benefit's hire-date cutoff from one config layer with engine precedence:
 * `dc_plan.<dcPlanKey>` wins when present (including null/blank to clear an
 * inherited value); otherwise `<sectionKey>.eligibility.hired_on_or_after`.
 */
function readHiredOnOrAfter(
  cfg: Record<string, unknown>,
  sectionKey: 'employer_match' | 'employer_core_contribution',
  dcPlanKey: 'match_hired_on_or_after' | 'core_hired_on_or_after',
  fallback: string,
): string {
  const dcPlan = cfg.dc_plan as Record<string, unknown> | undefined;
  if (dcPlan && Object.prototype.hasOwnProperty.call(dcPlan, dcPlanKey) && dcPlan[dcPlanKey] !== undefined) {
    return typeof dcPlan[dcPlanKey] === 'string' ? dcPlan[dcPlanKey] : '';
  }
  const section = cfg[sectionKey] as Record<string, unknown> | undefined;
  const eligibility = section?.eligibility as Record<string, unknown> | undefined;
  if (eligibility && Object.prototype.hasOwnProperty.call(eligibility, 'hired_on_or_after') && eligibility.hired_on_or_after !== undefined) {
    return typeof eligibility.hired_on_or_after === 'string' ? eligibility.hired_on_or_after : '';
  }
  return fallback;
}

/** Map DC plan match tier config fields to FormData. */
function mapDCPlanMatchFields(cfg: any, prev: FormData): Partial<FormData> {
  return {
    dcMatchTemplate: cfg.dc_plan?.match_template || prev.dcMatchTemplate,
    dcMatchTiers: cfg.dc_plan?.match_tiers
      ? cfg.dc_plan.match_tiers.map((t: any) => ({
          deferralMin: (t.employee_min ?? 0) * 100,
          deferralMax: (t.employee_max ?? 0) * 100,
          matchRate: (t.match_rate ?? 0) * 100,
        }))
      : prev.dcMatchTiers,
    dcMatchMode: cfg.dc_plan?.match_status || prev.dcMatchMode,
    dcTenureMatchTiers: cfg.dc_plan?.tenure_match_tiers
      ? cfg.dc_plan.tenure_match_tiers.map((t: any) => ({
          minYears: t.min_years ?? 0, maxYears: t.max_years ?? null,
          matchRate: (t.match_rate ?? 0) * 100,
          maxDeferralPct: convertRateToPercent(t.max_deferral_pct, 6),
        }))
      : prev.dcTenureMatchTiers,
    dcPointsMatchTiers: cfg.dc_plan?.points_match_tiers
      ? cfg.dc_plan.points_match_tiers.map((t: any) => ({
          minPoints: t.min_points ?? 0, maxPoints: t.max_points ?? null,
          matchRate: (t.match_rate ?? 0) * 100,
          maxDeferralPct: convertRateToPercent(t.max_deferral_pct, 6),
        }))
      : prev.dcPointsMatchTiers,
    // Feature 099: tenure-graded multi-tier bands. Tier deferral/match values are
    // stored as decimals on disk and converted to whole-number percents for the UI.
    dcTenureGradedBands: cfg.dc_plan?.tenure_graded_bands
      ? cfg.dc_plan.tenure_graded_bands.map((b: any) => ({
          minYears: b.min_years ?? 0,
          maxYears: b.max_years ?? null,
          tiers: (b.tiers ?? []).map((t: any) => ({
            deferralMin: (t.employee_min ?? 0) * 100,
            deferralMax: (t.employee_max ?? 0) * 100,
            matchRate: (t.match_rate ?? 0) * 100,
          })),
        }))
      : prev.dcTenureGradedBands,
    dcMatchEnabled: cfg.dc_plan?.match_enabled ?? prev.dcMatchEnabled,
    dcMatchMinTenureYears: cfg.dc_plan?.match_min_tenure_years ?? prev.dcMatchMinTenureYears,
    dcMatchWaitingPeriodMonths: cfg.dc_plan?.match_waiting_period_months ?? cfg.employer_match?.eligibility?.waiting_period_months ?? prev.dcMatchWaitingPeriodMonths,
    dcMatchMinimumAge: cfg.dc_plan && 'match_minimum_age' in cfg.dc_plan
      ? (cfg.dc_plan.match_minimum_age == null ? '' : String(cfg.dc_plan.match_minimum_age))
      : cfg.employer_match?.eligibility?.minimum_age != null
        ? String(cfg.employer_match.eligibility.minimum_age)
        : prev.dcMatchMinimumAge,
    dcMatchEntryHoursThreshold: cfg.dc_plan?.match_entry_hours_threshold ?? cfg.employer_match?.eligibility?.entry_hours_threshold ?? prev.dcMatchEntryHoursThreshold,
    dcMatchEntryHoursPeriod: cfg.dc_plan?.match_entry_hours_period ?? cfg.employer_match?.eligibility?.entry_hours_period ?? prev.dcMatchEntryHoursPeriod,
    dcMatchEntryDateFrequency: cfg.dc_plan?.match_entry_date_frequency ?? cfg.employer_match?.eligibility?.entry_date_frequency ?? prev.dcMatchEntryDateFrequency,
    dcMatchProrateCompFromEntryDate: cfg.dc_plan?.match_prorate_comp_from_entry_date ?? cfg.employer_match?.eligibility?.prorate_comp_from_entry_date ?? prev.dcMatchProrateCompFromEntryDate,
    dcMatchRequireYearEndActive: cfg.dc_plan?.match_require_year_end_active ?? prev.dcMatchRequireYearEndActive,
    dcMatchMinHoursAnnual: cfg.dc_plan?.match_min_hours_annual ?? prev.dcMatchMinHoursAnnual,
    dcMatchAllowTerminatedNewHires: cfg.dc_plan?.match_allow_terminated_new_hires ?? prev.dcMatchAllowTerminatedNewHires,
    dcMatchAllowExperiencedTerminations: cfg.dc_plan?.match_allow_experienced_terminations ?? prev.dcMatchAllowExperiencedTerminations,
    dcMatchHiredOnOrAfter: readHiredOnOrAfter(cfg, 'employer_match', 'match_hired_on_or_after', prev.dcMatchHiredOnOrAfter),
  };
}

/**
 * Merge saved per-segment deferral rates (decimals) over the current percents.
 *
 * Reads the Studio-authored `dc_plan` block first, then falls back to the engine's
 * own YAML shape so a workspace that set these rates outside Studio shows its real
 * values — otherwise the first save from Studio would overwrite them with defaults.
 * Segments neither source names keep their current value.
 */
function mapVoluntaryDeferralBaseRates(cfg: any, prev: VoluntaryDeferralBaseRates): VoluntaryDeferralBaseRates {
  const saved =
    cfg?.dc_plan?.voluntary_deferral_base_rates ??
    cfg?.enrollment?.voluntary_enrollment?.deferral_rates?.demographic_base_rates;
  if (!saved) return prev;
  const merged = { ...prev };
  for (const { key: age } of DEFERRAL_AGE_SEGMENTS) {
    for (const { key: income } of DEFERRAL_INCOME_SEGMENTS) {
      const segment = `${age}_${income}` as DeferralSegmentKey;
      const value = saved[segment];
      if (value != null) merged[segment] = value * 100;
    }
  }
  return merged;
}

/** Map DC plan enrollment and opt-out config fields to FormData. */
function mapDCPlanEnrollmentFields(cfg: any, prev: FormData): Partial<FormData> {
  return {
    dcEligibilityMonths: cfg.dc_plan?.eligibility_months ?? prev.dcEligibilityMonths,
    dcEligibilityEntryDateFrequency: cfg.dc_plan?.eligibility_entry_date_frequency ?? cfg.eligibility?.entry_date_frequency ?? prev.dcEligibilityEntryDateFrequency,
    dcAutoEnroll: cfg.dc_plan?.auto_enroll ?? prev.dcAutoEnroll,
    dcReenrollmentSweepEnabled: cfg.dc_plan?.reenrollment_sweep_enabled ?? prev.dcReenrollmentSweepEnabled,
    dcReenrollmentSweepMethod: cfg.dc_plan?.reenrollment_sweep_method ?? prev.dcReenrollmentSweepMethod,
    dcReenrollmentSweepIncludeNonContributors: cfg.dc_plan?.reenrollment_sweep_include_non_contributors ?? prev.dcReenrollmentSweepIncludeNonContributors,
    dcReenrollmentSweepIncludeBelowDefault: cfg.dc_plan?.reenrollment_sweep_include_below_default ?? prev.dcReenrollmentSweepIncludeBelowDefault,
    dcReenrollmentSweepIncludeBelowAipCap: cfg.dc_plan?.reenrollment_sweep_include_below_aip_cap ?? prev.dcReenrollmentSweepIncludeBelowAipCap,
    dcReenrollmentSweepDeclineProbability: cfg.dc_plan?.reenrollment_sweep_decline_probability === undefined || cfg.dc_plan.reenrollment_sweep_decline_probability === null ? prev.dcReenrollmentSweepDeclineProbability : cfg.dc_plan.reenrollment_sweep_decline_probability * 100,
    dcReenrollmentSweepOptionsEdited: false,
    dcReenrollmentSweepOptionsPresent: Object.keys(cfg.dc_plan ?? {}).filter(key => key.startsWith('reenrollment_sweep_')),
    dcReenrollmentSweepIntervalYears: cfg.dc_plan?.reenrollment_sweep_interval_years ?? prev.dcReenrollmentSweepIntervalYears,
    dcReenrollmentSweepFirstYear: cfg.dc_plan && 'reenrollment_sweep_first_year' in cfg.dc_plan
      ? String(cfg.dc_plan.reenrollment_sweep_first_year ?? '') : prev.dcReenrollmentSweepFirstYear,
    dcReenrollmentSweepEdited: Object.keys(cfg.dc_plan ?? {}).some(key => key.startsWith('reenrollment_sweep_')),

    dcDefaultDeferral: cfg.dc_plan?.default_deferral_percent ?? prev.dcDefaultDeferral,
    dcAutoEnrollWindowDays: cfg.dc_plan?.auto_enroll_window_days ?? prev.dcAutoEnrollWindowDays,
    dcAutoEnrollOptOutGracePeriod: cfg.dc_plan?.auto_enroll_opt_out_grace_period ?? prev.dcAutoEnrollOptOutGracePeriod,
    dcAutoEnrollScope: cfg.dc_plan?.auto_enroll_scope || prev.dcAutoEnrollScope,
    dcAutoEnrollHireDateCutoff: cfg.dc_plan?.auto_enroll_hire_date_cutoff ?? prev.dcAutoEnrollHireDateCutoff,
    dcOptOutMultipliersAge: cfg.dc_plan?.opt_out_multipliers_age ?? prev.dcOptOutMultipliersAge,
    dcOptOutMultipliersIncome: cfg.dc_plan?.opt_out_multipliers_income ?? prev.dcOptOutMultipliersIncome,
    dcOptOutRateTarget: cfg.dc_plan?.opt_out_rate_target != null
      ? cfg.dc_plan.opt_out_rate_target * 100 : prev.dcOptOutRateTarget,
    dcVoluntaryEnrollmentRate: cfg.dc_plan?.voluntary_enrollment_rate != null
      ? String(cfg.dc_plan.voluntary_enrollment_rate * 100) : prev.dcVoluntaryEnrollmentRate,
    dcNewHireOptOutRate: cfg.dc_plan?.new_hire_opt_out_rate != null
      ? String(cfg.dc_plan.new_hire_opt_out_rate * 100) : prev.dcNewHireOptOutRate,
    dcDeferralSpreadMaxLift: cfg.dc_plan?.deferral_spread_max_lift != null
      ? String(cfg.dc_plan.deferral_spread_max_lift) : prev.dcDeferralSpreadMaxLift,
    dcVoluntaryDeferralBaseRates: mapVoluntaryDeferralBaseRates(
      cfg,
      prev.dcVoluntaryDeferralBaseRates
    ),
    // Feature 102: match-magnet dial (stored as decimals in config, shown as percent)
    dcMatchMagnetEnabled: cfg.dc_plan?.match_magnet_enabled ?? prev.dcMatchMagnetEnabled,
    dcMatchMagnetProbability: cfg.dc_plan?.match_magnet_probability != null
      ? cfg.dc_plan.match_magnet_probability * 100 : prev.dcMatchMagnetProbability,
    dcMaxVoluntaryDeferral: cfg.dc_plan?.max_voluntary_deferral_percent != null
      ? cfg.dc_plan.max_voluntary_deferral_percent * 100 : prev.dcMaxVoluntaryDeferral,
    dcMatchResponseEnabled: cfg.dc_plan?.deferral_match_response?.enabled
      ?? prev.dcMatchResponseEnabled,
    dcMatchResponseUpwardParticipation: cfg.dc_plan?.deferral_match_response?.upward_participation_rate != null
      ? cfg.dc_plan.deferral_match_response.upward_participation_rate * 100
      : prev.dcMatchResponseUpwardParticipation,
    dcMatchResponseDownwardEnabled: cfg.dc_plan?.deferral_match_response?.downward_enabled
      ?? prev.dcMatchResponseDownwardEnabled,
    dcMatchResponseDownwardParticipation: cfg.dc_plan?.deferral_match_response?.downward_participation_rate != null
      ? cfg.dc_plan.deferral_match_response.downward_participation_rate * 100
      : prev.dcMatchResponseDownwardParticipation,
  };
}

/** Points-core service minimum: absent inherits, null turns it off. */
function mapPointsMinService(dc: Record<string, unknown>, prev: FormData): Partial<FormData> {
  if (!('core_points_min_service_years' in dc)) return {};
  const years = dc.core_points_min_service_years;
  const rate = dc.core_points_pre_service_rate;
  if (typeof years !== 'number') return { dcCorePointsMinServiceEnabled: false };
  return {
    dcCorePointsMinServiceEnabled: true,
    dcCorePointsMinServiceYears: years,
    dcCorePointsPreServiceRate: typeof rate === 'number' ? rate : prev.dcCorePointsPreServiceRate,
  };
}

/** Map DC plan core contribution config fields to FormData. */
function mapDCPlanCoreFields(cfg: any, prev: FormData): Partial<FormData> {
  return {
    dcCoreEnabled: cfg.dc_plan?.core_enabled ?? prev.dcCoreEnabled,
    dcCoreStatus: cfg.dc_plan?.core_status || prev.dcCoreStatus,
    dcCoreContributionRate: cfg.dc_plan?.core_contribution_rate_percent ?? prev.dcCoreContributionRate,
    dcCoreGradedSchedule: cfg.dc_plan?.core_graded_schedule
      ? cfg.dc_plan.core_graded_schedule.map((tier: any) => ({
          serviceYearsMin: tier.service_years_min,
          serviceYearsMax: tier.service_years_max,
          rate: tier.contribution_rate * 100,
        }))
      : prev.dcCoreGradedSchedule,
    dcCorePointsSchedule: cfg.dc_plan?.core_points_schedule
      ? cfg.dc_plan.core_points_schedule.map((tier: any) => ({
          minPoints: tier.min_points ?? 0, maxPoints: tier.max_points ?? null,
          rate: convertRateToPercent(tier.contribution_rate, 0),
        }))
      : prev.dcCorePointsSchedule,
    ...mapPointsMinService(cfg.dc_plan ?? {}, prev),
    dcCoreAgeSchedule: cfg.dc_plan?.core_age_schedule
      ? cfg.dc_plan.core_age_schedule.map((tier: any) => ({
          minAge: tier.min_age ?? 0,
          maxAge: tier.max_age ?? null,
          rate: convertRateToPercent(tier.contribution_rate, 0),
        }))
      : prev.dcCoreAgeSchedule,
    dcCoreIntegrationEnabled:
      cfg.dc_plan?.core_integration_enabled ?? prev.dcCoreIntegrationEnabled,
    dcCoreIntegrationLevelMode:
      cfg.dc_plan?.core_integration_level_mode ?? prev.dcCoreIntegrationLevelMode,
    dcCoreIntegrationLevelValue:
      cfg.dc_plan?.core_integration_level_value ?? prev.dcCoreIntegrationLevelValue,
    // Stored as a decimal fraction; the form carries a percentage.
    dcCoreIntegrationDisparityRate: convertRateToPercent(
      cfg.dc_plan?.core_integration_disparity_rate,
      prev.dcCoreIntegrationDisparityRate
    ),
    dcCoreMinTenureYears: cfg.dc_plan?.core_min_tenure_years ?? prev.dcCoreMinTenureYears,
    dcCoreWaitingPeriodMonths: cfg.dc_plan?.core_waiting_period_months ?? cfg.employer_core_contribution?.eligibility?.waiting_period_months ?? prev.dcCoreWaitingPeriodMonths,
    dcCoreMinimumAge: cfg.dc_plan && 'core_minimum_age' in cfg.dc_plan
      ? (cfg.dc_plan.core_minimum_age == null ? '' : String(cfg.dc_plan.core_minimum_age))
      : cfg.employer_core_contribution?.eligibility?.minimum_age != null
        ? String(cfg.employer_core_contribution.eligibility.minimum_age)
        : prev.dcCoreMinimumAge,
    dcCoreEntryHoursThreshold: cfg.dc_plan?.core_entry_hours_threshold ?? cfg.employer_core_contribution?.eligibility?.entry_hours_threshold ?? prev.dcCoreEntryHoursThreshold,
    dcCoreEntryHoursPeriod: cfg.dc_plan?.core_entry_hours_period ?? cfg.employer_core_contribution?.eligibility?.entry_hours_period ?? prev.dcCoreEntryHoursPeriod,
    dcCoreEntryDateFrequency: cfg.dc_plan?.core_entry_date_frequency ?? cfg.employer_core_contribution?.eligibility?.entry_date_frequency ?? prev.dcCoreEntryDateFrequency,
    dcCoreProrateCompFromEntryDate: cfg.dc_plan?.core_prorate_comp_from_entry_date ?? cfg.employer_core_contribution?.eligibility?.prorate_comp_from_entry_date ?? prev.dcCoreProrateCompFromEntryDate,
    dcCoreRequireYearEndActive: cfg.dc_plan?.core_require_year_end_active ?? prev.dcCoreRequireYearEndActive,
    dcCoreMinHoursAnnual: cfg.dc_plan?.core_min_hours_annual ?? prev.dcCoreMinHoursAnnual,
    dcCoreAllowTerminatedNewHires: cfg.dc_plan?.core_allow_terminated_new_hires ?? prev.dcCoreAllowTerminatedNewHires,
    dcCoreAllowExperiencedTerminations: cfg.dc_plan?.core_allow_experienced_terminations ?? prev.dcCoreAllowExperiencedTerminations,
    dcCoreHiredOnOrAfter: readHiredOnOrAfter(cfg, 'employer_core_contribution', 'core_hired_on_or_after', prev.dcCoreHiredOnOrAfter),
  };
}

/** Map DC plan escalation config fields to FormData. */
function mapDCPlanEscalationFields(cfg: any, prev: FormData): Partial<FormData> {
  return {
    dcAutoEscalation: cfg.dc_plan?.auto_escalation ?? prev.dcAutoEscalation,
    dcEscalationRate: cfg.dc_plan?.escalation_rate_percent ?? prev.dcEscalationRate,
    dcEscalationCap: cfg.dc_plan?.escalation_cap_percent ?? prev.dcEscalationCap,
    dcEscalationEffectiveDay: cfg.dc_plan?.escalation_effective_day || prev.dcEscalationEffectiveDay,
    dcEscalationDelayYears: cfg.dc_plan?.escalation_delay_years ?? prev.dcEscalationDelayYears,
    // Empty/null explicitly clears a cutoff; only an omitted field inherits it.
    dcEscalationHireDateCutoff: cfg.dc_plan?.escalation_hire_date_cutoff === undefined
      ? prev.dcEscalationHireDateCutoff : cfg.dc_plan.escalation_hire_date_cutoff ?? '',
  };
}

/** Map advanced config fields to FormData. */
function mapAdvancedFields(cfg: any, prev: FormData): Partial<FormData> {
  return {
    engine: cfg.advanced?.engine || prev.engine,
    enableMultithreading: cfg.advanced?.enable_multithreading ?? prev.enableMultithreading,
    checkpointFrequency: cfg.advanced?.checkpoint_frequency || prev.checkpointFrequency,
    memoryLimitGB: cfg.advanced?.memory_limit_gb ?? prev.memoryLimitGB,
    logLevel: cfg.advanced?.log_level || prev.logLevel,
    strictValidation: cfg.advanced?.strict_validation ?? prev.strictValidation,
  };
}

/** Apply all config sections to produce updated FormData. */
export function applyConfigToFormData(cfg: any, prev: FormData): FormData {
  return {
    ...prev,
    ...mapSimulationFields(cfg, prev),
    ...mapCompensationFields(cfg, prev),
    ...mapNewHireFields(cfg, prev),
    ...mapDCPlanEnrollmentFields(cfg, prev),
    ...mapDCPlanMatchFields(cfg, prev),
    ...mapDCPlanCoreFields(cfg, prev),
    ...mapDCPlanEscalationFields(cfg, prev),
    ...participantBehaviorFormFields(cfg.dc_plan ?? {}, prev),
    ...mapAdvancedFields(cfg, prev),
  };
}

// --- Validation helpers (used by save handler) ---

function convertRateToPercent(value: number | null | undefined, fallback: number): number {
  if (value != null && value <= 1) return value * 100;
  return value ?? fallback;
}

function validateBandsClient(bands: Band[], bandType: 'age' | 'tenure'): BandValidationError[] {
  const errors: BandValidationError[] = [];
  if (bands.length === 0) {
    errors.push({ band_type: bandType, error_type: 'coverage', message: 'At least one band is required', band_ids: [] });
    return errors;
  }
  const sortedBands = [...bands].sort((a, b) => a.min_value - b.min_value);
  if (sortedBands[0].min_value !== 0) {
    errors.push({ band_type: bandType, error_type: 'coverage', message: `First band must start at 0, but starts at ${sortedBands[0].min_value}`, band_ids: [sortedBands[0].band_id] });
  }
  for (let i = 0; i < sortedBands.length; i++) {
    const band = sortedBands[i];
    if (band.max_value <= band.min_value) {
      errors.push({ band_type: bandType, error_type: 'invalid_range', message: `Band '${band.band_label}' has invalid range: max (${band.max_value}) must be > min (${band.min_value})`, band_ids: [band.band_id] });
    }
    if (i < sortedBands.length - 1) {
      const nextBand = sortedBands[i + 1];
      if (band.max_value < nextBand.min_value) {
        errors.push({ band_type: bandType, error_type: 'gap', message: `Gap detected between bands: ${band.max_value} to ${nextBand.min_value}`, band_ids: [band.band_id, nextBand.band_id] });
      }
      if (band.max_value > nextBand.min_value) {
        errors.push({ band_type: bandType, error_type: 'overlap', message: `Overlap detected between bands at value ${nextBand.min_value}`, band_ids: [band.band_id, nextBand.band_id] });
      }
    }
  }
  return errors;
}

function validatePromotionHazardConfigFn(config: PromotionHazardConfig): string[] {
  const errors: string[] = [];
  const baseRatePercent = config.base.base_rate * 100;
  const dampenerPercent = config.base.level_dampener_factor * 100;
  if (baseRatePercent < 0 || baseRatePercent > 100) errors.push('Base rate must be between 0% and 100%');
  if (dampenerPercent < 0 || dampenerPercent > 100) errors.push('Level dampener must be between 0% and 100%');
  for (const m of config.age_multipliers) {
    if (m.multiplier < 0) errors.push(`Age multiplier for band '${m.age_band}' must be non-negative`);
  }
  for (const m of config.tenure_multipliers) {
    if (m.multiplier < 0) errors.push(`Tenure multiplier for band '${m.tenure_band}' must be non-negative`);
  }
  return errors;
}

// --- Provider ---

interface LoadedForm {
  form: FormData;
  variables: ConfigPreview['engine_variables'];
  resolved: boolean;
}

/** Build the editor form for a config exactly as Studio displays it on load:
 * workspace base, then overrides, then engine-resolved values (several controls
 * are only hydrated from the resolved engine variables), census and rate modes.
 */
async function loadFormFromConfig(
  workspaceId: string, overrides: Record<string, any> | undefined, base: Record<string, any>, isScenario: boolean,
): Promise<LoadedForm> {
  const raw = overrides ?? base;
  let form = applyConfigToFormData(overrides ?? {}, applyConfigToFormData(base, DEFAULT_FORM_DATA));
  let variables: ConfigPreview['engine_variables'] = {};
  let resolved = true;
  try {
    variables = (await previewConfiguration(workspaceId, raw, isScenario ? 'scenario' : 'workspace')).engine_variables;
    form = applyResolvedFormData(variables, form);
  } catch {
    resolved = false;
  }
  const censusFields = await resolveCensusFields(overrides, base, path => validateFilePath(workspaceId, path));
  form = {
    ...form,
    ...censusFields,
    dcVoluntaryEnrollmentMode: enrollmentRateMode(raw, 'voluntary_enrollment_rate'),
    dcNewHireOptOutMode: enrollmentRateMode(raw, 'new_hire_opt_out_rate'),
  };
  // Read last: the existing-employee design must match the finished form to be editable.
  const dcGrandfather = grandfatheredDesignFromConfig(mergedDesignConfig(base, overrides), form);
  return { form: { ...form, dcGrandfather }, variables, resolved };
}

/** Raw config plus the editor state it produced; saves apply form edits onto it. */
export interface EditBaseline {
  config: Record<string, any>;
  form: FormData;
  promotionHazardConfig: PromotionHazardConfig | null;
  bandConfig: BandConfig | null;
}

/** Apply only what changed in the editor since `baseline` onto its raw config. */
export function draftFromBaseline(
  baseline: EditBaseline,
  current: Omit<EditBaseline, 'config'>,
  target: { isScenario: boolean; workspacePath?: string; inheritedHirePayRatio?: unknown },
  variables: ConfigPreview['engine_variables'],
): Record<string, any> {
  const before = buildConfigPayload(baseline.form, baseline.promotionHazardConfig, baseline.bandConfig, target);
  const after = buildConfigPayload(current.form, current.promotionHazardConfig, current.bandConfig, target);
  const edited = applyConfigEdits(baseline.config, before, after) as Record<string, any>;
  const withEligibility = preserveDisplayedMatchEligibility(edited, before, after, variables);
  const synced = synchronizeCompensationAliases(withEligibility, before, after);
  return dropHirePayRatioWithoutSharedScale(synced, after, target.inheritedHirePayRatio);
}

/** Seed configs (promotion hazard, bands) from a scenario's merged config. */
function seedConfigsFrom(merged: Record<string, any>): Pick<EditBaseline, 'promotionHazardConfig' | 'bandConfig'> {
  const ph = merged.promotion_hazard;
  return {
    promotionHazardConfig: ph ? {
      base: { base_rate: ph.base_rate, level_dampener_factor: ph.level_dampener_factor },
      age_multipliers: ph.age_multipliers || [],
      tenure_multipliers: ph.tenure_multipliers || [],
    } : null,
    bandConfig: merged.age_bands && merged.tenure_bands
      ? { age_bands: merged.age_bands, tenure_bands: merged.tenure_bands } : null,
  };
}

const UNRESOLVED_WARNING = 'Engine settings could not be resolved. Stored editor values are shown; correct the configuration and review it before saving.';

interface ConfigProviderProps {
  activeWorkspace: Workspace;
  scenarioId: string | undefined;
  children: React.ReactNode;
}

export function ConfigProvider({ activeWorkspace, scenarioId, children }: ConfigProviderProps) {
  // Core form state
  const [formData, setFormData] = useState<FormData>(DEFAULT_FORM_DATA);
  const [savedFormData, setSavedFormData] = useState<FormData | null>(null);

  // Current scenario
  const [currentScenario, setCurrentScenario] = useState<Scenario | null>(null);
  const [scenarioLoading, setScenarioLoading] = useState(!!scenarioId);
  const [configLoadError, setConfigLoadError] = useState(false);

  // Seed config state
  const [promotionHazardConfig, setPromotionHazardConfig] = useState<PromotionHazardConfig | null>(null);
  const [savedPromotionHazardConfig, setSavedPromotionHazardConfig] = useState<PromotionHazardConfig | null>(null);
  const [bandConfig, setBandConfig] = useState<BandConfig | null>(null);
  const [savedBandConfig, setSavedBandConfig] = useState<BandConfig | null>(null);

  // Save status
  const [saveStatus, setSaveStatus] = useState<'idle' | 'saving' | 'success' | 'error'>('idle');
  const [saveMessage, setSaveMessage] = useState('');
  const savePending = useRef(false);
  const saveResetTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const latestConfig = useRef({ formData, promotionHazardConfig, bandConfig });
  latestConfig.current = { formData, promotionHazardConfig, bandConfig };

  // Fresh workspace base_config fetched from the API. The activeWorkspace prop is
  // cached in Layout state from app startup, so changes made after the workspace
  // loaded (e.g. importing a census file) would otherwise be invisible here — and a
  // subsequent Save would clobber them with stale values.
  const [freshBaseConfig, setFreshBaseConfig] = useState<Record<string, any> | null>(null);
  const originalConfig = useRef<Record<string, any>>(scenarioId ? {} : structuredClone(activeWorkspace.base_config ?? {}));
  const [resolutionWarning, setResolutionWarning] = useState('');
  const [resolvedEngineVariables, setResolvedEngineVariables] = useState<ConfigPreview['engine_variables']>({});
  // Set by "Copy from Scenario" until the next save/reload: the copied scenario's raw
  // overrides and the form they produced. Saving edits on top of this baseline keeps
  // settings the form doesn't model and drops the target's own overrides.
  const [copyBaseline, setEditBaseline] = useState<EditBaseline | null>(null);

  // --- useEffect 0: Refetch workspace base_config so the form reflects current state ---
  useEffect(() => {
    if (!activeWorkspace?.id) return;
    setFreshBaseConfig(null);
    let cancelled = false;
    getWorkspace(activeWorkspace.id)
      .then((ws) => {
        if (!cancelled) setFreshBaseConfig(ws.base_config ?? activeWorkspace.base_config ?? {});
      })
      .catch((err) => {
        console.error('Failed to refresh workspace config; falling back to cached copy:', err);
        if (!cancelled) setFreshBaseConfig(activeWorkspace.base_config ?? {});
      });
    return () => { cancelled = true; };
    // Also depend on the census path: an import during an already-loaded session
    // updates base_config (via refreshActiveWorkspace) without changing the workspace
    // id, so re-running here is what re-hydrates censusDataPath for the Config form.
  }, [activeWorkspace?.id, extractCensusPath(activeWorkspace?.base_config)]);

  // --- useEffect 1: Load scenario config overlay ---
  useEffect(() => {
    if (freshBaseConfig === null || !activeWorkspace?.id) return;
    let cancelled = false;
    const loadScenario = async () => {
      setScenarioLoading(true);
      setConfigLoadError(false);
      setResolutionWarning('');
      setResolvedEngineVariables({});
      try {
        const scenario = scenarioId ? await getScenario(activeWorkspace.id, scenarioId) : null;
        const overrides = scenario?.config_overrides;
        const loaded = await loadFormFromConfig(activeWorkspace.id, overrides, freshBaseConfig, !!scenarioId);
        if (cancelled) return;
        setResolvedEngineVariables(loaded.variables);
        if (!loaded.resolved) setResolutionWarning(UNRESOLVED_WARNING);
        setCurrentScenario(scenario);
        originalConfig.current = structuredClone(overrides ?? freshBaseConfig);
        setEditBaseline(null);
        setFormData(loaded.form);
        setSavedFormData({ ...loaded.form });
      } catch (err) {
        console.error('Failed to load scenario:', err);
        if (!cancelled) {
          setConfigLoadError(true);
          setFormData(prev => ({ ...prev, censusDataStatus: 'error' }));
        }
      } finally {
        if (!cancelled) setScenarioLoading(false);
      }
    };
    loadScenario();
    return () => { cancelled = true; };
  }, [scenarioId, activeWorkspace?.id, freshBaseConfig]);

  // --- useEffect 3: Load seed configs (bands + promotion hazard) ---
  useEffect(() => {
    const loadSeedConfigs = async () => {
      if (!activeWorkspace?.id) return;
      try {
        if (scenarioId) {
          const { promotionHazardConfig: phConfig, bandConfig: bc } = seedConfigsFrom(await getScenarioConfig(activeWorkspace.id, scenarioId));
          if (phConfig) {
            setPromotionHazardConfig(phConfig);
            setSavedPromotionHazardConfig(structuredClone(phConfig));
          }
          if (bc) {
            setBandConfig(bc);
            setSavedBandConfig(structuredClone(bc));
          }
        } else {
          const [bandCfg, phCfg] = await Promise.all([
            getBandConfigs(activeWorkspace.id),
            getPromotionHazardConfig(activeWorkspace.id),
          ]);
          setBandConfig(bandCfg);
          setSavedBandConfig(JSON.parse(JSON.stringify(bandCfg)));
          setPromotionHazardConfig(phCfg);
          setSavedPromotionHazardConfig(JSON.parse(JSON.stringify(phCfg)));
        }
      } catch (error) {
        console.error('Failed to load seed configurations:', error);
      }
    };
    loadSeedConfigs();
  }, [activeWorkspace?.id, scenarioId]);

  // --- useEffect 5: beforeunload warning ---
  const isDirty = useMemo(() => {
    if (!savedFormData) return false;
    const formDirty = JSON.stringify(formData) !== JSON.stringify(savedFormData);
    const promotionHazardDirty = JSON.stringify(promotionHazardConfig) !== JSON.stringify(savedPromotionHazardConfig);
    const bandDirty = JSON.stringify(bandConfig) !== JSON.stringify(savedBandConfig);
    return formDirty || promotionHazardDirty || bandDirty || copyBaseline !== null;
  }, [formData, savedFormData, promotionHazardConfig, savedPromotionHazardConfig, bandConfig, savedBandConfig, copyBaseline]);

  useEffect(() => {
    const handleBeforeUnload = (e: BeforeUnloadEvent) => {
      if (isDirty) {
        e.preventDefault();
      }
    };
    window.addEventListener('beforeunload', handleBeforeUnload);
    return () => window.removeEventListener('beforeunload', handleBeforeUnload);
  }, [isDirty]);

  // --- dirtySections ---
  const dirtySections = useMemo(() => {
    if (!savedFormData) return new Set<string>();
    const dirty = new Set<string>();

    if (formData.name !== savedFormData.name ||
        formData.startYear !== savedFormData.startYear ||
        formData.endYear !== savedFormData.endYear ||
        formData.seed !== savedFormData.seed ||
        formData.targetGrowthRate !== savedFormData.targetGrowthRate) {
      dirty.add('simulation');
    }
    if (formData.censusDataPath !== savedFormData.censusDataPath) {
      dirty.add('datasources');
    }
    if (formData.targetCompensationGrowth !== savedFormData.targetCompensationGrowth ||
        formData.meritBudget !== savedFormData.meritBudget ||
        formData.colaRate !== savedFormData.colaRate ||
        formData.raiseBudgetEnabled !== savedFormData.raiseBudgetEnabled ||
        formData.raiseBudget !== savedFormData.raiseBudget ||
        formData.raiseCoverage !== savedFormData.raiseCoverage ||
        formData.promoIncrease !== savedFormData.promoIncrease ||
        formData.promoDistributionRange !== savedFormData.promoDistributionRange ||
        formData.promoBudget !== savedFormData.promoBudget ||
        formData.promoRateMultiplier !== savedFormData.promoRateMultiplier ||
        JSON.stringify(formData.minimumWage) !== JSON.stringify(savedFormData.minimumWage)) {
      dirty.add('compensation');
    }
    if (formData.newHireStrategy !== savedFormData.newHireStrategy ||
        formData.targetPercentile !== savedFormData.targetPercentile ||
        formData.newHireCompVariance !== savedFormData.newHireCompVariance ||
        formData.marketScenario !== savedFormData.marketScenario ||
        formData.sharedPayScale !== savedFormData.sharedPayScale ||
        formData.hirePayRatioPercent !== savedFormData.hirePayRatioPercent ||
        JSON.stringify(formData.newHireAgeDistribution) !== JSON.stringify(savedFormData.newHireAgeDistribution) ||
        JSON.stringify(formData.jobLevelCompensation) !== JSON.stringify(savedFormData.jobLevelCompensation) ||
        JSON.stringify(formData.levelMarketAdjustments) !== JSON.stringify(savedFormData.levelMarketAdjustments)) {
      dirty.add('newhire');
    }
    if (formData.totalTerminationRate !== savedFormData.totalTerminationRate ||
        formData.newHireTerminationRate !== savedFormData.newHireTerminationRate) {
      dirty.add('turnover');
    }
    if (JSON.stringify(formData.acquisitions) !== JSON.stringify(savedFormData.acquisitions)) {
      dirty.add('workforce');
    }
    if (hasDcPlanChanges(formData, savedFormData)) {
      dirty.add('dcplan');
    }
    if (formData.engine !== savedFormData.engine ||
        formData.enableMultithreading !== savedFormData.enableMultithreading ||
        formData.checkpointFrequency !== savedFormData.checkpointFrequency ||
        formData.memoryLimitGB !== savedFormData.memoryLimitGB ||
        formData.logLevel !== savedFormData.logLevel ||
        formData.strictValidation !== savedFormData.strictValidation) {
      dirty.add('advanced');
    }
    if (JSON.stringify(promotionHazardConfig) !== JSON.stringify(savedPromotionHazardConfig)) {
      dirty.add('compensation');
    }
    if (JSON.stringify(bandConfig) !== JSON.stringify(savedBandConfig)) {
      dirty.add('segmentation');
    }
    return dirty;
  }, [formData, savedFormData, promotionHazardConfig, savedPromotionHazardConfig, bandConfig, savedBandConfig]);

  // --- Handlers ---
  const handleChange = useCallback((e: React.ChangeEvent<HTMLInputElement | HTMLSelectElement>) => {
    const { name, value, type } = e.target;
    setFormData(prev => ({
      ...prev,
      ...(name.startsWith('dcReenrollmentSweep') ? { dcReenrollmentSweepEdited: true } : {}),
      ...(['dcReenrollmentSweepMethod', 'dcReenrollmentSweepIncludeNonContributors', 'dcReenrollmentSweepIncludeBelowDefault', 'dcReenrollmentSweepIncludeBelowAipCap', 'dcReenrollmentSweepDeclineProbability'].includes(name) ? { dcReenrollmentSweepOptionsEdited: true } : {}),
      [name]: type === 'checkbox' ? (e.target as HTMLInputElement).checked : value
    }));
  }, []);

  const inputProps = useCallback((name: string) => ({
    name,
    value: (formData as any)[name],
    onChange: handleChange,
  }), [formData, handleChange]);

  const buildDraftConfig = useCallback(() => {
    const current = latestConfig.current;
    const minimumWageProblems = minimumWageSaveErrors(
      current.formData.minimumWage, Number(current.formData.startYear), Number(current.formData.endYear),
    );
    if (minimumWageProblems.length) throw new Error(minimumWageProblems.join(' '));
    const acquisitionProblems = acquisitionSaveErrors(
      current.formData.acquisitions, Number(current.formData.startYear), Number(current.formData.endYear),
    );
    if (acquisitionProblems.length) throw new Error(acquisitionProblems.join(' '));
    if (current.formData.dcAutoEnroll) {
      const errors = validateBelowDefaultSettings(current.formData);
      if (errors.length) throw new Error(errors.join(' '));
    }
    if (current.formData.dcEasyEnrollEnabled) {
      const errors = validateEasyEnrollSettings(current.formData);
      if (errors.length) throw new Error(errors.join(' '));
    }
    if (current.formData.dcDeferralRateChangesEnabled) {
      const errors = validateDeferralRateChangeSettings(current.formData);
      if (errors.length) throw new Error(errors.join(' '));
    }
    const designErrors = grandfatheredDesignErrors(current.formData, inheritedDesignIds(freshBaseConfig ?? {}, !!scenarioId));
    if (designErrors.length) throw new Error(designErrors.join(' '));
    const target = {
      isScenario: !!scenarioId, workspacePath: extractCensusPath(freshBaseConfig),
      inheritedHirePayRatio: scenarioId ? freshBaseConfig?.new_hire?.hire_pay_ratio : undefined,
    };
    const baseline = copyBaseline ?? {
      config: originalConfig.current, form: savedFormData ?? formData,
      promotionHazardConfig: savedPromotionHazardConfig, bandConfig: savedBandConfig,
    };
    return draftFromBaseline(baseline, {
      form: current.formData, promotionHazardConfig: current.promotionHazardConfig, bandConfig: current.bandConfig,
    }, target, resolvedEngineVariables);
  }, [scenarioId, freshBaseConfig, savedFormData, formData, savedPromotionHazardConfig, savedBandConfig, resolvedEngineVariables, copyBaseline]);

  const copyScenarioConfig = useCallback(async (sourceId: string) => {
    if (freshBaseConfig === null) throw new Error('Configuration is still loading.');
    const [source, merged] = await Promise.all([
      getScenario(activeWorkspace.id, sourceId),
      getScenarioConfig(activeWorkspace.id, sourceId),
    ]);
    const overrides = source.config_overrides ?? {};
    const loaded = await loadFormFromConfig(activeWorkspace.id, overrides, freshBaseConfig, true);
    const seeds = seedConfigsFrom(merged);
    setEditBaseline({ config: structuredClone(overrides), form: loaded.form, ...seeds });
    setResolvedEngineVariables(loaded.variables);
    setResolutionWarning(loaded.resolved ? '' : UNRESOLVED_WARNING);
    setFormData(loaded.form);
    if (seeds.promotionHazardConfig) setPromotionHazardConfig(seeds.promotionHazardConfig);
    if (seeds.bandConfig) setBandConfig(seeds.bandConfig);
  }, [activeWorkspace.id, freshBaseConfig]);

  const handleSaveConfig = useCallback(async () => {
    if (!validateNumericInputs()) return false;
    if (scenarioLoading || configLoadError || freshBaseConfig === null || savedFormData === null) {
      setSaveStatus('error');
      setSaveMessage('Wait for configuration to load, or reload the page if loading failed.');
      return false;
    }
    if (savePending.current) return false;
    savePending.current = true;
    if (saveResetTimer.current) clearTimeout(saveResetTimer.current);
    setSaveStatus('saving');
    setSaveMessage('Saving configuration...');

    try {
      // Commit inputs that buffer edits until blur before reading the payload.
      flushSync(() => {
        if (document.activeElement instanceof HTMLElement) document.activeElement.blur();
      });
      const { formData, promotionHazardConfig, bandConfig } = latestConfig.current;
      const savedSnapshot = JSON.stringify(latestConfig.current);
      const startYear = Number(formData.startYear);
      const endYear = Number(formData.endYear);
      if (!String(formData.startYear).trim() || !String(formData.endYear).trim()
        || !Number.isInteger(startYear) || !Number.isInteger(endYear)) {
        throw new Error('Start year and end year must be whole years.');
      }
      if (endYear < startYear) {
        throw new Error('End year must be greater than or equal to start year.');
      }
      if (Number(formData.dcEligibilityMonths) !== Number(savedFormData.dcEligibilityMonths)
        && (!Number.isInteger(Number(formData.dcEligibilityMonths)) || Number(formData.dcEligibilityMonths) < 0)) {
        throw new Error('Enter a nonnegative whole number of modeled eligibility months. Each month equals 30 days.');
      }
      for (const [mode, rate] of [
        [formData.dcVoluntaryEnrollmentMode, formData.dcVoluntaryEnrollmentRate],
        [formData.dcNewHireOptOutMode, formData.dcNewHireOptOutRate],
      ]) {
        if (mode === 'specified' && (rate === '' || !Number.isFinite(Number(rate)) || Number(rate) < 0 || Number(rate) > 100)) {
          throw new Error('Specified enrollment rates must be percentages from 0 to 100.');
        }
      }
      const configPayload = buildDraftConfig();

      // Validate seed configs before save
      if (promotionHazardConfig) {
        const hazardErrors = validatePromotionHazardConfigFn(promotionHazardConfig);
        if (hazardErrors.length > 0) {
          setSaveStatus('error');
          setSaveMessage(hazardErrors.join('; '));
          return false;
        }
      }
      if (bandConfig) {
        const ageErrors = validateBandsClient(bandConfig.age_bands, 'age');
        const tenureErrors = validateBandsClient(bandConfig.tenure_bands, 'tenure');
        const allBandErrors = [...ageErrors, ...tenureErrors];
        if (allBandErrors.length > 0) {
          setSaveStatus('error');
          setSaveMessage(allBandErrors.map(e => e.message).join('; '));
          return false;
        }
      }
      if (promotionHazardConfig && bandConfig) {
        const mismatches = hazardBandMismatches(promotionHazardConfig, bandConfig);
        if (mismatches.length > 0) {
          setSaveStatus('error');
          setSaveMessage(`Promotion hazard rows do not match the bands: ${mismatches.join('; ')}. Under Promotion Hazard, choose "Match rows to bands", then check the multipliers.`);
          return false;
        }
      }

      if (currentScenario && scenarioId) {
        await updateScenario(activeWorkspace.id, scenarioId, { config_overrides: configPayload });
      } else {
        await apiUpdateWorkspace(activeWorkspace.id, { base_config: configPayload });
      }

      try {
        const resolved = await previewConfiguration(activeWorkspace.id, configPayload, scenarioId ? 'scenario' : 'workspace');
        setResolvedEngineVariables(resolved.engine_variables);
        setResolutionWarning('');
      } catch {
        setResolvedEngineVariables({});
        setResolutionWarning('Saved configuration could not be resolved. Reload to refresh the engine settings.');
      }

      originalConfig.current = structuredClone(configPayload);
      setEditBaseline(null);
      setSavedFormData({ ...formData });
      if (promotionHazardConfig) {
        setSavedPromotionHazardConfig(JSON.parse(JSON.stringify(promotionHazardConfig)));
      }
      if (bandConfig) {
        setSavedBandConfig(JSON.parse(JSON.stringify(bandConfig)));
      }

      if (JSON.stringify(latestConfig.current) !== savedSnapshot) {
        setSaveStatus('error');
        setSaveMessage('Configuration changed while saving. Save the latest changes before running.');
        return false;
      }
      setSaveStatus('success');
      setSaveMessage('Configuration saved successfully!');
      saveResetTimer.current = setTimeout(() => { setSaveStatus('idle'); setSaveMessage(''); }, 3000);
      return true;
    } catch (error) {
      setSaveStatus('error');
      setSaveMessage(error instanceof Error ? error.message : 'Failed to save configuration');
      return false;
    } finally {
      savePending.current = false;
    }
  }, [currentScenario, scenarioId, activeWorkspace, freshBaseConfig, scenarioLoading, configLoadError, savedFormData, buildDraftConfig]);

  const value = useMemo<ConfigContextType>(() => ({
    resolutionWarning, resolvedEngineVariables,
    formData, setFormData, savedFormData,
    promotionHazardConfig, setPromotionHazardConfig, savedPromotionHazardConfig,
    bandConfig, setBandConfig, savedBandConfig,
    dirtySections, isDirty,
    handleSaveConfig, saveStatus, saveMessage, copyScenarioConfig,
    handleChange, inputProps,
    activeWorkspace, currentScenario, scenarioId, scenarioLoading,
    originalConfig: originalConfig.current, workspaceConfig: freshBaseConfig ?? {}, buildDraftConfig,
  }), [
    resolutionWarning, resolvedEngineVariables,
    formData, savedFormData,
    promotionHazardConfig, savedPromotionHazardConfig,
    bandConfig, savedBandConfig,
    dirtySections, isDirty,
    handleSaveConfig, saveStatus, saveMessage, copyScenarioConfig,
    handleChange, inputProps,
    activeWorkspace, currentScenario, scenarioId, scenarioLoading,
    freshBaseConfig, buildDraftConfig,
  ]);

  return <ConfigContext.Provider value={value}>{children}</ConfigContext.Provider>;
}
