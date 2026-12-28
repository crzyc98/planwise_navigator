import { afterEach, describe, expect, it, vi } from 'vitest';
import { markStale, settledFor, requestKey, requestState, startRequest, type Settled } from './useKeyedRequest';

type Params = { year: number };

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}

const flush = () => new Promise(resolve => setTimeout(resolve, 0));
const key = (year: number, attempt = 0) => requestKey<Params>({ year }, attempt)!;

/** Two requests, the second replacing the first as the hook does. */
function replaceRequest(recover?: (params: Params, err: unknown) => boolean) {
  let settled: Settled<string> | null = null;
  const settle = vi.fn((outcome: Settled<string>) => { settled = outcome; });
  const older = deferred<string>();
  const newer = deferred<string>();
  const drop = startRequest<Params, string>(key(2026), () => older.promise, settle, recover);
  drop();
  startRequest<Params, string>(key(2027), () => newer.promise, settle, recover);
  return { older, newer, state: () => requestState(key(2027), settled) };
}

afterEach(() => vi.restoreAllMocks());

describe('startRequest', () => {
  it('sends the parameters in its key', async () => {
    const fetcher = vi.fn().mockResolvedValue('ok');
    startRequest<Params, string>(key(2026), fetcher, vi.fn());
    expect(fetcher).toHaveBeenCalledWith({ year: 2026 });
  });

  it('ignores an older response that arrives last', async () => {
    const { older, newer, state } = replaceRequest();
    newer.resolve('newer');
    await flush();
    older.resolve('older');
    await flush();
    expect(state()).toEqual({ data: 'newer', latest: 'newer', loading: false, error: null });
  });

  it('keeps loading when the older response arrives first', async () => {
    const { older, newer, state } = replaceRequest();
    older.resolve('older');
    await flush();
    expect(state()).toMatchObject({ data: null, loading: true });
    newer.resolve('newer');
    await flush();
    expect(state()).toMatchObject({ data: 'newer', loading: false });
  });

  it('ignores an older failure, without recovering from it', async () => {
    const recover = vi.fn(() => true);
    const { older, newer, state } = replaceRequest(recover);
    older.reject(new Error('older failed'));
    newer.resolve('newer');
    await flush();
    expect(recover).not.toHaveBeenCalled();
    expect(state()).toMatchObject({ data: 'newer', error: null });
  });

  it('stops loading with the error when the request fails', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => undefined);
    const { newer, state } = replaceRequest(() => false);
    newer.reject(new Error('server down'));
    await flush();
    expect(state()).toEqual({ data: null, latest: null, loading: false, error: 'server down' });
  });

  it('leaves a recovered failure loading for the request that follows it', async () => {
    const recover = vi.fn(() => true);
    const { newer, state } = replaceRequest(recover);
    newer.reject(new Error('rejected'));
    await flush();
    expect(recover).toHaveBeenCalledWith({ year: 2027 }, expect.any(Error));
    expect(state()).toMatchObject({ loading: true, error: null });
  });
});

describe('requestState', () => {
  const settled = { key: key(2026), data: 'old', error: null };

  it('counts as loading as soon as the parameters change, keeping the old response apart', () => {
    expect(requestState(key(2027), settled))
      .toEqual({ data: null, latest: 'old', loading: true, error: null });
  });

  it('is loading again on a retry of the same parameters', () => {
    expect(requestState(key(2026, 1), { ...settled, data: null, error: 'failed' }))
      .toMatchObject({ loading: true, error: null });
  });

  it('is loading when returning to parameters whose response was replaced', () => {
    expect(requestState(key(2026), markStale(settled)))
      .toMatchObject({ data: null, latest: 'old', loading: true });
  });

  it('is idle without parameters', () => {
    expect(requestState(requestKey(null), settled))
      .toEqual({ data: null, latest: null, loading: false, error: null });
  });
});

describe('settledFor', () => {
  it('forgets the last response once nothing is selected', () => {
    const settled = { key: 'a', data: 1, error: null };
    expect(settledFor('b', settled)).toBe(settled);
    expect(settledFor(null, settled)).toBeNull();
    expect(requestState('b', settledFor(null, settled)).latest).toBeNull();
  });
});
