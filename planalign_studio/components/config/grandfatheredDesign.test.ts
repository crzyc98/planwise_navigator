import { readFileSync } from 'node:fs';
import { describe, expect, it } from 'vitest';
import { applyConfigToFormData, draftFromBaseline } from './ConfigContext';
import { buildConfigPayload } from './buildConfigPayload';
import { DEFAULT_FORM_DATA } from './constants';
import { designParameters } from './designParameters';
import { grandfatheredDesignFromConfig, grandfatheredDesignPayload, inheritedDesignIds, mergedDesignConfig, newGrandfatheredDesign } from './grandfatheredDesign';
import { coreFormulaSummary, grandfatheredCohortRows, grandfatheredDesignSummary, matchFormulaSummary } from './grandfatheredDesignSummary';
import { assignmentRuleOrderWarning, grandfatheredDesignErrors } from './grandfatheredDesignValidation';
import { newHireScope } from './newHireScope';
import type { FormData, GrandfatheredDesignForm } from './types';

type Json = Record<string, unknown>;
const payload = (form: FormData) => buildConfigPayload(form, null, null) as Json;
const target = { isScenario: true };
const json = (value: unknown): Json => JSON.parse(JSON.stringify(value));

/** Match-only change: new hires get 50% on the first 6%; core stays 1% flat. */
function withDesign(changes: Partial<GrandfatheredDesignForm> = {}, form: FormData = DEFAULT_FORM_DATA): FormData {
  const design = newGrandfatheredDesign(form);
  return { ...form, dcGrandfather: {
    ...design, cutoff: '2015-01-01',
    newHireFormula: { ...design.newHireFormula, dcMatchTiers: [{ deferralMin: 0, deferralMax: 6, matchRate: 50 }],
      dcCoreContributionRate: 3 },
    ...changes,
  } };
}

/** Load a saved config the way Studio does (without engine resolution). */
function load(config: Json): FormData {
  const form = applyConfigToFormData(config, DEFAULT_FORM_DATA);
  return { ...form, dcGrandfather: grandfatheredDesignFromConfig(mergedDesignConfig(config, undefined), form) };
}

const save = (config: Json, before: FormData, after: FormData) => draftFromBaseline(
  { config, form: before, promotionHazardConfig: null, bandConfig: null },
  { form: after, promotionHazardConfig: null, bandConfig: null }, target, {});

describe('grandfathered design payload', () => {
  it('adds nothing to the single-design payload when the feature is unused', () => {
    const { dcGrandfather, ...legacyForm } = DEFAULT_FORM_DATA;
    expect(dcGrandfather).toBeNull();
    const emitted = payload(DEFAULT_FORM_DATA);
    expect(emitted).not.toHaveProperty('plan_design_assignment');
    expect(emitted).not.toHaveProperty('plan_design_parameters');
    expect(JSON.stringify(emitted)).toBe(JSON.stringify(payload(legacyForm as FormData)));
    expect(JSON.stringify(payload({ ...DEFAULT_FORM_DATA, dcGrandfather: { ...newGrandfatheredDesign(DEFAULT_FORM_DATA), enabled: false } })))
      .toBe(JSON.stringify(emitted));
  });

  it('emits one cutoff rule and two complete designs in the engine contract', () => {
    const emitted = payload(withDesign());
    expect(emitted.plan_design_assignment).toEqual({
      default_plan_design_id: 'existing_employees',
      rules: [{ type: 'hire_date_cutoff', cutoff: '2015-01-01', plan_design_id: 'new_hires' }],
    });
    const designs = emitted.plan_design_parameters as Record<string, Json>;
    expect(Object.keys(designs)).toEqual(['existing_employees', 'new_hires']);
    expect(designs.existing_employees).toEqual(designParameters(DEFAULT_FORM_DATA));
    expect(designs.new_hires.match).toEqual({ family: 'deferral_based', match_template: 'tiered', cap_percent: 0.03,
      tiers: [{ employee_min: 0, employee_max: 0.06, match_rate: 0.5 }] });
    // Match-only: core is not changed for new hires.
    expect(designs.new_hires.employer_core).toEqual(designs.existing_employees.employer_core);
    for (const key of ['auto_enrollment', 'deferral_escalation', 'eligibility']) {
      expect(designs.new_hires[key]).toEqual(designs.existing_employees[key]);
    }
    expect(designs.existing_employees.eligibility).toEqual({ waiting_period_days: 90 });
  });

  it.each([
    ['core only', { changeMatch: false, changeCore: true }, false, true],
    ['match and core', { changeMatch: true, changeCore: true }, true, true],
  ])('supports %s', (_label, changes, matchDiffers, coreDiffers) => {
    const designs = payload(withDesign(changes)).plan_design_parameters as Record<string, Json>;
    expect(designs.new_hires.match).toEqual(matchDiffers ? expect.objectContaining({ cap_percent: 0.03 }) : designs.existing_employees.match);
    expect(designs.new_hires.employer_core).toEqual(coreDiffers
      ? expect.objectContaining({ family: 'flat', contribution_rate: 0.03 }) : designs.existing_employees.employer_core);
  });

  it('keeps schedule units: service rates as fractions, age and points rates as percents', () => {
    const form = withDesign({ changeMatch: false, changeCore: true });
    form.dcGrandfather!.newHireFormula = { ...form.dcGrandfather!.newHireFormula, dcCoreStatus: 'age_banded',
      dcCoreAgeSchedule: [{ minAge: 0, maxAge: 40, rate: 2 }, { minAge: 40, maxAge: null, rate: 4 }] };
    const core = (payload(form).plan_design_parameters as Record<string, Json>).new_hires.employer_core;
    expect(core).toMatchObject({ family: 'age_banded', age_schedule: [{ min_age: 0, max_age: 40, rate: 2 }, { min_age: 40, max_age: null, rate: 4 }] });
    form.dcGrandfather!.newHireFormula.dcCoreStatus = 'graded_by_service';
    form.dcGrandfather!.newHireFormula.dcCoreGradedSchedule = [{ serviceYearsMin: 0, serviceYearsMax: null, rate: 2.5 }];
    expect((payload(form).plan_design_parameters as Record<string, Json>).new_hires.employer_core)
      .toMatchObject({ graded_schedule: [{ min_years: 0, max_years: null, rate: 0.025 }] });
  });

  it('matches the checked-in payload the engine simulation test runs', () => {
    const fixture = JSON.parse(readFileSync(new URL('../../../tests/fixtures/studio_grandfathered_design/payload.json', import.meta.url), 'utf8'));
    const { plan_design_assignment, plan_design_parameters } = payload(withDesign({ changeCore: true }));
    expect(json({ plan_design_assignment, plan_design_parameters })).toEqual(fixture);
  });
});

