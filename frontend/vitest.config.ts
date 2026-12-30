import { join } from 'node:path'
import { fileURLToPath, URL } from 'node:url'
import { defineConfig } from 'vitest/config'
import vue from '@vitejs/plugin-vue'

const cacheDir =
  process.env.VITEST_CACHE_DIR || fileURLToPath(new URL('../tmp/vitest/', import.meta.url))
export default defineConfig({
  cacheDir,
  plugins: [vue()],
  resolve: { alias: { '@': fileURLToPath(new URL('./src', import.meta.url)) } },
  test: {
    fsModuleCachePath: join(cacheDir, 'modules'),
    environment: 'jsdom',
    include: ['tests/unit/**/*.test.ts'],
    clearMocks: true,
  },
})
