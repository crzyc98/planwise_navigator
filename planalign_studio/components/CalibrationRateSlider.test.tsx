import React, { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { RateSliderRow, typedRatesReady, type RateSlider } from './CalibrationRateSlider';
import { NumericInput } from './config/NumericInput';

vi.mock('react', async original => ({
  ...await original<typeof import('react')>(),
  useId: () => 'rate',
}));

const payGrowth: RateSlider = { label: 'Average Pay Growth', min: 0, max: 0.1, step: 0.001 };

type FieldProps = React.ComponentProps<typeof NumericInput>;

/** The typed field element RateSliderRow renders (its props carry the handlers). */
function field(value: number, onChange = vi.fn()): React.ReactElement<FieldProps> {
  const row = RateSliderRow({ s: payGrowth, value, onChange }) as React.ReactElement<{ children: React.ReactElement[] }>;
  const header = row.props.children[0] as React.ReactElement<{ children: React.ReactElement[] }>;
  const input = header.props.children.find(child => child.type === NumericInput);
  if (!input) throw new Error('no typed field');
  return input as React.ReactElement<FieldProps>;
}

const typed = (value: string) => ({ currentTarget: { value } }) as unknown as React.ChangeEvent<HTMLInputElement>;
const key = (name: string) => ({ key: name, preventDefault: vi.fn() }) as unknown as React.KeyboardEvent<HTMLInputElement>;

describe('typed rate field', () => {
  it('sends 3.42 as typed, and shows it back unchanged so the draft is never rewritten', () => {
    const onChange = vi.fn();
    field(0.034, onChange).props.onChange!(typed('3.42'));
    expect(onChange).toHaveBeenCalledWith(0.0342);
    expect(field(0.0342).props.value).toBe('3.42');
  });

  it('shows on-grid rates with one decimal and off-grid saved rates in full', () => {
    expect(field(0.03).props.value).toBe('3.0');
    expect(field(0.034).props.value).toBe('3.4');
    expect(field(0.0325).props.value).toBe('3.25');
  });

  it('steps 0.1 point with the arrow keys, clamped, and leaves other keys alone', () => {
    const onChange = vi.fn();
    const up = key('ArrowUp');
    field(0.0342, onChange).props.onKeyDown!(up);
    field(0.1, onChange).props.onKeyDown!(key('ArrowUp'));
    field(0.034, onChange).props.onKeyDown!(key('ArrowDown'));
    const other = key('5');
    field(0.034, onChange).props.onKeyDown!(other);
    expect(onChange.mock.calls).toEqual([[0.0352], [0.1], [0.033]]);
    expect(up.preventDefault).toHaveBeenCalled();
    expect(other.preventDefault).not.toHaveBeenCalled();
  });

  it('names the unit for assistive tech and reads the slider as a percent', () => {
    const html = renderToStaticMarkup(createElement(RateSliderRow, { s: payGrowth, value: 0.0325, onChange: vi.fn() }));
    expect(html).toContain('aria-describedby="rate-unit"');
    expect(html).toContain('<span id="rate-unit" class="shrink-0 text-brand-ink">%</span>');
    expect(html).toMatch(/<input type="range"[^>]*step="0.001"[^>]*aria-valuetext="3.25%"/);
  });
});

describe('calibrating with a typed rate', () => {
  afterEach(() => vi.unstubAllGlobals());

  function pageWithField(customError: boolean) {
    const details = { open: false, parentElement: null };
    vi.stubGlobal('HTMLDetailsElement', function HTMLDetailsElement() {});
    Object.setPrototypeOf(details, (globalThis as unknown as { HTMLDetailsElement: { prototype: object } }).HTMLDetailsElement.prototype);
    const input = {
      validity: { customError }, matches: () => false, parentElement: details,
      focus: vi.fn(), reportValidity: vi.fn(),
    };
    vi.stubGlobal('document', { querySelectorAll: () => [input] });
    return { details, input };
  }

  it('waits while a field holds an invalid entry, opening the collapsed section that holds it', () => {
    const { details, input } = pageWithField(true);
    expect(typedRatesReady(false)).toBe(false);
    expect(details.open).toBe(true);
    expect(input.focus).toHaveBeenCalled();
    expect(input.reportValidity).toHaveBeenCalled();
  });

  it('runs when every field is valid, and a resume never waits', () => {
    pageWithField(false);
    expect(typedRatesReady(false)).toBe(true);
    pageWithField(true);
    expect(typedRatesReady(true)).toBe(true);
  });
});