describe('grandfathered design load, edit, save and copy', () => {
  // Settings Studio does not model must survive every save.
  const withExtras = (config: Json): Json => ({ ...config, custom: { retain: true },
    dc_plan: { ...(config.dc_plan as Json), studio_unmodelled_note: 'keep' } });

  it('loads a saved two-design configuration back into the editor', () => {
    const form = withDesign({ changeCore: true });
    const loaded = load(json(payload(form)));
    expect(loaded.dcGrandfather).toEqual({ ...form.dcGrandfather, savedActive: true,
      newHireFormula: expect.objectContaining({ dcMatchTiers: [{ deferralMin: 0, deferralMax: 6, matchRate: 50 }], dcCoreContributionRate: 3 }) });
  });

  it('saves one edited field and keeps every unedited field, then copies unchanged', () => {
    const saved = withExtras(json(payload(withDesign({ changeCore: true }))));
    const loaded = load(saved);
    const edited = structuredClone(loaded);
    edited.dcGrandfather!.newHireFormula.dcMatchTiers[0].matchRate = 75;
    const result = save(saved, loaded, edited);
    const expected = structuredClone(saved) as Json & { plan_design_parameters: Record<string, Json & { match: { tiers: Json[]; cap_percent: number } }> };
    expected.plan_design_parameters.new_hires.match.tiers[0].match_rate = 0.75;
    expected.plan_design_parameters.new_hires.match.cap_percent = 0.045;
    expect(result).toEqual(expected);
    // Copy to another scenario: load the saved overrides as the baseline and save without edits.
    const copied = load(result);
    expect(save(result, copied, copied)).toEqual(result);
  });

  it('applies a plan-wide edit to both designs', () => {
    const saved = json(payload(withDesign()));
    const loaded = load(saved);
    const result = save(saved, loaded, { ...loaded, dcDefaultDeferral: 6 }) as { plan_design_parameters: Record<string, Json & { auto_enrollment: Json }> };
    expect(result.plan_design_parameters.existing_employees.auto_enrollment.default_deferral_rate).toBe(0.06);
    expect(result.plan_design_parameters.new_hires.auto_enrollment.default_deferral_rate).toBe(0.06);
  });

  it('turning off a saved setup clears it on save and keeps everything else', () => {
    const saved = withExtras(json(payload(withDesign())));
    const loaded = load(saved);
    const off = { ...loaded, dcGrandfather: { ...loaded.dcGrandfather!, enabled: false } };
    expect(save(saved, loaded, off)).toEqual({ ...saved, plan_design_assignment: null, plan_design_parameters: null });
    // Re-enabling before saving restores the same designs.
    expect(save(saved, loaded, { ...off, dcGrandfather: { ...off.dcGrandfather, enabled: true } })).toEqual(saved);
  });

  it('keeps a setup it cannot edit exactly as saved', () => {
    const saved = json(payload(withDesign()));
    const assignment = saved.plan_design_assignment as { rules: Json[] };
    assignment.rules.push({ type: 'hire_date_cutoff', cutoff: '2020-01-01', plan_design_id: 'existing_employees' });
    const loaded = load(saved);
    expect(loaded.dcGrandfather).toBeNull();
    expect(save(saved, loaded, { ...loaded, dcMatchMinHoursAnnual: 500 }))
      .toEqual({ ...saved, dc_plan: { ...(saved.dc_plan as Json), match_min_hours_annual: 500 } });
  });

  it('does not offer to edit designs whose shared terms differ', () => {
    const saved = json(payload(withDesign()));
    ((saved.plan_design_parameters as Record<string, Json>).new_hires.eligibility as Json).waiting_period_days = 0;
    expect(load(saved).dcGrandfather).toBeNull();
  });

  it('reads scenario overrides over the workspace and treats null as cleared', () => {
    const workspace = json(payload(withDesign()));
    expect(mergedDesignConfig(workspace, { plan_design_assignment: null, plan_design_parameters: null }))
      .toEqual({ plan_design_assignment: null, plan_design_parameters: null });
    expect(mergedDesignConfig(workspace, undefined)).toEqual({
      plan_design_assignment: workspace.plan_design_assignment, plan_design_parameters: workspace.plan_design_parameters });
  });
});

