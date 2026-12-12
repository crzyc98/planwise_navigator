import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';

import type { TimelineYearData } from '../../services/api';
import TimelineYear, {
  formatEligibilityReason,
  formatEmployerEligibility,
} from './TimelineYear';

function makeYear(overrides: Partial<NonNullable<TimelineYearData['state']>> = {}): TimelineYearData {
  return {
    simulation_year: 2025,
    events: [],
    state: {
      simulation_year: 2025,
      employment_status: 'active',
      detailed_status_code: 'active',
      current_compensation: 100000,
      prorated_annual_compensation: 100000,
      level_id: 2,
      current_age: 40,
      current_tenure: 15,
      eligibility_status: 'eligible',
      is_enrolled: true,
      enrollment_date: '2015-01-01',
      current_deferral_rate: 0.06,
      participation_status: 'participating',
      total_deferral_escalations: 0,
      ytd_contributions: 6000,
      pre_tax_contributions: 5100,
      roth_contributions: 900,
      employer_match_amount: 3000,
      employer_core_amount: 0,
      total_employer_contributions: 3000,
      irs_limit_reached: false,
      eligible_for_core: null,
      core_eligibility_reason: null,
      eligible_for_match: null,
      match_eligibility_reason: null,
      contribution_source_policy: 'legacy_unverified',
      assumed_roth_fraction: null,
      contribution_source_version: null,
      mandatory_roth_status: 'not_evaluated',
      mandatory_roth_required: null,
      mandatory_roth_reallocated: null,
      prior_year_employer_fica_wages: null,
      prior_year_wage_basis: null,
      prior_year_wage_provenance: null,
      source_employer_id: null,
      source_wage_year: null,
      source_year_end_age: null,
      mandatory_roth_threshold: null,
      mandatory_roth_threshold_basis: null,
      mandatory_roth_threshold_provenance: null,
      mandatory_roth_rule_version: null,
      contribution_source_assumptions: 'Unverified',
      ...overrides,
    },
  };
}

describe('TimelineYear eligibility labels', () => {
  it('turns every known reason code into a short plain label', () => {
    expect(formatEligibilityReason('design_excluded')).toBe('Plan design has no contribution');
    expect(formatEligibilityReason('hired_before_cutoff')).toBe('Hired before cutoff');
    expect(formatEligibilityReason('missing_hire_date')).toBe('Missing hire date');
    expect(formatEligibilityReason('insufficient_hours')).toBe('Under hours requirement');
    expect(formatEligibilityReason('insufficient_tenure')).toBe('Under service requirement');
    expect(formatEligibilityReason('inactive_eoy')).toBe('Not active at year end');
    expect(formatEligibilityReason('backward_compatibility_simple_rule')).toBe(
      'Not active at year end or under 1,000 hours',
    );
    expect(formatEligibilityReason('eligible')).toBeNull();
    expect(formatEligibilityReason(null)).toBeNull();
    expect(formatEligibilityReason('custom_reason_code')).toBe('Custom reason code');
  });

  it('describes only an excluded employee', () => {
    expect(formatEmployerEligibility(null, 'hired_before_cutoff')).toBeNull();
    expect(formatEmployerEligibility(true, 'backward_compatibility_simple_rule')).toBeNull();
    expect(formatEmployerEligibility(false, 'design_excluded')).toBe(
      'Not eligible (Plan design has no contribution)',
    );
    expect(formatEmployerEligibility(false, 'hired_before_cutoff')).toBe(
      'Not eligible (Hired before cutoff)',
    );
    expect(formatEmployerEligibility(false, null)).toBe('Not eligible');
  });

  it('renders a row only for a contribution the employee is excluded from', () => {
    const legacyHtml = renderToStaticMarkup(React.createElement(TimelineYear, { year: makeYear() }));
    expect(legacyHtml).not.toContain('Core eligibility');
    expect(legacyHtml).not.toContain('Match eligibility');

    const html = renderToStaticMarkup(
      React.createElement(TimelineYear, {
        year: makeYear({
          eligible_for_core: false,
          core_eligibility_reason: 'hired_before_cutoff',
          eligible_for_match: true,
          match_eligibility_reason: null,
        }),
      }),
    );
    expect(html).toContain('Core eligibility');
    expect(html).toContain('Not eligible (Hired before cutoff)');
    expect(html).not.toContain('Match eligibility');
  });
});
