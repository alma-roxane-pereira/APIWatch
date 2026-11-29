import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

export default defineConfig({
  plugins: [react()],
  server: {
    // Requests to /api are forwarded to the backend during development, so the
    // browser sees a single origin and cross-origin rules never apply. The
    // backend's CORS configuration remains for deployments where the dashboard
    // and API are served from different hosts.
    proxy: {
      '/api': {
        target: 'http://localhost:8000',
        changeOrigin: true,
      },
    },
  },
})