describe('grandfathered design validation', () => {
  const errors = (changes: Partial<GrandfatheredDesignForm> = {}, form?: FormData) => grandfatheredDesignErrors(withDesign(changes, form));
  const newHire = (formula: Partial<GrandfatheredDesignForm['newHireFormula']>, changes: Partial<GrandfatheredDesignForm> = {}) => {
    const form = withDesign({ changeCore: true, ...changes });
    form.dcGrandfather!.newHireFormula = { ...form.dcGrandfather!.newHireFormula, ...formula };
    return grandfatheredDesignErrors(form);
  };

  it('accepts a complete setup and ignores the feature when off', () => {
    expect(errors()).toEqual([]);
    expect(errors({ enabled: false, cutoff: '' })).toEqual([]);
    expect(grandfatheredDesignErrors(DEFAULT_FORM_DATA)).toEqual([]);
  });

  it.each(['', '2026-02-30', '2026-13-01', '01/01/2026'])('rejects the cutoff %j', cutoff => {
    expect(errors({ cutoff })).toEqual(['Enter the hire-date cutoff as a full date, for example 2026-01-01.']);
  });

  it('rejects missing, invalid and duplicate design names', () => {
    expect(errors({ existingDesignId: '' })).toEqual(['Enter a name for the existing-employee design.']);
    expect(errors({ newHireDesignId: '  ' })).toEqual(['Enter a name for the new-hire design.']);
    expect(errors({ newHireDesignId: "new'hires" })[0]).toMatch(/new-hire design name "new'hires" can use only letters/);
    expect(errors({ newHireDesignId: 'existing_employees' })).toEqual(['Give the existing-employee and new-hire designs different names.']);
  });

  it('requires a scenario to reuse the design names its workspace defines', () => {
    const workspace = json(payload(withDesign()));
    const inherited = inheritedDesignIds(workspace, true);
    expect(inherited).toEqual(['existing_employees', 'new_hires']);
    expect(inheritedDesignIds(workspace, false)).toEqual([]);
    expect(grandfatheredDesignErrors(withDesign(), inherited)).toEqual([]);
    expect(grandfatheredDesignErrors(withDesign({ newHireDesignId: 'hired_2026' }), inherited)).toEqual([
      'The workspace already defines plan designs named “existing_employees” and “new_hires”. Use the same names in this scenario: a scenario adds to the workspace’s designs rather than replacing them.',
    ]);
  });

  it('requires something to differ between the two designs', () => {
    expect(errors({ changeMatch: false })).toEqual(['Make the existing-employee and new-hire designs differ in employer match, core contribution, or both.']);
  });

  it.each([
    [{ dcMatchTiers: [] }, 'New hires’ match: add at least one tier.'],
    [{ dcMatchTiers: [{ deferralMin: 0, deferralMax: 6, matchRate: 150 }] }, 'New hires’ match: rates must be between 0% and 100%.'],
    [{ dcMatchTiers: [{ deferralMin: 3, deferralMax: 3, matchRate: 50 }] }, 'New hires’ match: each tier must end above where it starts.'],
    [{ dcMatchTiers: [{ deferralMin: 0, deferralMax: 4, matchRate: 50 }, { deferralMin: 3, deferralMax: 6, matchRate: 50 }] }, 'New hires’ match: tiers overlap.'],
    [{ dcMatchMode: 'tenure_graded', dcTenureGradedBands: [] }, 'New hires’ match: add at least one service band.'],
    [{ dcMatchMode: 'points_based', dcPointsMatchTiers: [] }, 'New hires’ match: add at least one tier.'],
    [{ dcMatchMode: 'legacy_formula' }, 'New hires’ match: the saved calculation mode "legacy_formula" can\'t be used in a two-design plan. Choose one of the listed modes.'],
    [{ dcCoreStatus: 'graded_by_service', dcCoreGradedSchedule: [] }, 'New hires’ core contribution: add at least one tier.'],
    [{ dcCoreStatus: 'custom' }, 'New hires’ core contribution: the saved contribution type "custom" can\'t be used in a two-design plan. Choose one of the listed types.'],
    [{ dcCoreContributionRate: 120 }, 'New hires’ core contribution: the rate must be between 0% and 100%.'],
    [{ dcCoreIntegrationEnabled: true, dcCoreIntegrationLevelMode: 'fixed_dollar' as const, dcCoreIntegrationLevelValue: null }, 'New hires’ core contribution: enter the Social Security integration level.'],
  ])('reports an incomplete new-hire formula %#', (formula, message) => {
    expect(newHire(formula)).toEqual([message]);
  });

  it('checks the existing-employee formula against the engine limits too', () => {
    const form = { ...DEFAULT_FORM_DATA, dcMatchTiers: [{ deferralMin: 0, deferralMax: 3, matchRate: 200 }] };
    expect(errors({}, form)).toContain('Existing employees’ match: rates must be between 0% and 100%.');
  });

  it('ignores the parts new hires do not change', () => {
    expect(newHire({ dcCoreStatus: 'custom' }, { changeCore: false })).toEqual([]);
  });

  it('rejects an automatic increase larger than its cap', () => {
    expect(errors({}, { ...DEFAULT_FORM_DATA, dcEscalationRate: 12, dcEscalationCap: 10 }))
      .toEqual(['Automatic contribution increases: the yearly increase can’t be larger than the cap.']);
  });
});

