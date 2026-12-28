import type { RequestState } from '../hooks/useKeyedRequest';
import type {
  DCPlanCohort, DCPlanComparisonResponse, ReportFormat, ScenarioReportOptions,
} from '../services/api';
import { effectiveYearBlockedReason } from './effectiveYear';

/** The Cost Comparison toggles and optional deck metadata forwarded to the report. */
export interface ReportViewBasis {
  cohort: DCPlanCohort;
  costView: 'gross' | 'net';
  grandfatherExisting: boolean;
  vestingSchedule?: string;
  forfeiturePolicy?: string;
  grandfatherCutoffYear?: number | null;
  /** The later effective year (#791) to report; see `exportEffectiveYear`. */
  effectiveYear?: number | null;
  subtitle?: string;
  includeAppendix?: boolean;
}

export const EXPORT_WAITING = 'Exports are waiting for the figures to update.';
export const EXPORT_NEEDS_CUTOFF = 'Enter a new design hire year to export.';

type LoadState = Pick<RequestState<unknown>, 'data' | 'loading'>;

/**
 * Why the current view can't be exported yet, or null. A failed load doesn't
 * hold exports: the page shows its error, and the server builds the files itself.
 */
export function exportHoldReason(
  loads: { comparison: LoadState; forfeitures: LoadState; grandfather: LoadState },
  view: Pick<ReportViewBasis, 'grandfatherExisting' | 'grandfatherCutoffYear'>,
): string | null {
  const { comparison, forfeitures, grandfather } = loads;
  if (comparison.loading || forfeitures.loading || grandfather.loading) return EXPORT_WAITING;
  // The hire year can only be entered beside loaded figures.
  if (view.grandfatherExisting && view.grandfatherCutoffYear == null && comparison.data !== null) {
    return EXPORT_NEEDS_CUTOFF;
  }
  return null;
}

/**
 * The summary workbook is built from the page's figures, so a failed net or
 * grandfathered load blocks it instead of exporting plain gross costs.
 */
export function summaryHasViewCosts(
  netSelected: boolean, netLoaded: boolean, grandfatherSelected: boolean, grandfatherLoaded: boolean,
): boolean {
  return (!netSelected || netLoaded) && (!grandfatherSelected || grandfatherLoaded);
}

/**
 * The effective year every export uses: the one the API applied to the figures
 * on the page (null when it changes nothing), or the selected one without them.
 */
export function exportEffectiveYear(
  requested: number | null,
  comparison: Pick<DCPlanComparisonResponse, 'effective_year'> | null,
): number | null {
  return comparison === null ? requested : comparison.effective_year ?? null;
}

/**
 * The effective year a report uses. The page never combines one with net or
 * grandfathered costs, so a year seen there is left over from the previous
 * fetch. That holds for the gross PDF of a net view too.
 */
function reportEffectiveYear(view: ReportViewBasis): number | null {
  const blocked = effectiveYearBlockedReason(view.grandfatherExisting, view.costView);
  return blocked === null ? view.effectiveYear ?? null : null;
}

/**
 * Maps the page's selection and active view toggles to a report request.
 * The anchor is the path scenario (falling back to the first selected one)
 * and the rest go in `compare`; the anchor is always sent explicitly.
 */
export function reportRequest(
  selectedIds: string[],
  anchorId: string,
  format: Exclude<ReportFormat, 'html'>,
  view?: ReportViewBasis,
): { scenarioId: string; options: ScenarioReportOptions } | null {
  if (selectedIds.length === 0) return null;
  const scenarioId = selectedIds.includes(anchorId) ? anchorId : selectedIds[0];
  const options: ScenarioReportOptions = {
    format,
    compare: selectedIds.filter(id => id !== scenarioId),
    anchor: scenarioId,
  };
  if (view) {
    if (!view.grandfatherExisting && view.cohort !== 'all') {
      options.cohort = view.cohort;
    }
    if (format === 'pptx' && view.costView === 'net') {
      options.costView = 'net';
      if (view.vestingSchedule) options.vestingSchedule = view.vestingSchedule;
      if (view.forfeiturePolicy) options.forfeiturePolicy = view.forfeiturePolicy;
    }
    if (view.grandfatherExisting) {
      options.grandfatherExisting = true;
      if (view.grandfatherCutoffYear != null) {
        options.grandfatherCutoffYear = view.grandfatherCutoffYear;
      }
    }
    const effectiveYear = reportEffectiveYear(view);
    if (effectiveYear !== null) options.effectiveYear = effectiveYear;
    if (view.subtitle?.trim()) options.subtitle = view.subtitle.trim();
    if (view.includeAppendix === false) options.includeAppendix = false;
  }
  return { scenarioId, options };
}

/**
 * Concise note showing which non-default Cost Comparison filters the report includes.
 * A single-scenario report has no other design to grandfather from or switch to.
 */
export function reportBasisNote(view: ReportViewBasis, scenarioCount: number): string | null {
  const parts: string[] = [];
  if (!view.grandfatherExisting) {
    if (view.cohort === 'baseline') parts.push('existing employees');
    else if (view.cohort === 'new_hires') parts.push('new hires');
  }
  if (view.costView === 'net') parts.push('net of forfeitures in PowerPoint; PDF is gross');
  const compares = scenarioCount > 1;
  if (view.grandfatherExisting && compares) parts.push('grandfathered existing employees');
  const effectiveYear = compares ? reportEffectiveYear(view) : null;
  if (effectiveYear !== null) parts.push(`effective ${effectiveYear}`);
  return parts.length > 0 ? `Report reflects current view (${parts.join(', ')}).` : null;
}
