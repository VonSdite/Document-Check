import { randomUUID } from 'node:crypto'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { defineConfig } from '@playwright/test'

const tmp = process.env.DOCUMENTCHECK_TEST_DIR || fileURLToPath(new URL('../tmp/', import.meta.url))
const runId = (process.env.DOCUMENTCHECK_TEST_RUN ??= randomUUID())
if (!/^[\da-f-]{36}$/i.test(runId)) throw new Error('无效的测试运行标识')

export default defineConfig({
  testDir: './tests/e2e',
  outputDir: join(tmp, 'frontend-test-results', runId),
  timeout: 30_000,
  workers: 1,
  use: {
    baseURL: 'http://127.0.0.1:8768',
    browserName: 'chromium',
    channel: 'chrome',
    locale: 'zh-CN',
    timezoneId: 'Asia/Shanghai',
    reducedMotion: 'reduce',
    screenshot: 'only-on-failure',
    trace: 'retain-on-failure',
  },
  webServer: {
    command: 'uv run python frontend/tests/server.py',
    cwd: '..',
    url: 'http://127.0.0.1:8768',
    reuseExistingServer: !process.env.CI,
    timeout: 30_000,
  },
})
