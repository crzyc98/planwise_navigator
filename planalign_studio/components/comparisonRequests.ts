/**
 * Keeps Cost Comparison's figures and exports tied to the request the controls
 * currently describe (#1462).
 */

/** Identifies a request by everything its response depends on. */
export function requestKey(...inputs: unknown[]): string {
  return JSON.stringify(inputs);
}

export interface RequestSequence {
  /** Starts a request; the returned check is false once a newer one starts. */
  begin: () => () => boolean;
  /** Makes every request in flight stale. */
  cancel: () => void;
}

/** Responses can arrive out of order, so only the latest request may be used. */
export function createRequestSequence(): RequestSequence {
  let latest = 0;
  return {
    begin: () => {
      latest += 1;
      const id = latest;
      return () => id === latest;
    },
    cancel: () => { latest += 1; },
  };
}

export type ComparisonExportState = 'ready' | 'loading' | 'failed';

/**
 * Whether exports would use the comparison the controls ask for. A failed
 * comparison blocks them only with an effective year set, because the export
 * would drop that year; without one, exports don't depend on the comparison.
 */
export function comparisonExportState({ key, settledKey, hasData, effectiveYear }: {
  key: string;
  /** The request last answered, successfully or not; null while one is loading. */
  settledKey: string | null;
  hasData: boolean;
  /** The year requested, not the one the API reports as applied. */
  effectiveYear: number | null;
}): ComparisonExportState {
  if (settledKey !== key) return 'loading';
  return hasData || effectiveYear === null ? 'ready' : 'failed';
}

/** Whether the Excel, Tableau, Parquet, PDF and PowerPoint buttons are disabled. */
export function exportsDisabled({ state, selectedCount, busy }: {
  state: ComparisonExportState;
  selectedCount: number;
  /** Another export is being prepared. */
  busy: boolean;
}): boolean {
  return state !== 'ready' || selectedCount === 0 || busy;
}
