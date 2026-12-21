import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';
import { InputField } from './InputField';
import { numericError } from './NumericInput';
import { applyResolvedFormData } from './resolvedFormData';
import { DEFAULT_FORM_DATA } from './constants';
import { buildConfigPayload } from './buildConfigPayload';
import { applyConfigEdits } from './configEdits';

describe('fractional minimum entry age & entry-gate Studio controls', () => {
  it('permits fractional 20.5 and empty clearing for minimum entry age inputs', () => {
    expect(numericError('20.5', { min: 0, max: 65, integer: false, allowEmpty: true })).toBe('');
    expect(numericError('', { min: 0, max: 65, integer: false, allowEmpty: true })).toBe('');
    expect(numericError('20.5', { min: 0, max: 65, integer: true, allowEmpty: false })).toBe('Enter a whole number.');

    const html = renderToStaticMarkup(
      <InputField
        label="Core minimum entry age"
        name="dcCoreMinimumAge"
        value="20.5"
        onChange={() => {}}
        type="number"
        step="0.5"
        integer={false}
        allowEmpty
        suffix="Years"
        min={0}
        max={65}
      />,
    );
    expect(html).toContain('inputMode="decimal"');
    expect(html).toContain('value="20.5"');
  });

  it('hydrates active match entry gates even when apply_eligibility is false', () => {
    const resolved = applyResolvedFormData(
      {
        employer_match: {
          apply_eligibility: false,
          eligibility: {
            minimum_hours_annual: 1500,
            waiting_period_months: 6,
            entry_date_frequency: 'quarterly',
            minimum_age: 20.5,
          },
        },
      },
      DEFAULT_FORM_DATA,
    );
    // Legacy allocation rule stays at default 1000, while entry gates reflect SQL behavior.
    expect(resolved.dcMatchMinHoursAnnual).toBe(1000);
    expect(resolved.dcMatchWaitingPeriodMonths).toBe(6);
    expect(resolved.dcMatchEntryDateFrequency).toBe('quarterly');
    expect(resolved.dcMatchMinimumAge).toBe('20.5');
  });

  it('preserves zero-weight hours bands during Studio diff edits', () => {
    const initial = applyResolvedFormData(
      {
        new_hire_hours_distribution: [
          { annual_hours: 300, weight: 0, pay_factor: 0.15, label: '0-499' },
          { annual_hours: 2080, weight: 1, pay_factor: 1.0, label: '2000+' },
        ],
        scale_new_hire_pay_by_hours: true,
      },
      DEFAULT_FORM_DATA,
    );
    expect(initial.newHireHoursDistribution).toHaveLength(2);
    const before = buildConfigPayload(initial, null, null);
    const edited = {
      ...initial,
      newHireHoursDistribution: initial.newHireHoursDistribution.map((row, idx) =>
        idx === 1 ? { ...row, payFactor: 0.8 } : row,
      ),
    };
    const after = buildConfigPayload(edited, null, null);
    const merged = applyConfigEdits(before as Record<string, unknown>, before, after) as Record<string, unknown>;
    const dist = (merged.workforce as Record<string, unknown>).new_hire_hours_distribution as Array<Record<string, unknown>>;
    expect(dist).toHaveLength(2);
    expect(dist[0]).toMatchObject({ annual_hours: 300, weight: 0 });
    expect(dist[1]).toMatchObject({ annual_hours: 2080, weight: 1, pay_factor: 0.8 });
  });
});
