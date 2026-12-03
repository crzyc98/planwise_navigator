import { describe, expect, it } from 'vitest';

import { dropForwardingHeaders, FORWARDING_HEADERS, isApiDocsPath, type ProxyServer } from './devProxy';

type Listener = (proxyReq: { removeHeader: (name: string) => void }) => void;

function fakeProxy(): { proxy: ProxyServer; listeners: Map<string, Listener> } {
  const listeners = new Map<string, Listener>();
  const proxy = {
    on: (event: string, listener: Listener) => {
      listeners.set(event, listener);
      return proxy;
    },
  };
  return { proxy: proxy as unknown as ProxyServer, listeners };
}

describe('dropForwardingHeaders', () => {
  it.each(['proxyReq', 'proxyReqWs'])('removes client forwarding headers on %s', (event) => {
    const { proxy, listeners } = fakeProxy();
    dropForwardingHeaders(proxy);
    const headers = new Map<string, string>([
      ['x-forwarded-for', '203.0.113.9'],
      ['x-forwarded-proto', 'https'],
      ['x-forwarded-host', 'evil.example'],
      ['forwarded', 'for=203.0.113.9'],
      ['cookie', 'planalign_session=abc'],
    ]);

    listeners.get(event)?.({ removeHeader: (name) => headers.delete(name) });

    expect(FORWARDING_HEADERS.some((name) => headers.has(name))).toBe(false);
    expect(headers.get('cookie')).toBe('planalign_session=abc');
  });
});

describe('isApiDocsPath', () => {
  it.each([
    '/api/docs',
    '/api/docs/',
    '/api/redoc?x=1',
    '/api/openapi.json',
    '/api/%64ocs',
    '/api/docs/%zz',
  ])('blocks %s', (url) => {
    expect(isApiDocsPath(url)).toBe(true);
  });

  it.each(['/api/workspaces', '/api/docsearch', '/api/auth/session', undefined])(
    'lets %s through',
    (url) => {
      expect(isApiDocsPath(url)).toBe(false);
    },
  );
});
