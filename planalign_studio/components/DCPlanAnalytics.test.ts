import { describe, expect, it } from 'vitest';

import {
  savingsRateDenominatorLabel,
  savingsRateSubtitle,
  savingsRateTooltipDenominator,
} from './DCPlanAnalytics';

describe('DCPlanAnalytics savings-rate denominator labels', () => {
  it('names plan-eligible pay, including excluded employees, when zeros are included', () => {
    expect(savingsRateDenominatorLabel(false)).toBe("Plan-eligible employees' pay (includes employees excluded from match or core)");
    const tooltip = savingsRateTooltipDenominator(false, 2_500_000);
    expect(tooltip).toContain('$2.50M prorated plan-eligible pay');
    expect(tooltip).toContain('includes employees excluded from match or core');
    expect(savingsRateSubtitle(false)).toContain('prorated plan-eligible pay, including non-contributors and employees excluded from match or core');
  });

  it('names recipients\' pay only when zeros are excluded', () => {
    expect(savingsRateDenominatorLabel(true)).toContain('Pay of employees who received each contribution');
    expect(savingsRateTooltipDenominator(true, 2_500_000)).toContain('leaves out employees excluded from match or core');
    expect(savingsRateSubtitle(true)).toContain('employees excluded from match or core are left out');
  });
});
