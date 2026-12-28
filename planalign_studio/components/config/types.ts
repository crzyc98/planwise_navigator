// Shared TypeScript types for ConfigStudio section components
// Extracted from ConfigStudio.tsx lines 8-18 and formData shape

import type { components } from '../../services/api.generated';

export type EscalationMode = NonNullable<components['schemas']['StudioDCPlanConfig']['escalation_mode']>;
// Same row contracts as the API, with rates/shares/weights displayed as percents.
// pp remains a whole number of percentage points in both the UI and API.
export type BelowDefaultTier = components['schemas']['BelowDefaultTier'];
export type DeferralChangeStep = components['schemas']['DeferralChangeStep'];
export type DeferralChangeShare = components['schemas']['DeferralChangeShare'];
export type BelowDefaultStep = DeferralChangeStep;
export type EasyEnrollPackage = components['schemas']['EasyEnrollPackage'];

export interface MatchTier {
  deferralMin: number;
  deferralMax: number;
  matchRate: number;
}

export interface MatchTemplate {
  name: string;
  tiers: MatchTier[];
  isSafeHarbor: boolean;
}

export interface AgeDistributionRow {
  age: number;
  weight: number;
  description: string;
}

export interface JobLevelCompRow {
  level: number;
  name: string;
  minComp: number;
  maxComp: number;
}

/** A minimum wage step (compensation.minimum_wage): a new hourly minimum from a date. */
export interface MinimumWageRow {
  /** Client-only React key, assigned on create or load; never saved. */
  rowKey: string;
  hourlyRate: number;
  effectiveDate: string;
}

/** How an acquired group's pay is set: like staff, a percent of staff pay, or an amount. */
export type AcquisitionPay =
  | { kind: 'mirror' }
  | { kind: 'relative'; percentOfStaff: number }
  | { kind: 'amount'; averagePay: number };

/** A group that joins on a date (workforce.acquisitions); id is the saved key. */
export interface AcquisitionRow {
  /** Client-only React key, assigned on create or load; never saved. */
  rowKey: string;
  id: string;
  name: string;
  headcount: number;
  effectiveDate: string;
  // Plan settings (#1227)
  serviceCredit: 'prior_service' | 'acquisition_date';
  planEntry: 'acquisition_date' | 'waiting_period';
  /** #1329: full_year meets the match and core hours rule in the join year. */
  joinYearHoursCredit: 'none' | 'full_year';
  /** Percents; both null sends members through auto-enrollment like new hires. */
  startingParticipationPct: number | null;
  startingDeferralPct: number | null;
  // Who they are (#1228); null mirrors existing staff
  pay: AcquisitionPay;
  averageAge: number | null;
  averageService: number | null;
  /** Saved keys Studio does not edit, written back unchanged. */
  extra: Record<string, unknown>;
}

export interface LevelMarketAdjustmentRow {
  level: number;
  adjustment: number;
}

export interface TenureMatchTier {
  minYears: number;
  maxYears: number | null;
  matchRate: number;
  maxDeferralPct: number;
}

export interface PointsMatchTier {
  minPoints: number;
  maxPoints: number | null;
  matchRate: number;
  maxDeferralPct: number;
}

// Feature 099: tenure-graded multi-tier match — each band carries its own
// ordered, cumulative deferral-rate tier list (reuses MatchTier's
// deferralMin/deferralMax/matchRate shape), superseding the single-tier
// TenureMatchTier above.
export interface TenureGradedBand {
  minYears: number;
  maxYears: number | null;
  tiers: MatchTier[];
}

export interface CoreGradedTier {
  serviceYearsMin: number;
  serviceYearsMax: number | null;
  rate: number;
}

export interface PointsCoreTier {
  minPoints: number;
  maxPoints: number | null;
  rate: number;
}

export interface AgeCoreTier {
  minAge: number;
  maxAge: number | null;
  rate: number;
}

// Age x income segments used to assign a starting deferral rate to voluntary
// enrollees. Boundaries live in the engine (int_voluntary_enrollment_decision.sql);
// these labels only describe them.
export const DEFERRAL_AGE_SEGMENTS = [
  { key: 'young', label: 'Young', range: '< 31' },
  { key: 'mid_career', label: 'Mid-Career', range: '31-45' },
  { key: 'mature', label: 'Mature', range: '46-55' },
  { key: 'senior', label: 'Senior', range: '56+' },
] as const;

