import { afterEach, describe, expect, it, vi } from 'vitest';

import { ApiError, downloadScenarioReport, scenarioReportUrl } from '../services/api';
import {
  EXPORT_NEEDS_CUTOFF,
  EXPORT_WAITING,
  exportEffectiveYear,
  exportHoldReason,
  reportBasisNote,
  summaryHasViewCosts,
  reportRequest,
} from './reportExport';

const ids = ['a', 'b', 'c', 'd', 'e', 'f'];

describe('reportRequest', () => {
  it('uses the anchor as the path scenario and sends the rest as compare', () => {
    const request = reportRequest(ids, 'c', 'pptx');
    expect(request).toEqual({
      scenarioId: 'c',
      options: { format: 'pptx', compare: ['a', 'b', 'd', 'e', 'f'], anchor: 'c' },
    });
  });

  it('forwards Cost Comparison view toggles and deck options for PowerPoint', () => {
    const request = reportRequest(ids, 'a', 'pptx', {
      cohort: 'all',
      costView: 'net',
      vestingSchedule: 'cliff_3_year',
      forfeiturePolicy: 'offset_employer_contributions',
      grandfatherExisting: true,
      grandfatherCutoffYear: 2026,
      subtitle: '  Annual Plan Review  ',
      includeAppendix: false,
    });
    expect(request).toEqual({
      scenarioId: 'a',
      options: {
        format: 'pptx',
        compare: ['b', 'c', 'd', 'e', 'f'],
        anchor: 'a',
        costView: 'net',
        vestingSchedule: 'cliff_3_year',
        forfeiturePolicy: 'offset_employer_contributions',
        grandfatherExisting: true,
        grandfatherCutoffYear: 2026,
        subtitle: 'Annual Plan Review',
        includeAppendix: false,
      },
    });
  });

  it('drops the cohort only when grandfathering', () => {
    const view = { cohort: 'new_hires', costView: 'gross' } as const;
    expect(
      reportRequest(ids, 'a', 'pptx', { ...view, grandfatherExisting: false })?.options.cohort,
    ).toBe('new_hires');
    expect(
      reportRequest(ids, 'a', 'pptx', { ...view, grandfatherExisting: true })?.options,
    ).toEqual({
      format: 'pptx',
      compare: ['b', 'c', 'd', 'e', 'f'],
      anchor: 'a',
      grandfatherExisting: true,
    });
  });

  it('sends a PDF from the net view as gross', () => {
    const request = reportRequest(ids, 'a', 'pdf', {
      cohort: 'baseline',
      costView: 'net',
      vestingSchedule: 'cliff_3_year',
      forfeiturePolicy: 'offset_employer_contributions',
      grandfatherExisting: false,
    });
    expect(request?.options).toEqual({
      format: 'pdf',
      compare: ['b', 'c', 'd', 'e', 'f'],
      anchor: 'a',
      cohort: 'baseline',
    });
  });

  it.each([
    { costView: 'gross', grandfatherExisting: false, sent: 2027 },
    { costView: 'net', grandfatherExisting: false, sent: undefined },
    { costView: 'gross', grandfatherExisting: true, sent: undefined },
    { costView: 'net', grandfatherExisting: true, sent: undefined },
  ] as const)(
    'sends and notes the fetched effective year alike ($costView, grandfathered: $grandfatherExisting)',
    ({ sent, ...rest }) => {
      const view = { ...rest, cohort: 'all', effectiveYear: 2027 } as const;
      for (const format of ['pdf', 'pptx'] as const) {
        expect(reportRequest(ids, 'a', format, view)?.options.effectiveYear).toBe(sent);
      }
      expect(reportBasisNote(view, 2)?.includes('effective 2027')).toBe(sent !== undefined);
    },
  );

  it('falls back to the first selected scenario when the anchor is not selected', () => {
    expect(reportRequest(ids, '', 'pdf')?.options.anchor).toBe('a');
    expect(reportRequest(ids, 'zzz', 'pdf')?.scenarioId).toBe('a');
  });

  it('returns null with nothing selected', () => {
    expect(reportRequest([], 'a', 'pdf')).toBeNull();
  });
});

describe('exportHoldReason', () => {
  const idle = { data: null, loading: false };
  const loaded = { data: {}, loading: false };
  const pending = { data: null, loading: true };
  const loads = { comparison: loaded, forfeitures: idle, grandfather: idle };
  const view = { grandfatherExisting: false, grandfatherCutoffYear: null };

  it('allows exports once everything the view shows has loaded', () => {
    expect(exportHoldReason(loads, view)).toBeNull();
    expect(exportHoldReason({ ...loads, forfeitures: loaded }, view)).toBeNull();
  });

  it.each(['comparison', 'forfeitures', 'grandfather'] as const)('waits while %s is loading', name => {
    expect(exportHoldReason({ ...loads, [name]: pending }, view)).toBe(EXPORT_WAITING);
  });

  it('does not hold exports after a failed load', () => {
    const failed = { comparison: idle, forfeitures: idle, grandfather: idle };
    expect(exportHoldReason(failed, view)).toBeNull();
    expect(exportHoldReason(failed, { ...view, grandfatherExisting: true })).toBeNull();
  });

  it('asks for the hire year when a grandfathered view has none', () => {
    expect(exportHoldReason(loads, { ...view, grandfatherExisting: true })).toBe(EXPORT_NEEDS_CUTOFF);
  });
});

