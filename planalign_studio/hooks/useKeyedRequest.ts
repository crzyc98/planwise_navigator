import { useCallback, useEffect, useMemo, useState } from 'react';

/** The outcome of one request, with the key of the parameters it was sent for. */
export interface Settled<T> {
  key: string;
  data: T | null;
  error: string | null;
}

export interface RequestState<T> {
  /** The response to the current parameters; null until it arrives. */
  data: T | null;
  /** The last response received, which may answer earlier parameters. */
  latest: T | null;
  /** True from the moment the parameters change until their response arrives. */
  loading: boolean;
  error: string | null;
}

/** Returns true when it changed the parameters, so a new request follows. */
export type RecoverFromError<P> = (params: P, error: unknown) => boolean;

export function requestKey<P>(params: P | null, attempt = 0): string | null {
  return params === null ? null : JSON.stringify({ attempt, params });
}

/** What to show for `key`, given the last request that finished. */
export function requestState<T>(key: string | null, settled: Settled<T> | null): RequestState<T> {
  if (key === null) return { data: null, latest: null, loading: false, error: null };
  const current = settled !== null && settled.key === key;
  return {
    data: current ? settled.data : null,
    latest: settled?.data ?? null,
    loading: !current,
    error: current ? settled.error : null,
  };
}

/** Keeps the response as `latest` but no longer as the answer to any parameters. */
export function markStale<T>(settled: Settled<T> | null): Settled<T> | null {
  return settled && { ...settled, key: '' };
}

/** With no parameters there is nothing to show, now or as `latest` later. */
export function settledFor<T>(key: string | null, settled: Settled<T> | null): Settled<T> | null {
  return key === null ? null : settled;
}

/**
 * Sends the request described by `key` and returns a function that drops it.
 * A dropped request reports nothing, so a slow response can't replace a newer one.
 */
export function startRequest<P, T>(
  key: string,
  fetcher: (params: P) => Promise<T>,
  settle: (outcome: Settled<T>) => void,
  recover?: RecoverFromError<P>,
): () => void {
  let dropped = false;
  // The parameters come from the key, so a request can't differ from its key.
  const { params } = JSON.parse(key) as { params: P };
  fetcher(params).then(
    data => { if (!dropped) settle({ key, data, error: null }); },
    (err: unknown) => {
      if (dropped || recover?.(params, err)) return;
      console.error('Request failed:', err);
      settle({ key, data: null, error: err instanceof Error ? err.message : 'Failed to load data' });
    },
  );
  return () => { dropped = true; };
}

/**
 * Fetches whenever the (JSON-serializable) parameters change; null fetches
 * nothing. `fetcher` and `recover` must be stable. While `paused`, current
 * parameters still count as loading but nothing is sent.
 */
export function useKeyedRequest<P, T>(
  params: P | null,
  fetcher: (params: P) => Promise<T>,
  { paused = false, recover }: { paused?: boolean; recover?: RecoverFromError<P> } = {},
): RequestState<T> & { reload: () => void } {
  const [settled, setSettled] = useState<Settled<T> | null>(null);
  const [attempt, setAttempt] = useState(0);
  const key = requestKey(params, attempt);

  useEffect(() => {
    setSettled(previous => settledFor(key, previous));
    if (key === null || paused) return;
    const drop = startRequest(key, fetcher, setSettled, recover);
    return () => {
      drop();
      // Returning to these parameters fetches again, so it must count as loading.
      setSettled(markStale);
    };
  }, [key, paused, fetcher, recover]);

  const reload = useCallback(() => setAttempt(count => count + 1), []);
  return useMemo(() => ({ ...requestState(key, settled), reload }), [key, settled, reload]);
}
