import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

// Paths served by the coordinator. In dev, proxy them to 127.0.0.1:7777 with
// changeOrigin so the Host header matches what the coordinator accepts.
const API = ['/state', '/stream', '/jobs', '/job-history', '/sessions', '/pause-all', '/resume-all',
  '/settings', '/publish', '/health', '/api'];
const target = 'http://127.0.0.1:7777';

export default defineConfig({
  plugins: [react()],
  base: process.env.VITE_PUBLIC ? './' : '/',
  build: { sourcemap: false },
  server: {
    proxy: Object.fromEntries(API.map((p) => [p, { target, changeOrigin: true }])),
  },
});