describe('new-hire formula scope', () => {
  it('edits only the new-hire formula', () => {
    let form = withDesign();
    const scope = () => newHireScope({ formData: form, setFormData: update => { form = update(form); },
      handleChange: () => undefined, inputProps: name => ({ name, value: undefined, onChange: () => undefined }) });
    expect(scope().formData.dcMatchTiers).toEqual([{ deferralMin: 0, deferralMax: 6, matchRate: 50 }]);
    scope().setFormData(previous => ({ ...previous, dcMatchTiers: [{ deferralMin: 0, deferralMax: 4, matchRate: 100 }], dcAutoEnroll: false }));
    scope().handleChange({ target: { name: 'dcCoreStatus', value: 'age_banded', type: 'select-one' } } as React.ChangeEvent<HTMLSelectElement>);
    scope().handleChange({ target: { name: 'dcAutoEscalation', checked: false, type: 'checkbox' } } as React.ChangeEvent<HTMLInputElement>);
    expect(form.dcGrandfather!.newHireFormula).toMatchObject({ dcMatchTiers: [{ deferralMin: 0, deferralMax: 4, matchRate: 100 }], dcCoreStatus: 'age_banded' });
    expect(form).toMatchObject({ dcMatchTiers: DEFAULT_FORM_DATA.dcMatchTiers, dcCoreStatus: 'flat', dcAutoEnroll: true, dcAutoEscalation: DEFAULT_FORM_DATA.dcAutoEscalation });
  });

  it('turning on starts new hires from a copy of the current formula', () => {
    const design = newGrandfatheredDesign({ ...DEFAULT_FORM_DATA, startYear: 2027 });
    expect(design).toMatchObject({ enabled: true, cutoff: '2027-01-01', changeMatch: true, changeCore: false, savedActive: false });
    expect(design.newHireFormula.dcMatchTiers).toEqual(DEFAULT_FORM_DATA.dcMatchTiers);
    expect(grandfatheredDesignPayload({ ...DEFAULT_FORM_DATA, dcGrandfather: { ...design, enabled: false, savedActive: true } }))
      .toEqual({ plan_design_assignment: null, plan_design_parameters: null });
  });
});

