import { useId } from 'react';
import { NumericInput, validateNumericInputs } from './config/NumericInput';
import { percentText, snapRate, stepRate, typedPercentToRate, type RateBounds } from './calibrationScenario';

export interface RateSlider extends RateBounds {
  label: string;
  hint?: string;
}

/**
 * A new search reads every typed rate, so it waits while one holds an
 * unfinished or out-of-range entry (opening a collapsed section to show it).
 * Resuming reads the saved result instead.
 */
export const typedRatesReady = (resuming: boolean): boolean => resuming || validateNumericInputs();

/** A labeled percentage slider with a typed field for exact values (3.4%, 3.42%). */
export function RateSliderRow({ s, value, onChange }: {
  s: RateSlider;
  value: number;
  onChange: (rate: number) => void;
}) {
  const id = useId();
  return (
    <div>
      {/* The field's error is a direct child; it takes its own row below the label. */}
      <div className="flex flex-wrap items-start gap-x-1 text-sm font-medium text-ink-muted [&>[role=alert]]:order-last [&>[role=alert]]:basis-full">
        <label id={`${id}-label`} htmlFor={`${id}-field`} className="min-w-0 flex-1 pr-1">
          {s.label}
          {s.hint && <span className="ml-2 text-xs font-normal text-ink-subtle">{s.hint}</span>}
        </label>
        <NumericInput
          id={`${id}-field`}
          min={s.min * 100}
          max={s.max * 100}
          value={percentText(value * 100)}
          aria-describedby={`${id}-unit`}
          onChange={(e) => onChange(typedPercentToRate(Number(e.currentTarget.value), s))}
          onKeyDown={(e) => {
            if (e.key !== 'ArrowUp' && e.key !== 'ArrowDown') return;
            e.preventDefault();
            onChange(stepRate(value, e.key === 'ArrowUp' ? 1 : -1, s));
          }}
          className="w-16 shrink-0 rounded-md border border-border-strong bg-surface-raised px-1.5 py-0.5 text-right text-sm text-brand-ink focus:border-brand-green focus:ring-brand-green"
        />
        <span id={`${id}-unit`} className="shrink-0 text-brand-ink">%</span>
      </div>
      <input
        type="range"
        min={s.min}
        max={s.max}
        step={s.step}
        value={value}
        aria-labelledby={`${id}-label`}
        aria-valuetext={`${percentText(value * 100)}%`}
        onChange={(e) => onChange(snapRate(Number(e.currentTarget.value), s))}
        className="w-full accent-brand-green"
      />
    </div>
  );
}
