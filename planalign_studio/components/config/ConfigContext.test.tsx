import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { applyConfigToFormData, ConfigContextType, ConfigProvider, draftFromBaseline, hasDcPlanChanges, useConfigContext } from './ConfigContext';
import { DEFAULT_FORM_DATA } from './constants';
import { buildConfigPayload } from './buildConfigPayload';
import { previewConfiguration, updateWorkspace, Workspace } from '../../services/api';

const hydration = vi.hoisted(() => ({ slot: 0, loaded: true, failed: false, resolved: null as unknown }));
vi.mock('react', async importOriginal => {
  const actual = await importOriginal<typeof import('react')>();
  return {
    ...actual,
    // SSR does not run fetch effects. Seed only the provider's loading state;
    // keep its actual React state, refs, save handler and payload construction.
    useState: (initial: unknown) => {
      const slot = hydration.slot++;
      if (slot === 1) return actual.useState(hydration.loaded ? { ...DEFAULT_FORM_DATA, startYear: 2025, endYear: 2029, dcEligibilityMonths: 3 } : null);
      if (slot === 4) return actual.useState(hydration.failed);
      if (slot === 11) return actual.useState(hydration.loaded ? {} : null);
      if (slot === 13) {
        const [value, setValue] = actual.useState(initial);
        return [value, (next: unknown) => { hydration.resolved = next; setValue(next); }];
      }
      return actual.useState(initial);
    },
  };
});

vi.mock('./constants', async importOriginal => {
  const actual = await importOriginal<typeof import('./constants')>();
  return { ...actual, DEFAULT_FORM_DATA: { ...actual.DEFAULT_FORM_DATA } };
});
vi.mock('../../services/api', () => ({ updateWorkspace: vi.fn(), previewConfiguration: vi.fn() }));

describe('DC section unsaved marker', () => {
  it.each(['dcMatchResponseUpwardParticipation', 'dcCoreContributionRate', 'dcAutoEnrollHireDateCutoff', 'dcVoluntaryEnrollmentRate', 'dcMatchMinHoursAnnual', 'dcCoreHiredOnOrAfter', 'dcMatchHiredOnOrAfter'] as const)(
    'tracks edits to %s', key => {
      const saved = { ...DEFAULT_FORM_DATA };
      const changed = { ...saved, [key]: typeof saved[key] === 'string' ? 'changed' : saved[key] + 1 };
      expect(hasDcPlanChanges(changed, saved)).toBe(true);
      expect(hasDcPlanChanges(saved, saved)).toBe(false);
    },
  );
});

function contextFromProvider() {
  hydration.slot = 0;
  let context!: ConfigContextType;
  function Probe() { context = useConfigContext(); return null; }
  renderToStaticMarkup(
    <ConfigProvider activeWorkspace={{ id: 'synthetic', base_config: { simulation: { start_year: 2025, end_year: 2029 } } } as unknown as Workspace} scenarioId={undefined}>
      <Probe />
    </ConfigProvider>,
  );
  return context;
}

const saveFromProvider = () => contextFromProvider().handleSaveConfig;

describe('Simulation rate hydration', () => {
  it('shows applied growth and termination rates without binary noise', () => {
    // 0.035 * 100 is 3.5000000000000004; 0.07 * 100 is 7.000000000000001.
    const form = applyConfigToFormData({
      simulation: { target_growth_rate: 0.035 },
      workforce: { total_termination_rate: 0.07, new_hire_termination_rate: 0.0325, part_time_new_hire_pct: 0.07 },
    }, DEFAULT_FORM_DATA);
    expect([form.targetGrowthRate, form.totalTerminationRate, form.newHireTerminationRate, form.partTimeNewHirePct])
      .toEqual([3.5, 7, 3.25, 7]);
  });
});