describe('grandfathered cohort preview with hire-date limits', () => {
  const formWith = (overrides: Partial<FormData> = {}, designOverrides: Partial<GrandfatheredDesignForm> = {}) =>
    withDesign(designOverrides, { ...DEFAULT_FORM_DATA, ...overrides });

  it('keeps the two-row placeholder output when no dates are set', () => {
    const form = formWith({}, { cutoff: '' });
    expect(grandfatheredCohortRows(form, form.dcGrandfather!)).toEqual([
      {
        who: 'Hired before the cutoff',
        id: 'existing_employees',
        match: '100% on the first 3%, 50% on the next 2%',
        core: '1% of pay',
      },
      {
        who: 'Hired on or after the cutoff',
        id: 'new_hires',
        match: '50% on the first 6%',
        core: 'Same as existing employees',
      },
    ]);
  });

  it('keeps the unchanged two-row output when only the grandfather cutoff is set', () => {
    const form = formWith({}, { cutoff: '2015-01-01' });
    expect(grandfatheredCohortRows(form, form.dcGrandfather!)).toEqual([
      {
        who: 'Hired before 2015-01-01',
        id: 'existing_employees',
        match: '100% on the first 3%, 50% on the next 2%',
        core: '1% of pay',
      },
      {
        who: 'Hired on or after 2015-01-01',
        id: 'new_hires',
        match: '50% on the first 6%',
        core: 'Same as existing employees',
      },
    ]);
  });

  it('keeps the new-hire design row when the grandfather cutoff is blank', () => {
    const form = formWith({ dcCoreHiredOnOrAfter: '2013-01-01' }, { cutoff: '' });
    expect(grandfatheredCohortRows(form, form.dcGrandfather!)).toEqual([
      {
        who: 'Hired before 2013-01-01',
        id: 'existing_employees',
        match: '100% on the first 3%, 50% on the next 2%',
        core: 'No core contribution',
      },
      {
        who: 'Hired on or after 2013-01-01',
        id: 'existing_employees',
        match: '100% on the first 3%, 50% on the next 2%',
        core: '1% of pay',
      },
      {
        who: 'Hired on or after the cutoff',
        id: 'new_hires',
        match: '50% on the first 6%',
        core: 'Same as existing employees, if hired on or after 2013-01-01',
      },
    ]);
  });

  it('produces three cohorts when one hire-date limit precedes the grandfather cutoff', () => {
    const form = formWith({ dcCoreHiredOnOrAfter: '2013-01-01' }, { cutoff: '2026-01-01' });
    expect(grandfatheredCohortRows(form, form.dcGrandfather!)).toEqual([
      {
        who: 'Hired before 2013-01-01',
        id: 'existing_employees',
        match: '100% on the first 3%, 50% on the next 2%',
        core: 'No core contribution',
      },
      {
        who: 'Hired 2013-01-01 to before 2026-01-01',
        id: 'existing_employees',
        match: '100% on the first 3%, 50% on the next 2%',
        core: '1% of pay',
      },
      {
        who: 'Hired on or after 2026-01-01',
        id: 'new_hires',
        match: '50% on the first 6%',
        core: '1% of pay',
      },
    ]);
  });

  it('produces four cohorts when all three dates are distinct', () => {
    const form = formWith(
      { dcCoreHiredOnOrAfter: '2013-01-01', dcMatchHiredOnOrAfter: '2018-01-01' },
      { cutoff: '2026-01-01', changeCore: true },
    );
    expect(grandfatheredCohortRows(form, form.dcGrandfather!)).toEqual([
      {
        who: 'Hired before 2013-01-01',
        id: 'existing_employees',
        match: 'No employer match',
        core: 'No core contribution',
      },
      {
        who: 'Hired 2013-01-01 to before 2018-01-01',
        id: 'existing_employees',
        match: 'No employer match',
        core: '1% of pay',
      },
      {
        who: 'Hired 2018-01-01 to before 2026-01-01',
        id: 'existing_employees',
        match: '100% on the first 3%, 50% on the next 2%',
        core: '1% of pay',
      },
      {
        who: 'Hired on or after 2026-01-01',
        id: 'new_hires',
        match: '50% on the first 6%',
        core: '3% of pay',
      },
    ]);
  });

  it('handles dates in reversed order (grandfather cutoff before match and core dates)', () => {
    const form = formWith(
      { dcMatchHiredOnOrAfter: '2020-01-01', dcCoreHiredOnOrAfter: '2025-01-01' },
      { cutoff: '2015-01-01', changeCore: true },
    );
    expect(grandfatheredCohortRows(form, form.dcGrandfather!)).toEqual([
      {
        who: 'Hired before 2015-01-01',
        id: 'existing_employees',
        match: 'No employer match',
        core: 'No core contribution',
      },
      {
        who: 'Hired 2015-01-01 to before 2020-01-01',
        id: 'new_hires',
        match: 'No employer match',
        core: 'No core contribution',
      },
      {
        who: 'Hired 2020-01-01 to before 2025-01-01',
        id: 'new_hires',
        match: '50% on the first 6%',
        core: 'No core contribution',
      },
      {
        who: 'Hired on or after 2025-01-01',
        id: 'new_hires',
        match: '50% on the first 6%',
        core: '3% of pay',
      },
    ]);
  });

  it('merges boundaries when two or three dates coincide', () => {
    const twoCoincide = formWith(
      { dcCoreHiredOnOrAfter: '2015-01-01', dcMatchHiredOnOrAfter: '2015-01-01' },
      { cutoff: '2026-01-01' },
    );
    expect(grandfatheredCohortRows(twoCoincide, twoCoincide.dcGrandfather!)).toEqual([
      {
        who: 'Hired before 2015-01-01',
        id: 'existing_employees',
        match: 'No employer match',
        core: 'No core contribution',
      },
      {
        who: 'Hired 2015-01-01 to before 2026-01-01',
        id: 'existing_employees',
        match: '100% on the first 3%, 50% on the next 2%',
        core: '1% of pay',
      },
      {
        who: 'Hired on or after 2026-01-01',
        id: 'new_hires',
        match: '50% on the first 6%',
        core: '1% of pay',
      },
    ]);

    const coreOnCutoff = formWith({ dcCoreHiredOnOrAfter: '2026-01-01' }, { cutoff: '2026-01-01' });
    expect(grandfatheredCohortRows(coreOnCutoff, coreOnCutoff.dcGrandfather!)).toEqual([
      {
        who: 'Hired before 2026-01-01',
        id: 'existing_employees',
        match: '100% on the first 3%, 50% on the next 2%',
        core: 'No core contribution',
      },
      {
        who: 'Hired on or after 2026-01-01',
        id: 'new_hires',
        match: '50% on the first 6%',
        core: '1% of pay',
      },
    ]);

    const allThreeCoincide = formWith(
      { dcCoreHiredOnOrAfter: '2020-01-01', dcMatchHiredOnOrAfter: '2020-01-01' },
      { cutoff: '2020-01-01', changeCore: true },
    );
    expect(grandfatheredCohortRows(allThreeCoincide, allThreeCoincide.dcGrandfather!)).toEqual([
      {
        who: 'Hired before 2020-01-01',
        id: 'existing_employees',
        match: 'No employer match',
        core: 'No core contribution',
      },
      {
        who: 'Hired on or after 2020-01-01',
        id: 'new_hires',
        match: '50% on the first 6%',
        core: '3% of pay',
      },
    ]);
  });

  it('ignores a hire-date limit for a disabled contribution without splitting cohorts', () => {
    const form = formWith(
      { dcCoreEnabled: false, dcCoreHiredOnOrAfter: '2013-01-01' },
      { cutoff: '2015-01-01' },
    );
    expect(grandfatheredCohortRows(form, form.dcGrandfather!)).toEqual([
      {
        who: 'Hired before 2015-01-01',
        id: 'existing_employees',
        match: '100% on the first 3%, 50% on the next 2%',
        core: 'Off',
      },
      {
        who: 'Hired on or after 2015-01-01',
        id: 'new_hires',
        match: '50% on the first 6%',
        core: 'Off',
      },
    ]);
  });

  it('stays editable when core and match hire-date limits are set', () => {
    const form = formWith(
      { dcCoreHiredOnOrAfter: '2013-01-01', dcMatchHiredOnOrAfter: '2018-01-01' },
      { cutoff: '2026-01-01', changeCore: true },
    );
    const saved = json(payload(form));
    const loaded = load(saved);
    expect(loaded.dcGrandfather).not.toBeNull();
    expect(loaded.dcCoreHiredOnOrAfter).toBe('2013-01-01');
    expect(loaded.dcMatchHiredOnOrAfter).toBe('2018-01-01');
    const edited = { ...loaded, dcCoreHiredOnOrAfter: '2014-01-01' };
    const resaved = save(saved, loaded, edited);
    expect((resaved.dc_plan as Json).core_hired_on_or_after).toBe('2014-01-01');
    expect(resaved.plan_design_assignment).toEqual(saved.plan_design_assignment);
  });
});