export const DEFERRAL_INCOME_SEGMENTS = [
  { key: 'low', label: 'Low', range: '< $50k' },
  { key: 'moderate', label: 'Moderate', range: '$50k-$100k' },
  { key: 'high', label: 'High', range: '$100k-$200k' },
  { key: 'executive', label: 'Executive', range: '$200k+' },
] as const;

export type DeferralAgeSegment = (typeof DEFERRAL_AGE_SEGMENTS)[number]['key'];
export type DeferralIncomeSegment = (typeof DEFERRAL_INCOME_SEGMENTS)[number]['key'];
export type DeferralSegmentKey = `${DeferralAgeSegment}_${DeferralIncomeSegment}`;

/** Percent values (0-100) keyed by segment. Converted to decimals on save. */
export type VoluntaryDeferralBaseRates = Record<DeferralSegmentKey, number>;

export type CoreIntegrationLevelMode =
  | 'ss_wage_base'
  | 'percent_of_ss_wage_base'
  | 'fixed_dollar';

export type EntryDateFrequency =
  | 'immediate'
  | 'monthly'
  | 'quarterly'
  | 'semi_annual'
  | 'annual';

export type EntryHoursPeriod = 'annual' | 'cumulative';

export interface HoursDistributionRow {
  annualHours: number;
  weight: number;
  payFactor: number;
  label: string;
}

export interface FormData {
  // Data Sources
  censusDataPath: string;
  censusDataStatus: string;
  censusDataSource?: 'workspace' | 'scenario';
  censusRowCount: number;
  censusLastModified: string;

  // Simulation
  name: string;
  startYear: number;
  endYear: number;
  seed: number;
  targetGrowthRate: number;

  // Compensation
  targetCompensationGrowth: number;
  meritBudget: number;
  colaRate: number;
  raiseBudgetEnabled: boolean;
  raiseBudget: number;
  raiseCoverage: number;
  promoIncrease: number;
  promoDistributionRange: number;
  promoBudget: number;
  promoRateMultiplier: number;
  minimumWage: MinimumWageRow[];

  // New Hire
  newHireStrategy: string;
  targetPercentile: number;
  newHireCompVariance: number;
  newHireAgeDistribution: AgeDistributionRow[];
  jobLevelCompensation: JobLevelCompRow[];
  sharedPayScale: boolean;
  hirePayRatioPercent: number | null;
  newHireSalaryGrowthPercent: number;
  marketScenario: string;
  levelMarketAdjustments: LevelMarketAdjustmentRow[];
  partTimeNewHirePct: number;
  newHireHoursDistribution: HoursDistributionRow[];
  scaleNewHirePayByHours: boolean;
  matchReplacementHours: boolean;

  // Turnover
  totalTerminationRate: number;
  newHireTerminationRate: number;
  acquisitions: AcquisitionRow[];

