import { afterEach, describe, expect, it, vi } from 'vitest';

// websocket.ts reads window.location when it loads, so stub window first.
const mocks = vi.hoisted(() => {
  const dispatchEvent = vi.fn();
  Object.assign(globalThis, {
    window: { location: { protocol: 'http:', host: 'localhost:5173' }, dispatchEvent },
  });
  return { dispatchEvent, getAuthSession: vi.fn() };
});

vi.mock('./api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('./api')>()),
  getAuthSession: mocks.getAuthSession,
}));

import { AUTH_REQUIRED_EVENT } from './api';
import {
  handleSessionEndedClose,
  SESSION_ENDED_CLOSE_CODE,
  SESSION_RECHECK_DELAY_MS,
} from './websocket';

describe('handleSessionEndedClose', () => {
  afterEach(() => {
    vi.useRealTimers();
    mocks.dispatchEvent.mockReset();
    mocks.getAuthSession.mockReset();
  });

  it('shows sign-in when the browser is still signed out a second later', async () => {
    vi.useFakeTimers();
    mocks.getAuthSession.mockResolvedValue({ auth_required: true, authenticated: false });
    const reconnect = vi.fn();

    expect(handleSessionEndedClose(SESSION_ENDED_CLOSE_CODE, reconnect)).toBe(true);

    await vi.advanceTimersByTimeAsync(SESSION_RECHECK_DELAY_MS - 1);
    expect(mocks.dispatchEvent).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(1);
    expect(mocks.getAuthSession).toHaveBeenCalledTimes(2);
    expect(mocks.dispatchEvent).toHaveBeenCalledTimes(1);
    const event = mocks.dispatchEvent.mock.calls[0][0] as Event;
    expect(event.type).toBe(AUTH_REQUIRED_EVENT);
    expect(reconnect).not.toHaveBeenCalled();
  });

  it('reconnects when a sign-in in another tab lands before the second check', async () => {
    vi.useFakeTimers();
    mocks.getAuthSession
      .mockResolvedValueOnce({ auth_required: true, authenticated: false })
      .mockResolvedValueOnce({ auth_required: true, authenticated: true });
    const reconnect = vi.fn();

    handleSessionEndedClose(SESSION_ENDED_CLOSE_CODE, reconnect);
    await vi.advanceTimersByTimeAsync(SESSION_RECHECK_DELAY_MS);

    expect(reconnect).toHaveBeenCalledTimes(1);
    expect(mocks.dispatchEvent).not.toHaveBeenCalled();
  });

  it('reconnects when another tab signed in again', async () => {
    mocks.getAuthSession.mockResolvedValue({ auth_required: true, authenticated: true });
    const reconnect = vi.fn();

    expect(handleSessionEndedClose(SESSION_ENDED_CLOSE_CODE, reconnect)).toBe(true);

    await vi.waitFor(() => expect(reconnect).toHaveBeenCalledTimes(1));
    expect(mocks.dispatchEvent).not.toHaveBeenCalled();
  });

  it('falls back to reconnecting when the session check fails', async () => {
    mocks.getAuthSession.mockRejectedValue(new Error('offline'));
    const reconnect = vi.fn();

    handleSessionEndedClose(SESSION_ENDED_CLOSE_CODE, reconnect);

    await vi.waitFor(() => expect(reconnect).toHaveBeenCalledTimes(1));
    expect(mocks.dispatchEvent).not.toHaveBeenCalled();
  });

  it.each([1000, 1006, 1008, 1011])('leaves close code %i to the reconnect logic', (code) => {
    const reconnect = vi.fn();

    expect(handleSessionEndedClose(code, reconnect)).toBe(false);
    expect(mocks.getAuthSession).not.toHaveBeenCalled();
    expect(reconnect).not.toHaveBeenCalled();
  });
});
