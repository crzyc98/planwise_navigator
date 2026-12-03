import { afterEach, describe, expect, it, vi } from 'vitest';

// websocket.ts reads window.location when it loads, so stub window first.
const dispatchEvent = vi.hoisted(() => {
  const dispatch = vi.fn();
  Object.assign(globalThis, {
    window: { location: { protocol: 'http:', host: 'localhost:5173' }, dispatchEvent: dispatch },
  });
  return dispatch;
});

import { AUTH_REQUIRED_EVENT } from './api';
import { handleSessionEndedClose, SESSION_ENDED_CLOSE_CODE } from './websocket';

describe('handleSessionEndedClose', () => {
  afterEach(() => {
    dispatchEvent.mockReset();
  });

  it('asks for sign-in and stops reconnecting when the session ended', () => {
    expect(handleSessionEndedClose(SESSION_ENDED_CLOSE_CODE)).toBe(true);
    expect(dispatchEvent).toHaveBeenCalledTimes(1);
    const event = dispatchEvent.mock.calls[0][0] as Event;
    expect(event.type).toBe(AUTH_REQUIRED_EVENT);
  });

  it.each([1000, 1006, 1008, 1011])('leaves close code %i to the reconnect logic', (code) => {
    expect(handleSessionEndedClose(code)).toBe(false);
    expect(dispatchEvent).not.toHaveBeenCalled();
  });
});