  // DC Plan - Basic
  dcEligibilityMonths: number;
  dcEligibilityEntryDateFrequency: EntryDateFrequency;
  dcAutoEnroll: boolean;
  dcReenrollmentSweepEnabled: boolean;
  dcReenrollmentSweepIntervalYears: number;
  dcReenrollmentSweepFirstYear: string;
  dcReenrollmentSweepEdited: boolean;
  dcReenrollmentSweepOptionsEdited: boolean;
  dcReenrollmentSweepOptionsPresent: string[];
  dcReenrollmentSweepMethod: 'enroll_at_default' | 'into_aip';
  dcReenrollmentSweepIncludeNonContributors: boolean;
  dcReenrollmentSweepIncludeBelowDefault: boolean;
  dcReenrollmentSweepIncludeBelowAipCap: boolean;
  dcReenrollmentSweepDeclineProbability: number;
  dcDefaultDeferral: number;
  dcMatchTemplate: string;
  dcMatchTiers: MatchTier[];
  dcMatchMode: string;
  dcTenureMatchTiers: TenureMatchTier[];
  dcPointsMatchTiers: PointsMatchTier[];
  dcTenureGradedBands: TenureGradedBand[];
  dcAutoEscalation: boolean;
  dcEscalationRate: number;
  dcEscalationCap: number;
  dcEscalationMode: EscalationMode;
  dcEscalationSignupProbability: number; // percent (0-100)
  dcBelowDefaultShareTiers: BelowDefaultTier[];
  dcBelowDefaultSteps: BelowDefaultStep[];
  dcEasyEnrollEnabled: boolean;
  dcEasyEnrollShareWithoutAutoEnrollment: number;
  dcEasyEnrollShareWithAutoEnrollment: number;
  dcEasyEnrollPackages: EasyEnrollPackage[];
  dcEasyEnrollEscalationCap: number;
  dcDeferralRateChangesEnabled: boolean;
  dcDeferralRateChangesWithEscalationIncreaseProbability: number;
  dcDeferralRateChangesWithEscalationDecreaseProbability: number;
  dcDeferralRateChangesWithoutEscalationIncreaseProbability: number;
  dcDeferralRateChangesWithoutEscalationDecreaseProbability: number;
  dcDeferralRateChangesIncreaseSteps: DeferralChangeStep[];
  dcDeferralRateChangesDecreaseShares: DeferralChangeShare[];
  dcDeferralRateChangesPostEscalationDecreaseWindowDays: number;
  dcDeferralRateChangesPostEscalationDecreaseLeavesEscalation: boolean;
  dcDeferralRateChangesStopProbability: number;
  dcDeferralRateChangesRestartProbability: number;

  // DC Plan - Auto-Enrollment Advanced
  dcAutoEnrollWindowDays: number;
  dcAutoEnrollOptOutGracePeriod: number;
  dcAutoEnrollScope: string;
  dcAutoEnrollHireDateCutoff: string;

  // DC Plan - Auto-Enrollment Opt-Out Rate
  dcOptOutRateTarget: number;
  dcOptOutMultipliersAge: NonNullable<components['schemas']['StudioDCPlanConfig']['opt_out_multipliers_age']>;
  dcOptOutMultipliersIncome: NonNullable<components['schemas']['StudioDCPlanConfig']['opt_out_multipliers_income']>;

  // DC Plan - New-hire enrollment rates (issue #652). Empty string = unset,
  // which keeps the demographic model. Any value is an exact percentage.
  dcVoluntaryEnrollmentRate: string;
  dcNewHireOptOutRate: string;
  dcVoluntaryEnrollmentMode?: 'inherit' | 'demographic' | 'specified';
  dcNewHireOptOutMode?: 'inherit' | 'demographic' | 'specified';
  // DC Plan - upward deferral spread, whole percentage points ('0' or '' = off)
  dcDeferralSpreadMaxLift: string;

  // DC Plan - Starting deferral rate per age x income segment, as percents
  dcVoluntaryDeferralBaseRates: VoluntaryDeferralBaseRates;

  // DC Plan - Match Magnet dial (Feature 102)
  dcMatchMagnetEnabled: boolean;
  dcMatchMagnetProbability: number; // percent (0-100)
  dcMatchMagnetDownwardEnabled: boolean;
  dcMaxVoluntaryDeferral: number;   // percent (1-100)

  // DC Plan - Match-Responsive Deferral Adjustment
  dcMatchResponseEnabled: boolean;
  dcMatchResponseUpwardParticipation: number; // percent (0-100)
  dcMatchResponseDownwardEnabled: boolean;
  dcMatchResponseDownwardParticipation: number; // percent (0-100)

  // DC Plan - Match Enable/Disable
  dcMatchEnabled: boolean;

  // DC Plan - Match Eligibility
  dcMatchMinTenureYears: number;
  dcMatchWaitingPeriodMonths: number;
  dcMatchMinimumAge: string;
  dcMatchEntryHoursThreshold: number;
  dcMatchEntryHoursPeriod: EntryHoursPeriod;
  dcMatchEntryDateFrequency: EntryDateFrequency;
  dcMatchProrateCompFromEntryDate: boolean;
  dcMatchRequireYearEndActive: boolean;
  dcMatchMinHoursAnnual: number;
  dcMatchAllowTerminatedNewHires: boolean;
  dcMatchAllowExperiencedTerminations: boolean;
  dcMatchHiredOnOrAfter: string;

