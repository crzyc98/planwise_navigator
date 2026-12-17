import type { DCPlanCohort, ReportFormat, ScenarioReportOptions } from '../services/api';

/** The Cost Comparison toggles and optional deck metadata forwarded to the report. */
export interface ReportViewBasis {
  cohort: DCPlanCohort;
  costView: 'gross' | 'net';
  grandfatherExisting: boolean;
  /** A later effective year (#791) is combining runs on the page. */
  effectiveYearApplied?: boolean;
  vestingSchedule?: string;
  forfeiturePolicy?: string;
  grandfatherCutoffYear?: number | null;
  effectiveYear?: number | null;
  subtitle?: string;
  includeAppendix?: boolean;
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
    if (view.effectiveYear != null) options.effectiveYear = view.effectiveYear;
    if (view.subtitle?.trim()) options.subtitle = view.subtitle.trim();
    if (view.includeAppendix === false) options.includeAppendix = false;
  }
  return { scenarioId, options };
}

/** Concise note showing which non-default Cost Comparison filters the report includes. */
export function reportBasisNote(view: ReportViewBasis): string | null {
  const parts: string[] = [];
  if (!view.grandfatherExisting) {
    if (view.cohort === 'baseline') parts.push('existing employees');
    else if (view.cohort === 'new_hires') parts.push('new hires');
  }
  if (view.costView === 'net') parts.push('net of forfeitures in PowerPoint; PDF is gross');
  if (view.grandfatherExisting) parts.push('grandfathered existing employees');
  if (view.effectiveYearApplied || view.effectiveYear != null) {
    parts.push(
      view.effectiveYear != null
        ? `effective ${view.effectiveYear}`
        : 'later effective year',
    );
  }
  return parts.length > 0 ? `Report reflects current view (${parts.join(', ')}).` : null;
}