describe('exportEffectiveYear', () => {
  it('uses the year applied to the figures on the page', () => {
    expect(exportEffectiveYear(2027, { effective_year: 2027 })).toBe(2027);
    // On or before the first simulated year the API applies nothing.
    expect(exportEffectiveYear(2025, { effective_year: null })).toBeNull();
  });

  it('uses the selected year when the page has no figures', () => {
    expect(exportEffectiveYear(2027, null)).toBe(2027);
    expect(exportEffectiveYear(null, null)).toBeNull();
  });
});

describe('scenarioReportUrl', () => {
  it('carries format, all selected scenarios and the anchor for six scenarios', () => {
    for (const format of ['pdf', 'pptx'] as const) {
      const request = reportRequest(ids, 'd', format)!;
      const url = new URL(scenarioReportUrl('ws 1', request.scenarioId, request.options), 'http://x');
      expect(url.pathname).toMatch(/\/api\/workspaces\/ws%201\/scenarios\/d\/report$/);
      expect(url.searchParams.get('format')).toBe(format);
      expect(url.searchParams.get('compare')).toBe('a,b,c,e,f');
      expect(url.searchParams.get('anchor')).toBe('d');
    }
  });

  it('serializes non-default view basis, subtitle, and appendix query parameters', () => {
    const url = new URL(
      scenarioReportUrl('w', 's', {
        format: 'pptx',
        anchor: 's',
        cohort: 'baseline',
        costView: 'net',
        vestingSchedule: 'cliff_3_year',
        forfeiturePolicy: 'offset_employer_contributions',
        grandfatherExisting: true,
        grandfatherCutoffYear: 2026,
        subtitle: 'Plan Review',
        includeAppendix: false,
      }),
      'http://x',
    );
    expect(url.searchParams.get('cohort')).toBe('baseline');
    expect(url.searchParams.get('cost_view')).toBe('net');
    expect(url.searchParams.get('vesting_schedule')).toBe('cliff_3_year');
    expect(url.searchParams.get('forfeiture_policy')).toBe('offset_employer_contributions');
    expect(url.searchParams.get('grandfather_existing')).toBe('true');
    expect(url.searchParams.get('grandfather_cutoff_year')).toBe('2026');
    expect(url.searchParams.get('subtitle')).toBe('Plan Review');
    expect(url.searchParams.get('include_appendix')).toBe('false');
  });

  it('omits compare for a single scenario', () => {
    const url = new URL(scenarioReportUrl('w', 's', { format: 'pdf', anchor: 's' }), 'http://x');
    expect(url.searchParams.has('compare')).toBe(false);
  });
});

describe('downloadScenarioReport errors', () => {
  afterEach(() => vi.unstubAllGlobals());

  // Vitest runs in node here; fetchWithAuth only needs window to broadcast events.
  const stubFetch = (response: Response) => {
    vi.stubGlobal('window', { dispatchEvent: vi.fn() });
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(response));
  };

  it("surfaces the server's message on 501", async () => {
    const detail = "PowerPoint reports need the python-pptx package, which isn't installed.";
    stubFetch(new Response(JSON.stringify({ detail }), { status: 501 }));
    await expect(downloadScenarioReport('w', 's', { format: 'pptx' })).rejects.toMatchObject({
      status: 501,
      message: detail,
    });
  });

  it('falls back to a plain message when a 501 has no detail', async () => {
    stubFetch(new Response('', { status: 501 }));
    const error = await downloadScenarioReport('w', 's', { format: 'pdf' }).catch(e => e);
    expect(error).toBeInstanceOf(ApiError);
    expect(error.message).toMatch(/PDF reports.*renderer isn't installed/);
  });
});

describe('reportBasisNote', () => {
  const base = { cohort: 'all', costView: 'gross', grandfatherExisting: false } as const;

  it('says nothing for the default gross all-employees view', () => {
    expect(reportBasisNote(base, 2)).toBeNull();
  });

  it('summarizes active Cost Comparison view filters reflected in the report', () => {
    expect(reportBasisNote({ ...base, cohort: 'new_hires', costView: 'net' }, 2)).toBe(
      'Report reflects current view (new hires, net of forfeitures in PowerPoint; PDF is gross).',
    );
    expect(
      reportBasisNote({
        ...base,
        cohort: 'baseline',
        grandfatherExisting: true,
      }, 2),
    ).toBe('Report reflects current view (grandfathered existing employees).');
  });

  it('claims no grandfathering or effective year for a single scenario', () => {
    expect(reportBasisNote({ ...base, grandfatherExisting: true }, 1)).toBeNull();
    expect(reportBasisNote({ ...base, effectiveYear: 2027 }, 1)).toBeNull();
  });
});

describe('summaryHasViewCosts', () => {
  it('blocks the workbook when the selected net or grandfathered costs failed to load', () => {
    expect(summaryHasViewCosts(true, false, false, false)).toBe(false);
    expect(summaryHasViewCosts(false, false, true, false)).toBe(false);
  });

  it('allows it for gross costs and for loaded net or grandfathered costs', () => {
    expect(summaryHasViewCosts(false, false, false, false)).toBe(true);
    expect(summaryHasViewCosts(true, true, true, true)).toBe(true);
  });
});
