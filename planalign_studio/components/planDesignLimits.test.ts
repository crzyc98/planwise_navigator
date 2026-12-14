import { readFileSync } from 'node:fs';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';

import { PlanDesignModal } from './PlanDesignModal';
import { derivePlanSummary } from './ScenarioCostComparison';
import { describeAssignedDesigns } from './planDesignDescriptions';
import { displayedHiredOnOrAfter, effectiveHiredOnOrAfter } from './planDesignLimits';

describe('effectiveHiredOnOrAfter', () => {
  it('applies dc_plan precedence over engine keys and treats null/blank as cleared', () => {
    expect(effectiveHiredOnOrAfter(null, 'core')).toBeNull();
    expect(effectiveHiredOnOrAfter({}, 'match')).toBeNull();

    const engineOnly = {
      employer_core_contribution: { eligibility: { hired_on_or_after: '2013-01-01' } },
      employer_match: { eligibility: { hired_on_or_after: '2014-06-01' } },
    };
    expect(effectiveHiredOnOrAfter(engineOnly, 'core')).toBe('2013-01-01');
    expect(effectiveHiredOnOrAfter(engineOnly, 'match')).toBe('2014-06-01');

    const replaced = {
      ...engineOnly,
      dc_plan: {
        core_hired_on_or_after: '2018-01-01',
        match_hired_on_or_after: '2019-01-01',
      },
    };
    expect(effectiveHiredOnOrAfter(replaced, 'core')).toBe('2018-01-01');
    expect(effectiveHiredOnOrAfter(replaced, 'match')).toBe('2019-01-01');

    for (const cleared of [null, '', '   ']) {
      const cfg = {
        ...engineOnly,
        dc_plan: { core_hired_on_or_after: cleared, match_hired_on_or_after: cleared },
      };
      expect(effectiveHiredOnOrAfter(cfg, 'core')).toBeNull();
      expect(effectiveHiredOnOrAfter(cfg, 'match')).toBeNull();
    }
  });
});

describe('derivePlanSummary (Cost Comparison plan card)', () => {
  const baseDc = {
    core_enabled: true,
    core_status: 'flat',
    core_contribution_rate_percent: 3,
    match_enabled: true,
    match_status: 'deferral_based',
    match_tiers: [{ employee_min: 0, employee_max: 0.06, match_rate: 0.5 }],
    match_cap_percent: 0.03,
  };

  it('is unchanged when no hire-date limit is set', () => {
    expect(derivePlanSummary(null)).toBeNull();
    expect(derivePlanSummary({})).toBeNull();
    expect(derivePlanSummary({ dc_plan: baseDc })).toEqual({
      core: 'Flat 3% of eligible compensation.',
      match: '50% on the first 6% deferred.',
    });
  });

  it('states core and match hire-date limits from dc_plan, engine keys, or overrides', () => {
    expect(
      derivePlanSummary({
        dc_plan: {
          ...baseDc,
          core_hired_on_or_after: '2013-01-01',
          match_hired_on_or_after: '2015-01-01',
        },
      }),
    ).toEqual({
      core: 'Flat 3% of eligible compensation. Applies only to employees hired on or after 2013-01-01.',
      match: '50% on the first 6% deferred. Applies only to employees hired on or after 2015-01-01.',
    });

    // Engine-key-only config (no dc_plan) still reports the hire-date limit.
    expect(
      derivePlanSummary({
        employer_core_contribution: { eligibility: { hired_on_or_after: '2013-01-01' } },
      }),
    ).toEqual({
      core: 'Applies only to employees hired on or after 2013-01-01 (formula not recorded).',
      match: 'Formula not recorded.',
    });

    // Cleared dc_plan key reverts to unchanged output.
    expect(
      derivePlanSummary({
        employer_core_contribution: { eligibility: { hired_on_or_after: '2013-01-01' } },
        employer_match: { eligibility: { hired_on_or_after: '2014-01-01' } },
        dc_plan: {
          ...baseDc,
          core_hired_on_or_after: null,
          match_hired_on_or_after: '',
        },
      }),
    ).toEqual({
      core: 'Flat 3% of eligible compensation.',
      match: '50% on the first 6% deferred.',
    });
  });

  it('does not append hire-date limits when core or match is disabled', () => {
    expect(
      derivePlanSummary({
        dc_plan: {
          ...baseDc,
          core_enabled: false,
          core_hired_on_or_after: '2013-01-01',
          match_enabled: false,
          match_hired_on_or_after: '2015-01-01',
        },
      }),
    ).toEqual({
      core: 'Disabled — this scenario pays no employer core contribution.',
      match: 'Disabled — this scenario pays no employer match.',
    });
  });
});

