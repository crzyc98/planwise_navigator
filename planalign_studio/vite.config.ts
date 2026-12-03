import { fileURLToPath, URL } from 'node:url';
import { defineConfig, loadEnv } from 'vite';
import react from '@vitejs/plugin-react';
import tailwindcss from '@tailwindcss/vite';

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
    // Studio pages must not be framed by other sites. The API sets the same
    // headers on its own responses.
    const frameHeaders = {
      'X-Frame-Options': 'DENY',
      'Content-Security-Policy': "frame-ancestors 'none'",
    };
    return {
      server: {
        port: 5173,
        headers: frameHeaders,
        host: bindHost,
        allowedHosts,
        proxy: {
          // changeOrigin sends the API its own address as Host, so the API's
          // Host allowlist never has to mirror allowedHosts above.
          '/api': {
            target: `http://${proxyHost}:${apiPort}`,
            changeOrigin: true,
            // Append the browser's address to X-Forwarded-For so the API's
            // per-address sign-in throttling sees each browser, not this proxy.
            configure: (proxy) => {
              proxy.on('proxyReq', (proxyReq, req) => {
                const address = req.socket.remoteAddress;
                if (!address) return;
                const prior = req.headers['x-forwarded-for'];
                const chain = Array.isArray(prior) ? prior.join(', ') : prior;
                proxyReq.setHeader('X-Forwarded-For', chain ? `${chain}, ${address}` : address);
              });
            },
          },
          '/ws': { target: `ws://${proxyHost}:${apiPort}`, ws: true, changeOrigin: true },
        },
      },
      preview: {
        headers: frameHeaders,
      },
      plugins: [tailwindcss(), react()],
      resolve: {
        alias: {
          '@': fileURLToPath(new URL('.', import.meta.url)),
        }
      }
    };
});
