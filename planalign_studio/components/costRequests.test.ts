import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  comparisonRequest, fetchForfeitures, forfeitureRequest, grandfatherRequest, type CostSelections,
} from './costRequests';

const VIEW: CostSelections = {
  workspaceId: 'w',
  scenarioIds: ['a', 'b'],
  anchorId: 'a',
  cohort: 'all',
  costView: 'net',
  vestingSchedule: 'cliff_3_year',
  forfeiturePolicy: 'offset_employer_contributions',
  grandfatherExisting: false,
  grandfatherCutoffYear: null,
  effectiveYear: null,
};

describe('forfeitureRequest', () => {
  afterEach(() => vi.unstubAllGlobals());

  it.each(['all', 'new_hires', 'baseline'] as const)('sends the %s cohort to the API', async cohort => {
    const fetch = vi.fn().mockResolvedValue(new Response('{}'));
    vi.stubGlobal('window', { dispatchEvent: vi.fn() });
    vi.stubGlobal('fetch', fetch);

    await fetchForfeitures(forfeitureRequest({ ...VIEW, cohort })!);

    const url = new URL(String(fetch.mock.calls[0][0]), 'http://x');
    expect(url.pathname).toMatch(/\/workspaces\/w\/analytics\/vesting\/forfeitures$/);
    expect(url.searchParams.get('cohort')).toBe(cohort);
    expect(url.searchParams.get('scenarios')).toBe('a,b');
  });

  it('is only needed by the net view without grandfathering', () => {
    expect(forfeitureRequest({ ...VIEW, costView: 'gross' })).toBeNull();
    expect(forfeitureRequest({ ...VIEW, grandfatherExisting: true })).toBeNull();
    expect(forfeitureRequest({ ...VIEW, scenarioIds: [] })).toBeNull();
  });
});

describe('comparisonRequest', () => {
  it('depends on the anchor only with an effective year', () => {
    expect(comparisonRequest(VIEW)).toEqual(comparisonRequest({ ...VIEW, anchorId: 'b' }));
    expect(comparisonRequest({ ...VIEW, effectiveYear: 2027 })?.effectiveYear)
      .toEqual({ anchorId: 'a', year: 2027 });
  });

  it('is null without a workspace or a selection', () => {
    expect(comparisonRequest({ ...VIEW, workspaceId: undefined })).toBeNull();
    expect(comparisonRequest({ ...VIEW, scenarioIds: [] })).toBeNull();
  });
});

describe('grandfatherRequest', () => {
  it('needs grandfathering and a hire year', () => {
    expect(grandfatherRequest({ ...VIEW, grandfatherCutoffYear: 2026 })).toBeNull();
    expect(grandfatherRequest({ ...VIEW, grandfatherExisting: true })).toBeNull();
    expect(grandfatherRequest({ ...VIEW, grandfatherExisting: true, grandfatherCutoffYear: 2026 }))
      .toMatchObject({ anchorId: 'a', cutoffYear: 2026 });
  });
});