describe('a contribution switched off in the engine section', () => {
  it('states no hire-date limit when the config has no dc_plan', () => {
    expect(derivePlanSummary({
      employer_core_contribution: { enabled: false, eligibility: { hired_on_or_after: '2013-01-01' } },
    })).toBeNull();
    expect(derivePlanSummary({
      employer_match: { enabled: false, eligibility: { hired_on_or_after: '2013-01-01' } },
    })?.match).toContain('hired on or after 2013-01-01');
  });
});

describe('a run-wide match status of none', () => {
  it('states no match hire-date limit', () => {
    expect(displayedHiredOnOrAfter({
      dc_plan: { match_status: 'none', match_hired_on_or_after: '2020-01-01' },
    }, 'match')).toBeNull();
  });
});

describe('a none status set only in the engine section', () => {
  it('reads as off on the Cost Comparison card', () => {
    const summary = derivePlanSummary({
      dc_plan: { core_contribution_rate_percent: 3, match_enabled: true },
      employer_core_contribution: { status: 'none' },
      employer_match: { employer_match_status: 'none' },
    });
    expect(summary?.core).toContain('no employer core contribution');
    expect(summary?.match).toContain('no employer match');
  });
});

describe('PlanDesignModal hire-date limits', () => {
  const renderModal = (config: Record<string, unknown> | null) =>
    renderToStaticMarkup(React.createElement(PlanDesignModal, { config, onClose: () => {} }));

  it('omits Hire Date Limit rows when no dates are set', () => {
    const html = renderModal({
      dc_plan: {
        core_enabled: true,
        core_status: 'flat',
        core_contribution_rate_percent: 3,
        match_enabled: true,
      },
    });
    expect(html).not.toContain('Hire Date Limit');
  });

  it('shows core and match hire-date limits when set via dc_plan or engine keys', () => {
    const fromDcPlan = renderModal({
      dc_plan: {
        core_enabled: true,
        core_status: 'flat',
        core_contribution_rate_percent: 3,
        core_hired_on_or_after: '2013-01-01',
        match_enabled: true,
        match_hired_on_or_after: '2016-07-01',
      },
    });
    expect(fromDcPlan).toContain('Applies only to employees hired on or after 2013-01-01');
    expect(fromDcPlan).toContain('Applies only to employees hired on or after 2016-07-01');

    const engineOnly = renderModal({
      employer_core_contribution: { eligibility: { hired_on_or_after: '2013-01-01' } },
      employer_match: { eligibility: { hired_on_or_after: '2015-01-01' } },
    });
    expect(engineOnly).toContain('Applies only to employees hired on or after 2013-01-01');
    expect(engineOnly).toContain('Applies only to employees hired on or after 2015-01-01');

    const cleared = renderModal({
      employer_core_contribution: { eligibility: { hired_on_or_after: '2013-01-01' } },
      employer_match: { eligibility: { hired_on_or_after: '2015-01-01' } },
      dc_plan: {
        core_enabled: true,
        core_hired_on_or_after: null,
        match_enabled: true,
        match_hired_on_or_after: '',
      },
    });
    expect(cleared).not.toContain('Hire Date Limit');
  });
});

