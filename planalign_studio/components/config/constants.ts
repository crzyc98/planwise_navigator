// Shared constants for ConfigStudio section components
// Extracted from ConfigStudio.tsx lines 21-64 and 205-337

import type {
  MatchTier,
  MatchTemplate,
  FormData,
  TenureGradedBand,
  VoluntaryDeferralBaseRates,
} from './types';

/** Engine contribution eligibility defaults used when nested rules are absent. */
export const ELIGIBILITY_DEFAULTS = {
  Match: {
    minimum_tenure_years: 0, minimum_hours_annual: 1000,
    require_active_at_year_end: true, allow_terminated_new_hires: false,
    allow_experienced_terminations: false,
    waiting_period_months: 0, entry_hours_threshold: 0,
    entry_hours_period: 'annual' as const, entry_date_frequency: 'immediate' as const,
    prorate_comp_from_entry_date: true,
  },
  Core: {
    minimum_tenure_years: 1, minimum_hours_annual: 1000,
    require_active_at_year_end: true, allow_terminated_new_hires: false,
    allow_experienced_terminations: false,
    waiting_period_months: 0, entry_hours_threshold: 0,
    entry_hours_period: 'annual' as const, entry_date_frequency: 'immediate' as const,
    prorate_comp_from_entry_date: true,
  },
} as const;

export const ENTRY_DATE_FREQUENCY_OPTIONS = [
  { value: 'immediate', label: 'Immediate (no entry date snapping)' },
  { value: 'monthly', label: 'Monthly (1st of month)' },
  { value: 'quarterly', label: 'Quarterly (Jan 1, Apr 1, Jul 1, Oct 1)' },
  { value: 'semi_annual', label: 'Semi-annual (Jan 1, Jul 1)' },
  { value: 'annual', label: 'Annual (Jan 1 — calendar plan year)' },
] as const;

// Helper to calculate match cap from tiers: sum of (tier_width * match_rate)
export const calculateMatchCap = (tiers: MatchTier[]): number => {
  return tiers.reduce((sum, tier) => {
    const tierWidth = (tier.deferralMax - tier.deferralMin) / 100;
    const matchRate = tier.matchRate / 100;
    return sum + (tierWidth * matchRate);
  }, 0);
};

// Feature 099: same formula as calculateMatchCap, applied to one tenure-graded band's
// own tier list — used to display each band's "max effective match %" in the editor.
export const calculateTenureGradedBandCap = (band: TenureGradedBand): number =>
  calculateMatchCap(band.tiers);

// Default starting deferral rates per age x income segment (percent). Mirrors
// enrollment.voluntary_enrollment.deferral_rates.demographic_base_rates and is shared
// between DEFAULT_FORM_DATA and the editor's reset-to-default action.
// Bounds on the upward deferral spread (percentage points). The upper bound is
// load-bearing: top segment rate (15%) + 10pp == the 25% default cap, so no
// segment can be clipped without someone lowering the cap by hand.
export const DEFERRAL_SPREAD_MIN = 0;
export const DEFERRAL_SPREAD_MAX = 10;

export const DEFAULT_VOLUNTARY_DEFERRAL_BASE_RATES: VoluntaryDeferralBaseRates = {
  young_low: 3,
  young_moderate: 3,
  young_high: 4,
  young_executive: 6,
  mid_career_low: 4,
  mid_career_moderate: 6,
  mid_career_high: 8,
  mid_career_executive: 10,
  mature_low: 5,
  mature_moderate: 8,
  mature_high: 10,
  mature_executive: 12,
  senior_low: 6,
  senior_moderate: 10,
  senior_high: 12,
  senior_executive: 15,
};

export const MATCH_TEMPLATES: Record<string, MatchTemplate> = {
  simple: {
    name: 'Simple Match',
    tiers: [{ deferralMin: 0, deferralMax: 6, matchRate: 50 }],
    isSafeHarbor: false,
  },
  tiered: {
    name: 'Tiered Match',
    tiers: [
      { deferralMin: 0, deferralMax: 3, matchRate: 100 },
      { deferralMin: 3, deferralMax: 5, matchRate: 50 },
    ],
    isSafeHarbor: false,
  },
  stretch: {
    name: 'Stretch Match',
    tiers: [{ deferralMin: 0, deferralMax: 12, matchRate: 25 }],
    isSafeHarbor: false,
  },
  safe_harbor: {
    name: 'Safe Harbor Basic',
    tiers: [
      { deferralMin: 0, deferralMax: 3, matchRate: 100 },
      { deferralMin: 3, deferralMax: 5, matchRate: 50 },
    ],
    isSafeHarbor: true,
  },
  qaca: {
    name: 'QACA Safe Harbor',
    tiers: [
      { deferralMin: 0, deferralMax: 1, matchRate: 100 },
      { deferralMin: 1, deferralMax: 6, matchRate: 50 },
    ],
    isSafeHarbor: true,
  },
};

