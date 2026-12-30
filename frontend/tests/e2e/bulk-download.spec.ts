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

test('任务操作列在拖窄、状态更新和侧栏变化后仍完整展示三个操作', async ({ page }, testInfo) => {
  await page.setViewportSize({ width: 2560, height: 900 })
  await page.goto('/?keyword=批量报告验证&status=completed')
  const table = page.locator('.task-table-wrap')
  const boundary = table.locator('th:nth-last-child(2)').getByRole('separator')
  await expect(boundary).toBeVisible()
  for (let i = 0; i < 6; i++) await boundary.press('ArrowRight')
  await page.locator('[data-task-filters] select[name=status]').selectOption('canceled')
  await expect(page).toHaveURL(/status=canceled/)
  const actions = table.locator('[data-task-status="canceled"] .task-actions').first()
  async function checkActions(retry = '重试') {
    await expect(actions.locator('.small-button')).toHaveText(['查看', retry, '删除'])
    const bounds = await actions.locator('.small-button').evaluateAll((nodes) =>
      nodes.map((node) => {
        const { x, right, top } = node.getBoundingClientRect()
        return { x, right, top }
      }),
    )
    const cell = (await actions.boundingBox())!
    for (const b of bounds) {
      expect(Math.abs(b.top - bounds[0]!.top)).toBeLessThan(1)
      expect(b.x).toBeGreaterThanOrEqual(cell.x - 1)
      expect(b.right).toBeLessThanOrEqual(cell.x + cell.width + 1)
    }
  }
  await checkActions()
  await boundary.press('ArrowRight')
  await checkActions()
  await boundary.press('Enter')
  for (const width of [2560, 1440, 1024]) {
    await page.setViewportSize({ width, height: 900 })
    await page.getByRole('separator', { name: '调整侧栏宽度' }).press('End')
    await checkActions()
    const file = table.locator('.task-file-cell').first()
    expect((await file.boundingBox())!.width).toBeGreaterThanOrEqual(180)
    expect(await table.evaluate((el) => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(1)
    expect((await file.locator('.task-report-link').boundingBox())!.height).toBeLessThanOrEqual(42)
    await page.screenshot({ path: testInfo.outputPath('actions-' + width + '.png') })
  }
  const retry = actions.getByRole('button', { name: '重试', exact: true })
  // 在页面的防重复提交逻辑更新按钮后拦截导航，核对等待中的实际布局。
  await page.evaluate(() =>
    window.addEventListener('submit', (event) => event.preventDefault(), { once: true }),
  )
  await retry.click()
  await checkActions('重试中')
  await page.goto('/__frontend__/admin')
  await page.goto('/admin/tasks?keyword=批量报告验证')
  await checkActions()
})
