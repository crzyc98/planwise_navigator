/**
 * Helpers for the Vite dev server's proxy to the PlanAlign API.
 */
import type { ProxyOptions } from 'vite';

// Forwarding headers a browser sent are not trustworthy, and this proxy adds
// none: the API then treats every request through it as one unidentified
// client, which it never throttles (see planalign_api/token_throttle.py).
export const FORWARDING_HEADERS = ['forwarded', 'x-forwarded-for', 'x-forwarded-proto', 'x-forwarded-host'];

export type ProxyServer = Parameters<NonNullable<ProxyOptions['configure']>>[0];

export function dropForwardingHeaders(proxy: ProxyServer): void {
  const strip = (proxyReq: { removeHeader: (name: string) => void }): void => {
    FORWARDING_HEADERS.forEach((name) => proxyReq.removeHeader(name));
  };
  proxy.on('proxyReq', strip);
  proxy.on('proxyReqWs', strip);
}

const API_DOCS_PATHS = new Set(['/api/docs', '/api/redoc', '/api/openapi.json']);

/** Whether a request path is one of the API docs paths, as the API decodes it. */
export function isApiDocsPath(url: string | undefined): boolean {
  let pathname = new URL(url ?? '/', 'http://proxy.invalid').pathname;
  try {
    pathname = decodeURIComponent(pathname);
  } catch {
    return true; // malformed escapes: refuse rather than guess
  }
  return API_DOCS_PATHS.has(pathname.replace(/\/+$/, ''));
}
