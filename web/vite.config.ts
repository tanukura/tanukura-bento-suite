import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import tailwindcss from '@tailwindcss/vite'
import path from 'node:path'

export default defineConfig({
  plugins: [react(), tailwindcss()],
  server: {
    port: 5174,
    proxy: {
      '/api': 'http://127.0.0.1:8760',
    },
  },
  build: {
    outDir: path.resolve(__dirname, '../src/tanukura_bento/web_dist'),
    emptyOutDir: true,
    sourcemap: false,
  },
})