// Simulations default to a rolling 5-year window: current year through
// current year + 5, so the UI never drifts behind the calendar.
const DEFAULT_START_YEAR = new Date().getFullYear();
const DEFAULT_END_YEAR = DEFAULT_START_YEAR + 5;

export const DEFAULT_FORM_DATA: FormData = {
  // Data Sources — empty until a real census path loads from workspace/scenario
  // config. A placeholder path here gets persisted into scenario overrides and
  // shadows the workspace census, breaking simulations.
  censusDataPath: '',
  censusDataStatus: 'missing',
  censusRowCount: 0,
  censusLastModified: '',

  // Simulation
  name: `Baseline ${DEFAULT_START_YEAR}-${DEFAULT_END_YEAR}`,
  startYear: DEFAULT_START_YEAR,
  endYear: DEFAULT_END_YEAR,
  seed: 42,
  targetGrowthRate: 3.0,

  // Compensation
  targetCompensationGrowth: 5.0,
  meritBudget: 3.5,
  colaRate: 2.0,
  raiseBudgetEnabled: true,
  raiseBudget: 5.5,
  raiseCoverage: 100,
  promoIncrease: 12.5,
  promoDistributionRange: 5.0,
  promoBudget: 1.5,
  promoRateMultiplier: 1.0,
  minimumWage: [],

  // New Hire
  newHireStrategy: 'percentile',
  targetPercentile: 50,
  newHireCompVariance: 5.0,
  newHireAgeDistribution: [
    { age: 22, weight: 0.05, description: 'Recent college graduates' },
    { age: 25, weight: 0.15, description: 'Early career' },
    { age: 28, weight: 0.20, description: 'Established early career' },
    { age: 32, weight: 0.25, description: 'Mid-career switchers' },
    { age: 35, weight: 0.15, description: 'Experienced hires' },
    { age: 40, weight: 0.10, description: 'Senior experienced' },
    { age: 45, weight: 0.08, description: 'Mature professionals' },
    { age: 50, weight: 0.02, description: 'Late career changes' },
  ],
  jobLevelCompensation: [
    { level: 1, name: 'Staff', minComp: 56000, maxComp: 80000 },
    { level: 2, name: 'Manager', minComp: 81000, maxComp: 120000 },
    { level: 3, name: 'Sr Manager', minComp: 121000, maxComp: 160000 },
    { level: 4, name: 'Director', minComp: 161000, maxComp: 300000 },
    { level: 5, name: 'VP', minComp: 275000, maxComp: 500000 },
  ],
  sharedPayScale: false,
  hirePayRatioPercent: null,
  newHireSalaryGrowthPercent: 0,
  marketScenario: 'baseline',
  levelMarketAdjustments: [
    { level: 1, adjustment: 0 },
    { level: 2, adjustment: 0 },
    { level: 3, adjustment: 0 },
    { level: 4, adjustment: 0 },
    { level: 5, adjustment: 0 },
  ],

  partTimeNewHirePct: 0.0,
  newHireHoursDistribution: [],
  scaleNewHirePayByHours: false,
  matchReplacementHours: false,

  // Turnover
  totalTerminationRate: 12.0,
  newHireTerminationRate: 25.0,
  acquisitions: [],

  // DC Plan - Basic
  dcEligibilityMonths: 3,
  dcEligibilityEntryDateFrequency: 'immediate',
  dcAutoEnroll: true,
  dcReenrollmentSweepEnabled: false,
  dcReenrollmentSweepIntervalYears: 3,
  dcReenrollmentSweepFirstYear: '',
  dcReenrollmentSweepEdited: false,
  dcReenrollmentSweepOptionsEdited: false,
  dcReenrollmentSweepOptionsPresent: [],
  dcReenrollmentSweepMethod: 'enroll_at_default',
  dcReenrollmentSweepIncludeNonContributors: true,
  dcReenrollmentSweepIncludeBelowDefault: false,
  dcReenrollmentSweepIncludeBelowAipCap: false,
  dcReenrollmentSweepDeclineProbability: 10,
  dcDefaultDeferral: 3.0,
  dcMatchTemplate: 'tiered',
  dcMatchTiers: [
    { deferralMin: 0, deferralMax: 3, matchRate: 100 },
    { deferralMin: 3, deferralMax: 5, matchRate: 50 },
  ],
  dcMatchMode: 'deferral_based',
  dcTenureMatchTiers: [],
  dcPointsMatchTiers: [],
  dcTenureGradedBands: [],
  dcAutoEscalation: true,
  dcEscalationRate: 1.0,
  dcEscalationCap: 10.0,
  dcEscalationMode: 'automatic',
  dcEscalationSignupProbability: 1,
  dcEasyEnrollEnabled: true,
  dcEasyEnrollShareWithoutAutoEnrollment: 45,
  dcEasyEnrollShareWithAutoEnrollment: 57,
  dcEasyEnrollPackages: [{ rate: 6, share: 30 }, { rate: 8, share: 50 }, { rate: 10, share: 20 }],
  dcEasyEnrollEscalationCap: 10,
  dcDeferralRateChangesEnabled: true,
  dcDeferralRateChangesWithEscalationIncreaseProbability: 8.5,
  dcDeferralRateChangesWithEscalationDecreaseProbability: 6.7,
  dcDeferralRateChangesWithoutEscalationIncreaseProbability: 8.5,
  dcDeferralRateChangesWithoutEscalationDecreaseProbability: 6.7,
  dcDeferralRateChangesIncreaseSteps: [{ pp: 1, weight: 10 }, { pp: 2, weight: 10 }, { pp: 3, weight: 15 }, { pp: 5, weight: 20 }, { pp: 7, weight: 20 }, { pp: 10, weight: 25 }],
  dcDeferralRateChangesDecreaseShares: [{ share: 25, weight: 20 }, { share: 50, weight: 25 }, { share: 75, weight: 35 }, { share: 90, weight: 20 }],
  dcDeferralRateChangesPostEscalationDecreaseWindowDays: 90,
  dcDeferralRateChangesPostEscalationDecreaseLeavesEscalation: false,
  dcDeferralRateChangesStopProbability: 1.5,
  dcDeferralRateChangesRestartProbability: 40,
  dcBelowDefaultShareTiers: [{ max_auto_enroll_default_rate: 3, share: 10 }, { max_auto_enroll_default_rate: null, share: 15 }],
  dcBelowDefaultSteps: [{ pp: 1, weight: 50 }, { pp: 2, weight: 30 }, { pp: 3, weight: 20 }],

  // DC Plan - Auto-Enrollment Advanced
  dcAutoEnrollWindowDays: 45,
  dcAutoEnrollOptOutGracePeriod: 30,
  dcAutoEnrollScope: 'new_hires_only',
  dcAutoEnrollHireDateCutoff: '2020-01-01',

  // DC Plan - Auto-Enrollment Opt-Out Rate (overall target percentage)
  dcOptOutRateTarget: 9,
  dcOptOutMultipliersAge: [{ min: 0, multiplier: 1.8 }, { min: 30, multiplier: 1.1 }, { min: 45, multiplier: 0.7 }, { min: 60, multiplier: 0.4 }],
  dcOptOutMultipliersIncome: [{ min: 0, multiplier: 1.3 }, { min: 50000, multiplier: 1 }, { min: 100000, multiplier: 0.8 }, { min: 200000, multiplier: 0.5 }],

  // DC Plan - New-hire enrollment rates (issue #652).
  // Set explicitly so a new scenario starts on the flat new-hire rates rather
  // than the engine's demographic model. Clear either field to hand that
  // decision back to the demographic rates.
  dcVoluntaryEnrollmentRate: '65',
  dcNewHireOptOutRate: '8',
  // 10pp by default. The alternative -- every enrollee in a segment on one
  // exact rate -- is never realistic. Note the engine's own default is 4, so
  // this is a Studio-only starting point, not a match.
  dcDeferralSpreadMaxLift: '10',

  // DC Plan - Starting deferral rate per age x income segment (percent).
  // Mirrors enrollment.voluntary_enrollment.deferral_rates.demographic_base_rates.
  dcVoluntaryDeferralBaseRates: { ...DEFAULT_VOLUNTARY_DEFERRAL_BASE_RATES },

  // DC Plan - Match Magnet dial (Feature 102; defaults preserve prior behavior)
  dcMatchMagnetEnabled: true,
  dcMatchMagnetProbability: 45,
  dcMatchMagnetDownwardEnabled: true,
  // 25% clears every segment at the maximum spread: the top segment
  // (senior_executive, 15%) plus the 10pp ceiling on the spread lands
  // exactly here, so no segment can be clipped at the default cap.
  dcMaxVoluntaryDeferral: 25,

  // Match response is enabled by default for Studio scenarios.
  dcMatchResponseEnabled: true,
  dcMatchResponseUpwardParticipation: 40,
  dcMatchResponseDownwardEnabled: true,
  dcMatchResponseDownwardParticipation: 5,

  // DC Plan - Match Enable/Disable
  dcMatchEnabled: true,

  // DC Plan - Match Eligibility
  dcMatchMinTenureYears: 0,
  dcMatchWaitingPeriodMonths: 0,
  dcMatchMinimumAge: '',
  dcMatchEntryHoursThreshold: 0,
  dcMatchEntryHoursPeriod: 'annual',
  dcMatchEntryDateFrequency: 'immediate',
  dcMatchProrateCompFromEntryDate: true,
  dcMatchRequireYearEndActive: true,
  dcMatchMinHoursAnnual: 1000,
  dcMatchAllowTerminatedNewHires: false,
  dcMatchAllowExperiencedTerminations: false,
  dcMatchHiredOnOrAfter: '',

  // DC Plan - Core Contribution
  dcCoreEnabled: true,
  dcCoreContributionRate: 1.0,
  dcCoreStatus: 'flat',
  dcCoreGradedSchedule: [
    { serviceYearsMin: 0, serviceYearsMax: 2, rate: 1.0 },
    { serviceYearsMin: 3, serviceYearsMax: 5, rate: 2.0 },
    { serviceYearsMin: 6, serviceYearsMax: null, rate: 3.0 },
  ],
  dcCorePointsSchedule: [
    { minPoints: 0, maxPoints: 40, rate: 1.0 },
    { minPoints: 40, maxPoints: 75, rate: 2.0 },
    { minPoints: 75, maxPoints: null, rate: 3.0 },
  ],
  dcCorePointsMinServiceEnabled: false,
  dcCorePointsMinServiceYears: 3,
  dcCorePointsPreServiceRate: 1.0,
  dcCoreAgeSchedule: [
    { minAge: 0, maxAge: 30, rate: 3.0 },
    { minAge: 30, maxAge: 40, rate: 4.0 },
    { minAge: 40, maxAge: 50, rate: 5.0 },
    { minAge: 50, maxAge: null, rate: 6.0 },
  ],
  // Integration defaults off, so every existing design is unaffected.
  dcCoreIntegrationEnabled: false,
  dcCoreIntegrationLevelMode: 'ss_wage_base',
  dcCoreIntegrationLevelValue: null,
  dcCoreIntegrationDisparityRate: 0,
  dcCoreMinTenureYears: 0,
  dcCoreWaitingPeriodMonths: 0,
  dcCoreMinimumAge: '',
  dcCoreEntryHoursThreshold: 0,
  dcCoreEntryHoursPeriod: 'annual',
  dcCoreEntryDateFrequency: 'immediate',
  dcCoreProrateCompFromEntryDate: true,
  dcCoreRequireYearEndActive: true,
  dcCoreMinHoursAnnual: 1000,
  dcCoreAllowTerminatedNewHires: false,
  dcCoreAllowExperiencedTerminations: false,
  dcCoreHiredOnOrAfter: '',

  // DC Plan - Auto-Escalation Advanced
  dcEscalationEffectiveDay: '01-01',
  dcEscalationDelayYears: 1,
  dcEscalationHireDateCutoff: '',
  dcGrandfather: null,

  // Advanced
  engine: 'sql',
  enableMultithreading: true,
  checkpointFrequency: 'year',
  memoryLimitGB: 4.0,
  logLevel: 'INFO',
  strictValidation: true,
};

/** Highest new-hire range scale; matches the calibration search's `scale_max` limit. */
export const MAX_NEW_HIRE_SCALE = 5;

/** Lowest new-hire scale a calibration search may try. */
export const MIN_SEARCH_SCALE = 0.5;