  // DC Plan - Core Contribution
  dcCoreEnabled: boolean;
  dcCoreContributionRate: number;
  dcCoreStatus: string;
  dcCoreGradedSchedule: CoreGradedTier[];
  dcCorePointsSchedule: PointsCoreTier[];
  // Optional points-core service minimum: a flat rate (percent) applies until
  // whole years of service reach the minimum. Off by default.
  dcCorePointsMinServiceEnabled: boolean;
  dcCorePointsMinServiceYears: number;
  dcCorePointsPreServiceRate: number;
  dcCoreAgeSchedule: AgeCoreTier[];
  // Social Security integration (permitted disparity, §401(l)). A modifier on
  // whatever base rate dcCoreStatus resolved — not a fifth core status.
  dcCoreIntegrationEnabled: boolean;
  dcCoreIntegrationLevelMode: CoreIntegrationLevelMode;
  dcCoreIntegrationLevelValue: number | null;
  dcCoreIntegrationDisparityRate: number;
  dcCoreMinTenureYears: number;
  dcCoreWaitingPeriodMonths: number;
  dcCoreMinimumAge: string;
  dcCoreEntryHoursThreshold: number;
  dcCoreEntryHoursPeriod: EntryHoursPeriod;
  dcCoreEntryDateFrequency: EntryDateFrequency;
  dcCoreProrateCompFromEntryDate: boolean;
  dcCoreRequireYearEndActive: boolean;
  dcCoreMinHoursAnnual: number;
  dcCoreAllowTerminatedNewHires: boolean;
  dcCoreAllowExperiencedTerminations: boolean;
  dcCoreHiredOnOrAfter: string;

  // DC Plan - Auto-Escalation Advanced
  dcEscalationEffectiveDay: string;
  dcEscalationDelayYears: number;
  dcEscalationHireDateCutoff: string;

  // DC Plan - Grandfathered plan design (#646). Null until first turned on or
  // loaded from a saved two-design configuration; null emits nothing.
  dcGrandfather: GrandfatheredDesignForm | null;

  // Advanced
  engine: string;
  enableMultithreading: boolean;
  checkpointFrequency: string;
  memoryLimitGB: number;
  logLevel: string;
  strictValidation: boolean;
}

/** Form fields that make up one design's match and core formula. */
export const MATCH_FORMULA_KEYS = [
  'dcMatchMode', 'dcMatchTemplate', 'dcMatchTiers', 'dcTenureMatchTiers', 'dcPointsMatchTiers', 'dcTenureGradedBands',
] as const;
export const CORE_FORMULA_KEYS = [
  'dcCoreStatus', 'dcCoreContributionRate', 'dcCoreGradedSchedule', 'dcCorePointsSchedule', 'dcCoreAgeSchedule',
  'dcCorePointsMinServiceEnabled', 'dcCorePointsMinServiceYears', 'dcCorePointsPreServiceRate',
  'dcCoreIntegrationEnabled', 'dcCoreIntegrationLevelMode', 'dcCoreIntegrationLevelValue', 'dcCoreIntegrationDisparityRate',
] as const;
export type DesignFormula = Pick<FormData, (typeof MATCH_FORMULA_KEYS)[number] | (typeof CORE_FORMULA_KEYS)[number]>;

/**
 * Two plan designs in one run, split by hire date. Existing employees use the
 * plan-wide settings on the DC Plan page; new hires use those settings with
 * their own match and/or core formula.
 */
export interface GrandfatheredDesignForm {
  enabled: boolean;
  /** ISO date; employees hired on or after it get the new-hire design. */
  cutoff: string;
  existingDesignId: string;
  newHireDesignId: string;
  /** Drop employer match / core contribution for existing employees while keeping it enabled for new hires. */
  existingNoMatch: boolean;
  existingNoCore: boolean;
  changeMatch: boolean;
  changeCore: boolean;
  newHireFormula: DesignFormula;
  /** Loaded from saved configuration, so turning it off removes it on save. */
  savedActive: boolean;
}