describe('Enrollment and escalation cutoff hydration', () => {
  it.each([false, true])('does not invent a cutoff with escalation enabled=%s', enabled => {
    const form = applyConfigToFormData({
      simulation: { start_year: 2028 },
      dc_plan: { auto_escalation: enabled },
    }, { ...DEFAULT_FORM_DATA, dcEscalationHireDateCutoff: '' });
    expect(form.dcEscalationHireDateCutoff).toBe('');
    expect(buildConfigPayload(form, null, null).dc_plan.escalation_hire_date_cutoff).toBe('');
  });

  it.each([false, true])('honors cleared scenario cutoffs with enrollment/escalation enabled=%s', enabled => {
    const inherited = applyConfigToFormData({ dc_plan: {
      auto_enroll_hire_date_cutoff: '2019-04-03',
      escalation_hire_date_cutoff: '2018-06-01',
    } }, DEFAULT_FORM_DATA);
    const form = applyConfigToFormData({ dc_plan: {
      auto_enroll: enabled,
      auto_escalation: enabled,
      auto_enroll_hire_date_cutoff: '',
      escalation_hire_date_cutoff: '',
    } }, inherited);
    expect(form.dcAutoEnrollHireDateCutoff).toBe('');
    expect(form.dcEscalationHireDateCutoff).toBe('');
    const payload = buildConfigPayload(form, null, null);
    expect(payload.dc_plan.auto_enroll_hire_date_cutoff).toBe('');
    expect(payload.dc_plan.escalation_hire_date_cutoff).toBe('');
  });

  it('honors an explicit null escalation cutoff instead of restoring an inherited date', () => {
    const form = applyConfigToFormData({ dc_plan: { escalation_hire_date_cutoff: null } }, {
      ...DEFAULT_FORM_DATA, dcEscalationHireDateCutoff: '2018-06-01',
    });
    expect(form.dcEscalationHireDateCutoff).toBe('');
  });

  it.each([false, true])('retains inherited cutoffs when only enrollment/escalation enabled=%s changes', enabled => {
    const previous = { ...DEFAULT_FORM_DATA,
      dcAutoEnrollHireDateCutoff: '2019-04-03', dcEscalationHireDateCutoff: '2018-06-01',
    };
    const form = applyConfigToFormData({ dc_plan: { auto_enroll: enabled, auto_escalation: enabled } }, previous);
    expect(form.dcAutoEnrollHireDateCutoff).toBe(previous.dcAutoEnrollHireDateCutoff);
    expect(form.dcEscalationHireDateCutoff).toBe(previous.dcEscalationHireDateCutoff);
  });
});

