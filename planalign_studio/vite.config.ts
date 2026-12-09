import { fileURLToPath, URL } from 'node:url';
import { defineConfig, loadEnv, type ProxyOptions } from 'vite';
import react from '@vitejs/plugin-react';
import tailwindcss from '@tailwindcss/vite';
import { dropForwardingHeaders, isApiDocsPath } from './devProxy';

export default defineConfig(({ mode }) => {
    const env = loadEnv(mode, '.', '');
    const bindHost = env.PLANALIGN_API_HOST || '127.0.0.1';
    const apiPort = env.PLANALIGN_API_PORT || '8000';
    const proxyHost = bindHost === '0.0.0.0'
      ? '127.0.0.1'
      : bindHost === '::' || bindHost === '[::]'
        ? '[::1]'
        : bindHost.startsWith('[') || !bindHost.includes(':')
          ? bindHost
          : `[${bindHost}]`;
    const allowedHosts = (env.PLANALIGN_STUDIO_ALLOWED_HOSTS || 'localhost,127.0.0.1,::1')
      .split(',')
      .map((host) => host.trim())
      .filter(Boolean);
    // Studio pages must not be framed by other sites, sniffed into another
    // type, or leak their address in Referer. The API sets the same headers.
    const baseHeaders = {
      'X-Frame-Options': 'DENY',
      'X-Content-Type-Options': 'nosniff',
      'Referrer-Policy': 'no-referrer',
    };
    // The dev server injects inline scripts for hot reload, so only the built
    // Studio (preview, and the API in production) gets the full policy.
    const devHeaders = {
      ...baseHeaders,
      'Content-Security-Policy': "frame-ancestors 'none'",
    };
    const previewHeaders = {
      ...baseHeaders,
      'Content-Security-Policy':
        "default-src 'self'; object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'",
    };
    const proxy: Record<string, ProxyOptions> = {
      // changeOrigin sends the API its own address as Host, so the API's
      // Host allowlist never has to mirror allowedHosts above.
      '/api': {
        target: `http://${proxyHost}:${apiPort}`,
        changeOrigin: true,
        configure: dropForwardingHeaders,
        // The API cannot tell browsers behind this proxy from a browser on
        // its own machine, so never serve its docs through the proxy.
        bypass: (req) => (isApiDocsPath(req.url) ? false : undefined),
      },
      '/ws': {
        target: `ws://${proxyHost}:${apiPort}`,
        ws: true,
        changeOrigin: true,
        configure: dropForwardingHeaders,
      },
    };
    return {
      server: {
        port: 5173,
        headers: devHeaders,
        host: bindHost,
        allowedHosts,
        proxy,
      },
      preview: {
        headers: previewHeaders,
        host: bindHost,
        allowedHosts,
        proxy,
      },
      plugins: [tailwindcss(), react()],
      resolve: {
        alias: {
          '@': fileURLToPath(new URL('.', import.meta.url)),
        }
      }
    };
});
