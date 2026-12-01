import { defineConfig } from 'vitest/config'
import path from 'path'

export default defineConfig({
  test: {
    environment: 'node',
    globals: true,
    exclude: ['**/node_modules/**', '**/e2e/**', '**/*.integration.test.ts'],
    alias: {
      '@': path.resolve(__dirname, './'),
    },
  },
})
