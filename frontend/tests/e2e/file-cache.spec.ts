import { join } from 'node:path'
import { expect, test } from '@playwright/test'

test('文件清理按需加载，后台刷新不覆盖新选择，跨页确认只提交一次', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 })
  const items = Array.from({ length: 101 }, (_, i) => ({
    id: i + 1,
    title: '检查文件 ' + (i + 1),
    finished_at: '2026-06-01 08:00:00',
    task_type_label: '单文档检查',
    size_bytes: i + 1,
    file_count: 1,
    report_url: '/admin/tasks/' + (i + 1),
  }))
  const summary = {
    ready: true,
    cleanable_count: items.length,
    cleanable_size_bytes: 5151,
    total_size_bytes: 5151,
    upload_size_bytes: 5151,
    generated_size_bytes: 0,
  }
  let summaryCount = 0
  let detailsCount = 0
  let resume!: () => void
  const pause = new Promise<void>((resolve) => {
    resume = resolve
  })
  let finish!: () => void
  const cleanup = new Promise<void>((resolve) => {
    finish = resolve
  })
  const sent: number[][] = []
  await page.route('**/settings/task-cache?**', async (route) => {
    const url = new URL(route.request().url())
    if (url.searchParams.get('summary') === '1') {
      summaryCount++
      return route.fulfill({ json: { ...summary, items: [] } })
    }
    detailsCount++
    if (detailsCount === 2) await pause
    await route.fulfill({ json: { ...summary, items: sent.length ? items.slice(1) : items } })
  })
  await page.route('**/settings/task-cache/cleanup', async (route) => {
    sent.push(route.request().postDataJSON().task_ids)
    await cleanup
    await route.fulfill({
      json: { ok: true, cleaned_ids: [1], freed_size_bytes: 1, skipped_ids: [51], failed: [] },
    })
  })
  await page.goto('/__frontend__/admin')
  await page.goto('/admin/settings')
  await page.locator('[data-task-cache] summary').click()
  await expect(page.locator('[data-task-cache-open]')).toBeVisible()
  expect(summaryCount).toBeGreaterThan(0)
  expect(detailsCount).toBe(0)
  await page.locator('[data-task-cache-open]').click()
  const modal = page.getByRole('dialog', { name: '清理任务文件' })
  const rows = modal.locator('[data-task-cache-item]')
  await expect(rows).toHaveCount(50)
  const wrap = modal.locator('[data-task-cache-table-wrap]')
  expect(await wrap.evaluate((node) => node.scrollWidth - node.clientWidth)).toBeLessThanOrEqual(1)
  await page.setViewportSize({ width: 320, height: 844 })
  expect(await wrap.evaluate((node) => node.scrollWidth - node.clientWidth)).toBeLessThanOrEqual(1)
  if (process.env.REVIEW_LAYOUT && /^[\w-]+$/.test(process.env.REVIEW_LAYOUT)) {
    await page.screenshot({
      path: join(
        process.env.DOCUMENTCHECK_TEST_DIR || '../tmp',
        `layout-review/${process.env.REVIEW_LAYOUT}/cache-320.png`,
      ),
      animations: 'disabled',
    })
  }
  await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')))
  await expect.poll(() => detailsCount).toBe(2)
  await rows.first().check()
  await modal.getByRole('button', { name: '下一页' }).click()
  await rows.first().check()
  resume()
  await expect(modal.locator('[data-task-cache-selection]')).toContainText('已选择 2 个任务')
  await modal.locator('[data-task-cache-cleanup]').click()
  await modal.locator('[data-confirm-ok]').click()
  await expect.poll(() => sent.length).toBe(1)
  await expect(modal.locator('[data-task-cache-cleanup]')).toBeDisabled()
  await expect(rows.first()).toBeDisabled()
  finish()
  await expect(modal.locator('.flash.success')).toContainText('已清理 1 个任务')
  await expect(modal.locator('.flash.error')).toContainText('已跳过 1 个')
  await expect(modal.locator('[data-task-cache-selection]')).toContainText('已选择 1 个任务')
  expect(sent).toEqual([[1, 51]])
  await page.keyboard.press('Escape')
  await expect(modal).not.toBeVisible()
})
