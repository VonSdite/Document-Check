import { expect, test } from '@playwright/test'
import { readFile } from 'node:fs/promises'

test.beforeEach(async ({ page }) => {
  page.on('pageerror', (error) => {
    throw error
  })
  await page.goto('/__frontend__/user')
  const response = await page.request.post('/__frontend__/bulk-report-fixture')
  expect(response.ok()).toBeTruthy()
})

test.afterEach(async ({ page }) => {
  await page.request.delete('/__frontend__/bulk-report-fixture')
})

test('多选和全选后打包下载，刷新保留选择，取消任务仅参与删除', async ({ page }) => {
  await page.goto('/?keyword=批量报告验证')
  const button = page.locator('[data-bulk-download-button]')
  await expect(button).toBeDisabled()
  await page.locator('[data-bulk-task-toggle]').check()
  await expect(button).toContainText('批量下载 (2)')
  await expect(page.locator('[data-bulk-delete-button]')).toContainText('批量删除 (3)')
  await page.getByRole('button', { name: '刷新任务列表', exact: true }).click()
  await expect(page.locator('[data-bulk-task]:checked')).toHaveCount(3)
  const downloadPromise = page.waitForEvent('download')
  await button.click()
  const download = await downloadPromise
  expect(download.suggestedFilename()).toBe('检查报告.zip')
  const data = await readFile((await download.path())!)
  expect(data.subarray(0, 4).toString('hex')).toBe('504b0304')
  await expect(button).toBeEnabled()
  await expect(page.locator('[data-bulk-task]:checked')).toHaveCount(3)
  await page.locator('[data-bulk-task-toggle]').uncheck()
  await expect(button).toBeDisabled()
  await page.locator('[data-bulk-task][data-task-status="canceled"]').check()
  await expect(button).toBeDisabled()
  await expect(page.locator('[data-bulk-delete-button]')).toBeEnabled()
})

test('下载错误可见且可重试，下载按钮恢复可用状态', async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 800 })
  await page.goto('/?keyword=批量报告验证')
  const button = page.locator('[data-bulk-download-button]')
  await page.locator('[data-bulk-task][data-task-status="completed"]').check()
  await page.route('**/tasks/bulk-export', (route) =>
    route.fulfill({
      status: 409,
      json: { error: '所选任务暂无可下载报告，请刷新后重试。' },
    }),
  )
  await button.click()
  await expect(
    page.getByText('所选任务暂无可下载报告，请刷新后重试。', { exact: true }),
  ).toBeVisible()
  await expect(button).toBeEnabled()
  const box = await button.boundingBox()
  expect(box).not.toBeNull()
  expect(box!.x + box!.width).toBeLessThanOrEqual(1280)
  await page.unroute('**/tasks/bulk-export')
  const downloaded = page.waitForEvent('download')
  await button.click()
  await downloaded
})
