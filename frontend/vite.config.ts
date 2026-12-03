import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';
import tailwindcss from '@tailwindcss/vite';

export default defineConfig({
  base: '/ui/',
  plugins: [react(), tailwindcss()],
  build: {
    target: ['safari16.4', 'chrome111', 'firefox128'],
    outDir: 'dist',
    assetsInlineLimit: 0,
    cssCodeSplit: true,
  },
});