describe('Configuration save year validation', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.useFakeTimers();
    vi.stubGlobal('document', { activeElement: null });
    vi.stubGlobal('HTMLElement', class {});
    DEFAULT_FORM_DATA.startYear = 2025;
    DEFAULT_FORM_DATA.endYear = 2029;
    DEFAULT_FORM_DATA.dcEligibilityMonths = 3;
    DEFAULT_FORM_DATA.dcVoluntaryEnrollmentMode = undefined;
    DEFAULT_FORM_DATA.dcVoluntaryEnrollmentRate = '65';
    hydration.loaded = true;
    hydration.failed = false;
    hydration.resolved = null;
  });
  afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals(); });

  it('rejects end-before-start before any persistence', async () => {
    DEFAULT_FORM_DATA.endYear = 2024;
    expect(await saveFromProvider()()).toBe(false);
    expect(updateWorkspace).not.toHaveBeenCalled();
  });

  it('rejects a new fractional-month duration rather than silently truncating it', async () => {
    DEFAULT_FORM_DATA.dcEligibilityMonths = 1.5;
    expect(await saveFromProvider()()).toBe(false);
    expect(updateWorkspace).not.toHaveBeenCalled();
  });

  it('does not turn a blank specified enrollment rate into inheritance', async () => {
    DEFAULT_FORM_DATA.dcVoluntaryEnrollmentMode = 'specified';
    DEFAULT_FORM_DATA.dcVoluntaryEnrollmentRate = '';
    expect(await saveFromProvider()()).toBe(false);
    expect(updateWorkspace).not.toHaveBeenCalled();
  });

  it('blocks persistence and draft review for invalid below-default weight totals', async () => {
    const steps = DEFAULT_FORM_DATA.dcBelowDefaultSteps;
    try {
      DEFAULT_FORM_DATA.dcBelowDefaultSteps = [{ pp: 1, weight: 99 }];
      expect(() => contextFromProvider().buildDraftConfig()).toThrow('Weights must add up to 100% (now 99%).');
      expect(await saveFromProvider()()).toBe(false);
      expect(updateWorkspace).not.toHaveBeenCalled();
    } finally {
      DEFAULT_FORM_DATA.dcBelowDefaultSteps = steps;
    }
  });

  it('blocks draft review and saving invalid active Easy Enroll packages, while retaining inactive settings', async () => {
    const packages = DEFAULT_FORM_DATA.dcEasyEnrollPackages;
    const enabled = DEFAULT_FORM_DATA.dcEasyEnrollEnabled;
    try {
      DEFAULT_FORM_DATA.dcEasyEnrollEnabled = true;
      DEFAULT_FORM_DATA.dcEasyEnrollPackages = [{ rate: 6, share: 99 }];
      expect(() => contextFromProvider().buildDraftConfig()).toThrow('Package shares must');
      expect(await saveFromProvider()()).toBe(false);
      expect(updateWorkspace).not.toHaveBeenCalled();
      DEFAULT_FORM_DATA.dcEasyEnrollEnabled = false;
      expect(() => contextFromProvider().buildDraftConfig()).not.toThrow();
    } finally {
      DEFAULT_FORM_DATA.dcEasyEnrollPackages = packages;
      DEFAULT_FORM_DATA.dcEasyEnrollEnabled = enabled;
    }
  });

  it('blocks invalid active rate changes before review or save and retains inactive settings', async () => {
    const saved = structuredClone(DEFAULT_FORM_DATA);
    try {
      DEFAULT_FORM_DATA.dcDeferralRateChangesEnabled = true;
      DEFAULT_FORM_DATA.dcDeferralRateChangesWithEscalationIncreaseProbability = 97;
      expect(() => contextFromProvider().buildDraftConfig()).toThrow('raise, lower and stop chances together');
      expect(await saveFromProvider()()).toBe(false);
      expect(updateWorkspace).not.toHaveBeenCalled();
      DEFAULT_FORM_DATA.dcDeferralRateChangesEnabled = false;
      expect(() => contextFromProvider().buildDraftConfig()).not.toThrow();
    } finally {
      Object.assign(DEFAULT_FORM_DATA, saved);
    }
  });

  it('permits single-year simulations and persists the validated horizon', async () => {
    DEFAULT_FORM_DATA.endYear = 2025;
    expect(await saveFromProvider()()).toBe(true);
    expect(updateWorkspace).toHaveBeenCalledWith('synthetic', {
      base_config: expect.objectContaining({ simulation: expect.objectContaining({ start_year: 2025, end_year: 2025 }) }),
    });
  });

  it('refreshes resolved engine variables after a successful save', async () => {
    vi.mocked(previewConfiguration).mockResolvedValueOnce({ configuration: {}, engine_variables: { employer_match: { apply_eligibility: true } }, scope: 'workspace' });
    expect(await saveFromProvider()()).toBe(true);
    expect(previewConfiguration).toHaveBeenCalledWith('synthetic', expect.objectContaining({ simulation: expect.any(Object) }), 'workspace');
    expect(hydration.resolved).toEqual({ employer_match: { apply_eligibility: true } });
  });

  it('clears the old engine view if the saved configuration cannot be previewed', async () => {
    vi.mocked(previewConfiguration).mockRejectedValueOnce(new Error('Preview unavailable'));
    expect(await saveFromProvider()()).toBe(true);
    expect(hydration.resolved).toEqual({});
  });

  it('returns explicit failure when persistence rejects', async () => {
    vi.mocked(updateWorkspace).mockRejectedValueOnce(new Error('Synthetic save failure'));
    expect(await saveFromProvider()()).toBe(false);
  });

  it.each(['loading', 'failed'])('blocks saving when configuration is %s', async status => {
    hydration.loaded = status !== 'loading';
    hydration.failed = status === 'failed';
    expect(await saveFromProvider()()).toBe(false);
    expect(updateWorkspace).not.toHaveBeenCalled();
  });
});