describe('per-design none in grandfathered designs (#1430)', () => {
  it('emits exact { family: "none" } payloads for new hires and round-trips cleanly', () => {
    const form = withDesign({ changeMatch: true, changeCore: true });
    form.dcGrandfather!.newHireFormula = {
      ...form.dcGrandfather!.newHireFormula,
      dcMatchMode: 'none',
      dcCoreStatus: 'none',
    };
    expect(grandfatheredDesignErrors(form)).toEqual([]);

    const saved = json(payload(form));
    const designs = saved.plan_design_parameters as Record<string, Json>;
    expect(designs.new_hires.match).toEqual({ family: 'none' });
    expect(designs.new_hires.employer_core).toEqual({ family: 'none' });
    expect(designs.existing_employees.match).toMatchObject({ family: 'deferral_based' });
    expect(designs.existing_employees.employer_core).toMatchObject({ family: 'flat' });

    const loaded = load(saved);
    expect(loaded.dcGrandfather).not.toBeNull();
    expect(loaded.dcGrandfather).toMatchObject({
      enabled: true,
      savedActive: true,
      existingNoMatch: false,
      existingNoCore: false,
      changeMatch: true,
      changeCore: true,
    });
    expect(loaded.dcGrandfather!.newHireFormula.dcMatchMode).toBe('none');
    expect(loaded.dcGrandfather!.newHireFormula.dcCoreStatus).toBe('none');
    // Switching back from none retains valid numeric defaults instead of NaN.
    expect(Number.isFinite(loaded.dcGrandfather!.newHireFormula.dcCoreContributionRate)).toBe(true);
    expect(save(saved, loaded, loaded)).toEqual(saved);
  });

  it('lets existing employees drop match or core while new hires receive them, and round-trips', () => {
    const form = withDesign({
      existingNoMatch: true,
      existingNoCore: true,
      changeMatch: true,
      changeCore: true,
    });
    expect(grandfatheredDesignErrors(form)).toEqual([]);

    const saved = json(payload(form));
    const dcPlan = saved.dc_plan as Json;
    expect(dcPlan.match_enabled).toBe(true);
    expect(dcPlan.match_status).toBe('deferral_based');
    expect(dcPlan.core_enabled).toBe(true);
    expect(dcPlan.core_status).toBe('flat');

    const designs = saved.plan_design_parameters as Record<string, Json>;
    expect(designs.existing_employees.match).toEqual({ family: 'none' });
    expect(designs.existing_employees.employer_core).toEqual({ family: 'none' });
    expect(designs.new_hires.match).toMatchObject({ family: 'deferral_based', cap_percent: 0.03 });
    expect(designs.new_hires.employer_core).toMatchObject({ family: 'flat', contribution_rate: 0.03 });

    const loaded = load(saved);
    expect(loaded.dcGrandfather).toMatchObject({
      enabled: true,
      savedActive: true,
      existingNoMatch: true,
      existingNoCore: true,
      changeMatch: true,
      changeCore: true,
    });
    expect(loaded.dcGrandfather!.newHireFormula.dcMatchMode).toBe('deferral_based');
    expect(loaded.dcGrandfather!.newHireFormula.dcCoreStatus).toBe('flat');
    expect(save(saved, loaded, loaded)).toEqual(saved);
  });

  it('loads engine-expanded none blocks (with zeroed cap/rate) as editable rather than unsupported', () => {
    const form = withDesign({ existingNoCore: true, changeMatch: true, changeCore: true });
    form.dcGrandfather!.newHireFormula.dcMatchMode = 'none';
    const saved = json(payload(form));
    const designs = saved.plan_design_parameters as Record<string, Json>;
    designs.existing_employees.employer_core = {
      family: 'none',
      contribution_rate: 0,
      integration_enabled: false,
      integration_level_mode: 'ss_wage_base',
      integration_level_value: null,
      integration_disparity_rate: 0,
    };
    designs.new_hires.match = { family: 'none', cap_percent: 0, tiers: [] };

    const loaded = load(saved);
    expect(loaded.dcGrandfather).toMatchObject({
      existingNoMatch: false,
      existingNoCore: true,
      changeMatch: true,
      changeCore: true,
    });
    expect(loaded.dcGrandfather!.newHireFormula.dcMatchMode).toBe('none');
  });

  it('accepts none in validation even when page-level integration or schedules are incomplete', () => {
    const form = withDesign({ changeMatch: true, changeCore: true });
    form.dcGrandfather!.newHireFormula = {
      ...form.dcGrandfather!.newHireFormula,
      dcMatchMode: 'none',
      dcMatchTiers: [],
      dcCoreStatus: 'none',
      dcCoreIntegrationEnabled: true,
      dcCoreIntegrationLevelMode: 'fixed_dollar',
      dcCoreIntegrationLevelValue: null,
    };
    expect(grandfatheredDesignErrors(form)).toEqual([]);
    expect(grandfatheredDesignErrors({
      ...form,
      dcCoreStatus: 'none',
      dcCoreIntegrationEnabled: true,
      dcCoreIntegrationLevelMode: 'fixed_dollar',
      dcCoreIntegrationLevelValue: null,
    })).toEqual([]);
    expect(grandfatheredDesignErrors({ ...form, dcCoreStatus: 'none', dcMatchMode: 'none', dcMatchTiers: [] }))
      .toEqual(['Make the existing-employee and new-hire designs differ in employer match, core contribution, or both.']);
  });

  it('shows "No match" and "No core contribution" (never 0%) in summaries and cohort preview', () => {
    const form = withDesign({ existingNoCore: true, changeMatch: true, changeCore: true });
    form.dcGrandfather!.newHireFormula.dcMatchMode = 'none';
    form.dcGrandfather!.newHireFormula.dcCoreIntegrationEnabled = true;

    expect(matchFormulaSummary(form.dcGrandfather!.newHireFormula)).toBe('No match');
    expect(coreFormulaSummary({ ...form.dcGrandfather!.newHireFormula, dcCoreStatus: 'none' })).toBe('No core contribution');

    const rows = grandfatheredCohortRows(form, form.dcGrandfather!);
    expect(rows).toEqual([
      {
        who: 'Hired before 2015-01-01',
        id: 'existing_employees',
        match: '100% on the first 3%, 50% on the next 2%',
        core: 'No core contribution',
      },
      {
        who: 'Hired on or after 2015-01-01',
        id: 'new_hires',
        match: 'No match',
        core: '3% of pay, plus 0% above the integration level',
      },
    ]);
    for (const row of rows) {
      if (row.match.includes('No match')) expect(row.match).not.toContain('0%');
      if (row.core.includes('No core')) expect(row.core).not.toContain('0%');
    }
  });

  it('says off for everyone when page-level status is none, regardless of designs or hire-date limits', () => {
    const form = withDesign(
      { changeMatch: true, changeCore: true, cutoff: '2018-01-01' },
      {
        ...DEFAULT_FORM_DATA,
        dcCoreStatus: 'none',
        dcMatchMode: 'none',
        dcCoreHiredOnOrAfter: '2013-01-01',
        dcMatchHiredOnOrAfter: '2015-01-01',
      },
    );
    expect(grandfatheredCohortRows(form, form.dcGrandfather!)).toEqual([
      {
        who: 'Hired before 2018-01-01',
        id: 'existing_employees',
        match: 'No match (off for everyone)',
        core: 'No core contribution (off for everyone)',
      },
      {
        who: 'Hired on or after 2018-01-01',
        id: 'new_hires',
        match: 'No match (off for everyone)',
        core: 'No core contribution (off for everyone)',
      },
    ]);
  });

  it('dropping match or core for existing employees keeps the page formula for new hires', () => {
    const coreOnly = withDesign({ existingNoCore: true, changeMatch: false, changeCore: false });
    expect(grandfatheredDesignErrors(coreOnly)).toEqual([]);
    const savedCore = json(payload(coreOnly));
    const coreDesigns = savedCore.plan_design_parameters as Record<string, Json>;
    expect(coreDesigns.existing_employees.employer_core).toEqual({ family: 'none' });
    expect(coreDesigns.new_hires.employer_core).toEqual(designParameters(DEFAULT_FORM_DATA).employer_core);
    expect(grandfatheredCohortRows(coreOnly, coreOnly.dcGrandfather!)).toEqual([
      {
        who: 'Hired before 2015-01-01',
        id: 'existing_employees',
        match: '100% on the first 3%, 50% on the next 2%',
        core: 'No core contribution',
      },
      {
        who: 'Hired on or after 2015-01-01',
        id: 'new_hires',
        match: 'Same as existing employees',
        core: '1% of pay',
      },
    ]);
    const loadedCore = load(savedCore);
    expect(loadedCore.dcGrandfather).toMatchObject({
      existingNoMatch: false,
      existingNoCore: true,
      changeMatch: false,
      changeCore: false,
    });
    expect(grandfatheredDesignErrors(loadedCore)).toEqual([]);
    expect(save(savedCore, loadedCore, loadedCore)).toEqual(savedCore);

    const matchOnly = withDesign({ existingNoMatch: true, changeMatch: false, changeCore: false });
    expect(grandfatheredDesignErrors(matchOnly)).toEqual([]);
    const savedMatch = json(payload(matchOnly));
    const matchDesigns = savedMatch.plan_design_parameters as Record<string, Json>;
    expect(matchDesigns.existing_employees.match).toEqual({ family: 'none' });
    expect(matchDesigns.new_hires.match).toEqual(designParameters(DEFAULT_FORM_DATA).match);
    expect(grandfatheredCohortRows(matchOnly, matchOnly.dcGrandfather!)).toEqual([
      {
        who: 'Hired before 2015-01-01',
        id: 'existing_employees',
        match: 'No match',
        core: '1% of pay',
      },
      {
        who: 'Hired on or after 2015-01-01',
        id: 'new_hires',
        match: '100% on the first 3%, 50% on the next 2%',
        core: 'Same as existing employees',
      },
    ]);
    const loadedMatch = load(savedMatch);
    expect(loadedMatch.dcGrandfather).toMatchObject({
      existingNoMatch: true,
      existingNoCore: false,
      changeMatch: false,
      changeCore: false,
    });
    expect(grandfatheredDesignErrors(loadedMatch)).toEqual([]);
    expect(save(savedMatch, loadedMatch, loadedMatch)).toEqual(savedMatch);
  });

  it('blocks identical effective designs on the first save (e.g. no match on both designs)', () => {
    const bothNoMatch = withDesign({ existingNoMatch: true, changeMatch: true, changeCore: false });
    bothNoMatch.dcGrandfather!.newHireFormula.dcMatchMode = 'none';
    const errors = grandfatheredDesignErrors(bothNoMatch);
    expect(errors).toHaveLength(1);
    expect(errors[0]).toMatch(/differ/i);

    const untouchedNewHire = {
      ...DEFAULT_FORM_DATA,
      dcGrandfather: { ...newGrandfatheredDesign(DEFAULT_FORM_DATA), cutoff: '2015-01-01' },
    };
    expect(grandfatheredDesignErrors(untouchedNewHire)).toHaveLength(1);
    expect(grandfatheredDesignErrors(untouchedNewHire)[0]).toMatch(/differ/i);
  });

  it('round-trips every existing × new-hire combination with identical payload and validity', () => {
    const existingCases = [
      ['page', { existingNoMatch: false, existingNoCore: false }],
      ['no_core', { existingNoMatch: false, existingNoCore: true }],
      ['no_match', { existingNoMatch: true, existingNoCore: false }],
      ['neither', { existingNoMatch: true, existingNoCore: true }],
    ] as const;
    const newHireCases = [
      ['unchanged', { changeMatch: false, changeCore: false }, {}],
      ['changed_formula', { changeMatch: true, changeCore: true }, {}],
      ['no_core', { changeMatch: false, changeCore: true }, { dcCoreStatus: 'none' }],
      ['no_match', { changeMatch: true, changeCore: false }, { dcMatchMode: 'none' }],
      ['neither', { changeMatch: true, changeCore: true }, { dcMatchMode: 'none', dcCoreStatus: 'none' }],
    ] as const;
    const identicalPairs = new Set(['page:unchanged', 'no_core:no_core', 'no_match:no_match', 'neither:neither']);

    for (const [existingName, existingFlags] of existingCases) {
      for (const [newHireName, changeFlags, formulaOverrides] of newHireCases) {
        const form = withDesign({ ...existingFlags, ...changeFlags });
        form.dcGrandfather!.newHireFormula = {
          ...form.dcGrandfather!.newHireFormula,
          ...formulaOverrides,
        };
        const errorsBefore = grandfatheredDesignErrors(form);
        const expectedValid = !identicalPairs.has(`${existingName}:${newHireName}`);
        expect(errorsBefore.length === 0, `${existingName} × ${newHireName} before`).toBe(expectedValid);

        const saved = json(payload(form));
        const loaded = load(saved);
        expect(loaded.dcGrandfather, `${existingName} × ${newHireName} loaded`).not.toBeNull();
        const errorsAfter = grandfatheredDesignErrors(loaded);
        expect(errorsAfter.length === 0, `${existingName} × ${newHireName} after`).toBe(expectedValid);
        expect(json(payload(loaded)), `${existingName} × ${newHireName} payload`).toEqual(saved);
        expect(save(saved, loaded, loaded), `${existingName} × ${newHireName} save`).toEqual(saved);
      }
    }
  });

  it('validates the page formula for new hires when existing employees drop that benefit', () => {
    const form = withDesign(
      { existingNoMatch: true, changeMatch: false, changeCore: false },
      { ...DEFAULT_FORM_DATA, dcMatchTiers: [{ deferralMin: 0, deferralMax: 3, matchRate: 200 }] },
    );
    expect(grandfatheredDesignErrors(form)).toContain('New hires’ match: rates must be between 0% and 100%.');
  });
});

