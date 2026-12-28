import { afterEach, describe, expect, it, vi } from 'vitest';

import { getForfeitureProjection } from '../services/api';
import { comparisonExportState, createRequestSequence, exportsDisabled, requestKey } from './comparisonRequests';

describe('createRequestSequence', () => {
  it('ignores an older response that arrives after a newer request', async () => {
    const sequence = createRequestSequence();
    const shown: string[] = [];
    const load = async (value: string, response: Promise<void>) => {
      const isLatest = sequence.begin();
      await response;
      if (isLatest()) shown.push(value);
    };
    let finishOld = () => {};
    const old = load('2026', new Promise<void>(resolve => { finishOld = resolve; }));
    await load('2027', Promise.resolve());
    finishOld();
    await old;
    expect(shown).toEqual(['2027']);
  });

  it('ignores a response once its request is cancelled', () => {
    const sequence = createRequestSequence();
    const isLatest = sequence.begin();
    expect(isLatest()).toBe(true);
    sequence.cancel();
    expect(isLatest()).toBe(false);
  });
});

describe('requestKey', () => {
  it('differs when any input differs, and not otherwise', () => {
    const key = requestKey('ws', ['a', 'b'], 'all', '', null);
    expect(requestKey('ws', ['a', 'b'], 'all', '', null)).toBe(key);
    expect(requestKey('ws', ['a', 'b'], 'new_hires', '', null)).not.toBe(key);
    expect(requestKey('ws', ['a', 'b'], 'all', 'a', 2027)).not.toBe(key);
    expect(requestKey('ws', ['a,b'], 'all', '', null)).not.toBe(key);
  });
});

describe('comparisonExportState', () => {
  const current = { key: 'k', settledKey: 'k', hasData: true, effectiveYear: 2027 };

  it('waits for the comparison the controls ask for', () => {
    expect(comparisonExportState({ ...current, settledKey: null })).toBe('loading');
    // Changing the year or cohort makes the loaded comparison stale at once.
    expect(comparisonExportState({ ...current, settledKey: 'previous' })).toBe('loading');
  });

  it('allows exports once it has loaded, with or without an effective year', () => {
    // The API may report the first simulation year as not applied; that is still an answer.
    expect(comparisonExportState(current)).toBe('ready');
    expect(comparisonExportState({ ...current, effectiveYear: null })).toBe('ready');
  });

  it('blocks exports after a failure only when they would drop the chosen year', () => {
    expect(comparisonExportState({ ...current, hasData: false })).toBe('failed');
    // One selected scenario has no comparison, but can still be exported.
    expect(comparisonExportState({ ...current, hasData: false, effectiveYear: null })).toBe('ready');
  });
});

describe('exportsDisabled', () => {
  const ready = { state: 'ready' as const, selectedCount: 2, busy: false };

  it('disables exports until the comparison for the chosen year has loaded', () => {
    expect(exportsDisabled(ready)).toBe(false);
    expect(exportsDisabled({ ...ready, state: 'loading' })).toBe(true);
    expect(exportsDisabled({ ...ready, state: 'failed' })).toBe(true);
  });

  it('disables exports with nothing selected or another export running', () => {
    expect(exportsDisabled({ ...ready, selectedCount: 0 })).toBe(true);
    expect(exportsDisabled({ ...ready, busy: true })).toBe(true);
  });
});

describe('getForfeitureProjection', () => {
  afterEach(() => vi.unstubAllGlobals());

  it('asks for the cohort the gross cost covers', async () => {
    const fetch = vi.fn().mockImplementation(async () => new Response('{}', { status: 200 }));
    vi.stubGlobal('fetch', fetch);
    vi.stubGlobal('window', { dispatchEvent: vi.fn() });
    const params = { scenarioIds: ['a'], scheduleType: 'graded_5_year' as const };
    await getForfeitureProjection('ws', { ...params, cohort: 'new_hires' });
    await getForfeitureProjection('ws', { ...params, cohort: 'all' });
    expect(fetch.mock.calls[0][0]).toContain('cohort=new_hires');
    expect(fetch.mock.calls[1][0]).not.toContain('cohort');
  });
});