describe('Copy from Scenario baseline', () => {
  // Settings the form only hydrates from resolved engine variables, or doesn't model.
  const source = {
    dc_plan: {
      core_age_schedule: [{ min_age: 0, rate: 0.02 }, { min_age: 50, rate: 0.04 }],
      core_integration_enabled: true,
      deferral_match_response: { enabled: true, upward_participation_rate: 0.5 },
      voluntary_enrollment_rate: 0.4,
    },
  };
  const scope = { isScenario: true };
  const copied = { ...applyConfigToFormData(source, DEFAULT_FORM_DATA), dcVoluntaryEnrollmentMode: 'specified' as const };
  const baseline = { config: source, form: copied, promotionHazardConfig: null, bandConfig: null };

  it('saves the source scenario verbatim, without the target’s overrides', () => {
    expect(draftFromBaseline(baseline, baseline, scope, {})).toEqual(source);
  });

  it('applies edits made after the copy on top of the source', () => {
    const draft = draftFromBaseline(baseline, { ...baseline, form: { ...copied, totalTerminationRate: 15 } }, scope, {});
    expect(draft.dc_plan).toEqual(source.dc_plan);
    expect(draft.workforce.total_termination_rate).toBeCloseTo(0.15);
  });
});

describe('Hire pay ratio without the shared pay scale (#1398)', () => {
  it('keeps the shared scale on when overrides edit new hire without naming it', () => {
    const base = applyConfigToFormData({ new_hire: { shared_pay_scale: true, hire_pay_ratio: 0.95 } }, DEFAULT_FORM_DATA);
    const form = applyConfigToFormData({ new_hire: { salary_growth_rate: 0.02 } }, base);
    expect(form.sharedPayScale).toBe(true);
    expect(form.hirePayRatioPercent).toBeCloseTo(95);
  });

  it('removes a stored ratio when an unrelated edit is saved with the scale off', () => {
    const stored = { new_hire: { hire_pay_ratio: 0.95, market_scenario: 'aggressive' } };
    const form = applyConfigToFormData(stored, DEFAULT_FORM_DATA);
    expect(form.sharedPayScale).toBe(false);
    const baseline = { config: stored, form, promotionHazardConfig: null, bandConfig: null };
    const edited = { ...baseline, form: { ...form, marketScenario: 'baseline' } };
    const draft = draftFromBaseline(baseline, edited, { isScenario: true }, {});
    expect(draft.new_hire).toEqual({ market_scenario: 'baseline' });
  });

  it.each([
    ['with its own copy of the ratio', { shared_pay_scale: false, hire_pay_ratio: 0.93 }],
    ['with no ratio of its own', { shared_pay_scale: false }],
  ])('masks a ratio inherited from the workspace: scenario %s', (_label, overrides) => {
    const stored = { new_hire: overrides };
    const form = applyConfigToFormData(stored, DEFAULT_FORM_DATA);
    const baseline = { config: stored, form, promotionHazardConfig: null, bandConfig: null };
    const edited = { ...baseline, form: { ...form, marketScenario: 'baseline' } };
    const draft = draftFromBaseline(baseline, edited, { isScenario: true, inheritedHirePayRatio: 0.93 }, {});
    expect(draft.new_hire.shared_pay_scale).toBe(false);
    expect(draft.new_hire.hire_pay_ratio).toBeNull();
  });

  it('keeps a stored ratio when the scale is on', () => {
    const stored = { new_hire: { shared_pay_scale: true, hire_pay_ratio: 0.95 } };
    const form = applyConfigToFormData(stored, DEFAULT_FORM_DATA);
    const baseline = { config: stored, form, promotionHazardConfig: null, bandConfig: null };
    const edited = { ...baseline, form: { ...form, marketScenario: 'baseline' } };
    expect(draftFromBaseline(baseline, edited, { isScenario: true }, {}).new_hire.hire_pay_ratio).toBe(0.95);
  });
});