describe('assignment rule order warning (#1430)', () => {
  it('returns null for absent, single, or descending cutoff rules', () => {
    expect(assignmentRuleOrderWarning({})).toBeNull();
    expect(assignmentRuleOrderWarning({
      plan_design_assignment: {
        default_plan_design_id: 'a',
        rules: [{ cutoff: '2020-01-01', plan_design_id: 'b' }],
      },
    })).toBeNull();
    expect(assignmentRuleOrderWarning({
      plan_design_assignment: {
        default_plan_design_id: 'a',
        rules: [
          { cutoff: '2020-01-01', plan_design_id: 'c' },
          { cutoff: '2015-01-01', plan_design_id: 'b' },
        ],
      },
    })).toBeNull();
  });

  it('warns without blocking save when rules are ascending or duplicate', () => {
    const ascending = assignmentRuleOrderWarning({
      plan_design_assignment: {
        default_plan_design_id: 'a',
        rules: [
          { cutoff: '2015-01-01', plan_design_id: 'b' },
          { cutoff: '2020-01-01', plan_design_id: 'c' },
        ],
      },
    });
    expect(ascending).toContain('2015-01-01');
    expect(ascending).toContain('2020-01-01');
    expect(ascending).toContain('fail');
    expect(ascending).toContain('newest cutoff date comes first');

    const duplicate = assignmentRuleOrderWarning({
      plan_design_assignment: {
        default_plan_design_id: 'a',
        rules: [
          { cutoff: '2020-01-01', plan_design_id: 'b' },
          { cutoff: '2020-01-01', plan_design_id: 'c' },
        ],
      },
    });
    expect(duplicate).toContain('2020-01-01');
    expect(duplicate).toContain('fail');
    expect(grandfatheredDesignSummary(DEFAULT_FORM_DATA, true, ascending)).toContain('out of order');
  });
});
