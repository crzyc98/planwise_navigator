import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';

import { PlanDesignModal } from './PlanDesignModal';
import { derivePlanSummary } from './ScenarioCostComparison';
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