describe('grandfathered plan summaries in Cost Comparison and PlanDesignModal (#1430)', () => {
  const renderModal = (config: Record<string, unknown> | null) =>
    renderToStaticMarkup(React.createElement(PlanDesignModal, { config, onClose: () => {} }));

  const grandfatheredConfig = {
    dc_plan: {
      core_enabled: true,
      core_status: 'flat',
      core_contribution_rate_percent: 3,
      match_enabled: true,
      match_status: 'deferral_based',
      match_tiers: [{ employee_min: 0, employee_max: 0.06, match_rate: 0.5 }],
      match_cap_percent: 0.03,
    },
    plan_design_assignment: {
      default_plan_design_id: 'existing_employees',
      rules: [{ type: 'hire_date_cutoff', cutoff: '2018-01-01', plan_design_id: 'new_hires' }],
    },
    plan_design_parameters: {
      existing_employees: {
        match: {
          family: 'deferral_based',
          cap_percent: 0.04,
          tiers: [
            { employee_min: 0, employee_max: 0.03, match_rate: 1 },
            { employee_min: 0.03, employee_max: 0.05, match_rate: 0.5 },
          ],
        },
        employer_core: { family: 'flat', contribution_rate: 0.03, integration_enabled: false },
      },
      new_hires: {
        match: { family: 'none' },
        employer_core: { family: 'none' },
      },
    },
  };

  it('returns null from describeAssignedDesigns for single-design configs', () => {
    expect(describeAssignedDesigns(null)).toBeNull();
    expect(describeAssignedDesigns({ dc_plan: grandfatheredConfig.dc_plan })).toBeNull();
    expect(describeAssignedDesigns({
      plan_design_assignment: { default_plan_design_id: 'only', rules: [] },
    })).toBeNull();
    expect(describeAssignedDesigns({
      plan_design_assignment: {
        default_plan_design_id: 'only',
        rules: [{ cutoff: '2018-01-01', plan_design_id: 'only' }],
      },
    })).toBeNull();
  });

  it('describes each design with who it covers and uses "No match" / "No core contribution" for none', () => {
    const summary = derivePlanSummary(grandfatheredConfig);
    expect(summary?.match).toBe(
      'Hired before 2018-01-01 (existing_employees): 100% of the first 3%, then 50% of the next 2% deferred (up to 4% of pay). ' +
      'Hired on or after 2018-01-01 (new_hires): No match.',
    );
    expect(summary?.core).toBe(
      'Hired before 2018-01-01 (existing_employees): 3% of pay. ' +
      'Hired on or after 2018-01-01 (new_hires): No core contribution.',
    );
    expect(summary?.match).not.toMatch(/(?<![\d.])0%/);
    expect(summary?.core).not.toMatch(/(?<![\d.])0%/);

    const html = renderModal(grandfatheredConfig);
    expect(html).toContain('Plan Designs (Grandfathered)');
    expect(html).toContain('Hired before 2018-01-01');
    expect(html).toContain('Hired on or after 2018-01-01');
    expect(html).toContain('existing_employees');
    expect(html).toContain('new_hires');
    expect(html).toContain('No match');
    expect(html).toContain('No core contribution');
  });

  it('respects run-wide off switches over per-design formulas', () => {
    const runWideOff = {
      ...grandfatheredConfig,
      dc_plan: {
        ...grandfatheredConfig.dc_plan,
        core_status: 'none',
        match_enabled: false,
      },
    };
    const summary = derivePlanSummary(runWideOff);
    expect(summary?.core).toBe('Disabled — this scenario pays no employer core contribution.');
    expect(summary?.match).toBe('Disabled — this scenario pays no employer match.');

    const html = renderModal(runWideOff);
    expect(html).toContain('No core contribution (off for everyone)');
    expect(html).toContain('No match (off for everyone)');
  });

  it('supports three-cohort grandfathered assignments with middle date ranges', () => {
    const threeDesigns = {
      plan_design_assignment: {
        default_plan_design_id: 'legacy',
        rules: [
          { cutoff: '2022-01-01', plan_design_id: 'newest' },
          { cutoff: '2018-01-01', plan_design_id: 'mid' },
        ],
      },
      plan_design_parameters: {
        legacy: {
          match: { family: 'none' },
          employer_core: { family: 'graded_by_service', graded_schedule: [{ min_years: 0, max_years: null, rate: 0.025 }] },
        },
        mid: {
          match: { family: 'deferral_based', cap_percent: 0.03, tiers: [{ employee_min: 0, employee_max: 0.06, match_rate: 0.5 }] },
          employer_core: { family: 'age_banded', age_schedule: [{ min_age: 0, max_age: 40, rate: 2 }, { min_age: 40, max_age: null, rate: 4 }] },
        },
        newest: {
          match: { family: 'deferral_based', cap_percent: 0.04, tiers: [{ employee_min: 0, employee_max: 0.04, match_rate: 1 }] },
          employer_core: { family: 'none' },
        },
      },
    };
    const summary = derivePlanSummary(threeDesigns);
    expect(summary?.core).toContain('Hired before 2018-01-01 (legacy): By years of service: 2.5% (0+ years).');
    expect(summary?.core).toContain('Hired 2018-01-01 to before 2022-01-01 (mid): By age: 2% (0–40 age), 4% (40+ age).');
    expect(summary?.core).toContain('Hired on or after 2022-01-01 (newest): No core contribution.');
    expect(summary?.match).toContain('Hired before 2018-01-01 (legacy): No match.');
  });

  it('matches the shared Python/TypeScript plan-design description fixture', () => {
    interface SharedCase {
      name: string;
      config: Record<string, unknown>;
      expected: Array<{
        id: string;
        who: string;
        match: string;
        core: string;
        match_is_none: boolean;
        core_is_none: boolean;
      }>;
    }
    const cases: SharedCase[] = JSON.parse(
      readFileSync(new URL('../../tests/fixtures/plan_design_descriptions/cases.json', import.meta.url), 'utf8'),
    );
    for (const entry of cases) {
      const result = describeAssignedDesigns(entry.config);
      expect(result, entry.name).toEqual(
        entry.expected.map(item => ({
          id: item.id,
          who: item.who,
          match: item.match,
          core: item.core,
          matchIsNone: item.match_is_none,
          coreIsNone: item.core_is_none,
        })),
      );
    }
  });

  it('describes a single assigned design from its resolved plan_design_parameters block in Cost Comparison', () => {
    const singleWithParams = {
      dc_plan: {
        match_enabled: true,
        match_status: 'deferral_based',
        match_tiers: [{ employee_min: 0, employee_max: 0.06, match_rate: 0.5 }],
        match_cap_percent: 0.03,
        core_enabled: true,
        core_status: 'flat',
        core_contribution_rate_percent: 2,
      },
      plan_design_assignment: { default_plan_design_id: 'only', rules: [] },
      plan_design_parameters: {
        only: {
          match: { family: 'none' },
          employer_core: { family: 'flat', contribution_rate: 0.04, integration_enabled: false },
        },
      },
    };
    expect(derivePlanSummary(singleWithParams)).toEqual({
      match: 'No match.',
      core: '4% of pay.',
    });
  });

  it('never throws on malformed plan_design_assignment or plan_design_parameters shapes', () => {
    const badConfigs: Array<Record<string, unknown>> = [
      {
        plan_design_assignment: {
          default_plan_design_id: 'a',
          rules: [
            { cutoff: null, plan_design_id: 'b' },
            { cutoff: 'not-a-date', plan_design_id: 'c' },
          ],
        },
        plan_design_parameters: 'not-a-map',
      },
      {
        plan_design_assignment: {
          default_plan_design_id: 'a',
          rules: [{ cutoff: '2020-01-01', plan_design_id: 'b' }],
        },
        plan_design_parameters: {
          a: {
            match: { family: 'deferral_based', tiers: [null, { employee_min: 0, employee_max: 0.04, match_rate: 1 }] },
            employer_core: { family: 'flat', contribution_rate: '5%' },
          },
          b: {
            match: { family: 'deferral_based', cap_percent: '4%', tiers: [{ employee_min: 0, employee_max: 0.04, match_rate: 1 }] },
            employer_core: { family: 'points_based', points_schedule: [null] },
          },
        },
      },
    ];
    for (const cfg of badConfigs) {
      expect(() => describeAssignedDesigns(cfg)).not.toThrow();
      expect(() => derivePlanSummary(cfg)).not.toThrow();
    }
    const second = describeAssignedDesigns(badConfigs[1]);
    expect(second?.[0].match).toBe('Not recorded');
    expect(second?.[0].core).toBe('Not recorded');
    expect(second?.[1].match).toBe('Not recorded');
    expect(second?.[1].core).toBe('Not recorded');
  });
});

describe('derivePlanSummary with assigned designs that set no formula of their own', () => {
  it('states the page formula instead of "Uses plan-wide ..."', () => {
    const dc = { core_enabled: true, core_status: 'flat', core_contribution_rate_percent: 3, match_enabled: true, match_status: 'deferral_based', match_cap_percent: 0.03, match_tiers: [{ employee_min: 0, employee_max: 0.03, match_rate: 1 }] };
    const assignment = {
      default_plan_design_id: 'legacy_design',
      rules: [{ type: 'hire_date_cutoff', cutoff: '2026-01-01', plan_design_id: 'current_design' }],
    };
    const summary = derivePlanSummary({ dc_plan: dc, plan_design_assignment: assignment });
    expect(summary).toEqual(derivePlanSummary({ dc_plan: dc }));
    expect(summary?.core).toBe('Flat 3% of eligible compensation.');
  });
});
