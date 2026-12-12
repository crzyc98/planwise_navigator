import { describe, expect, it } from 'vitest';

import {
  savingsRateDenominatorLabel,
  savingsRateSubtitle,
  savingsRateTooltipDenominator,
} from './DCPlanAnalytics';

describe('DCPlanAnalytics savings-rate denominator labels', () => {
  it('states that excluded employees pay is included when excludeZeros is false', () => {
    expect(savingsRateDenominatorLabel(false)).toContain('All-employee pay');
    expect(savingsRateDenominatorLabel(false)).toContain('excluded from match or core');

    const tooltip = savingsRateTooltipDenominator(false, 2_500_000);
    expect(tooltip).toContain('$2.50M');
    expect(tooltip).toContain('all-employee pay');
    expect(tooltip).toContain('excluded from match or core');

    expect(savingsRateSubtitle(false)).toContain('all-employee prorated pay');
    expect(savingsRateSubtitle(false)).toContain('excluded from match or core');
  });

  it('states that only positive recipients pay is included when excludeZeros is true', () => {
    expect(savingsRateDenominatorLabel(true)).toContain('Positive-recipient pay only');
    expect(savingsRateDenominatorLabel(true)).toContain('excludes non-recipients and ineligible employees');

    const tooltip = savingsRateTooltipDenominator(true, 2_500_000);
    expect(tooltip).toContain('positive-recipient pay only');
    expect(tooltip).toContain('excludes non-recipients and ineligible employees');

    expect(savingsRateSubtitle(true)).toContain('received a positive amount');
    expect(savingsRateSubtitle(true)).toContain('excludes non-recipients and ineligible employees');
  });
});
