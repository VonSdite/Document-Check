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

test('任务操作列在拖窄、状态更新和侧栏变化后保持两列对齐', async ({ page }, testInfo) => {
  await page.setViewportSize({ width: 2560, height: 900 })
  await page.goto('/?keyword=批量报告验证&status=completed')
  const table = page.locator('.task-table-wrap')
  const boundary = table.locator('th:nth-last-child(2)').getByRole('separator')
  await expect(boundary).toBeVisible()
  for (let i = 0; i < 6; i++) await boundary.press('ArrowRight')
  await page.locator('[data-task-filters] select[name=status]').selectOption('')
  const actions = table.locator('.task-actions')
  const checkActions = async () => {
    await expect(actions).toHaveCount(3)
    await expect(actions.getByRole('link', { name: '查看', exact: true })).toHaveCount(3)
    await expect(actions.getByRole('button', { name: '更多操作' })).toHaveCount(3)
    await expect(actions.getByRole('menuitem')).toHaveCount(0)
    const bounds = await actions.evaluateAll((nodes) =>
      nodes.map((node) => {
        const cell = node.getBoundingClientRect()
        const view = node.querySelector('.task-view-action')!.getBoundingClientRect()
        const more = node.querySelector('.task-more')!.getBoundingClientRect()
        return {
          view: view.x,
          more: more.x,
          gap: more.left - view.right,
          offset: view.top - more.top,
          inside: view.left >= cell.left && more.right <= cell.right + 1,
        }
      }),
    )
    for (const row of bounds) {
      expect(row.inside).toBe(true)
      expect(Math.abs(row.offset)).toBeLessThan(1)
      expect(row.gap).toBeGreaterThanOrEqual(4)
      expect(row.view).toBeCloseTo(bounds[0]!.view, 0)
      expect(row.more).toBeCloseTo(bounds[0]!.more, 0)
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
    await table.screenshot({ path: testInfo.outputPath('actions-' + width + '.png') })
  }
  await page.goto('/__frontend__/admin')
  await page.goto('/admin/tasks?keyword=批量报告验证')
  await checkActions()
})

test('更多操作按状态呈现，键盘和鼠标可打开、切换并关闭，删除需要确认', async ({
  page,
}, testInfo) => {
  await page.setViewportSize({ width: 1280, height: 830 })
  await page.goto('/?keyword=批量报告验证')
  const row = (status: string) => page.locator('tr[data-task-status="' + status + '"]')
  const more = (status: string) => row(status).getByRole('button', { name: '更多操作' })
  const menu = page.getByRole('menu', { name: '任务操作' })
  const trigger = more('canceled')
  await trigger.click()
  await expect(trigger).toHaveAttribute('aria-expanded', 'true')
  await expect(menu).toBeInViewport({ ratio: 1 })
  await expect(menu.getByRole('menuitem')).toHaveText(['下载文档', '重试', '删除任务'])
  await expect(menu.getByRole('menuitem', { name: '下载文档' })).toHaveAttribute(
    'href',
    (await row('canceled').locator('.task-download-link').getAttribute('href'))!,
  )
  await page.screenshot({ path: testInfo.outputPath('actions-menu.png'), animations: 'disabled' })
  await trigger.click()
  await expect(menu).toHaveCount(0)
  await more('completed').click()
  await expect(menu.getByRole('menuitem')).toHaveText(['下载文档', '删除任务'])
  await page.locator('.page-title').click()
  await expect(menu).toHaveCount(0)
  await trigger.press('ArrowDown')
  await expect(menu.getByRole('menuitem').first()).toBeFocused()
  await page.keyboard.press('ArrowUp')
  await expect(menu.getByRole('menuitem', { name: '删除任务' })).toBeFocused()
  await page.keyboard.press('Escape')
  await expect(trigger).toBeFocused()
  await trigger.press('Enter')
  await expect(menu.getByRole('menuitem').first()).toBeFocused()
  await page.keyboard.press('End')
  await page.keyboard.press('Enter')
  const confirm = page.getByRole('dialog', { name: /批量报告验证-canceled/ })
  await expect(confirm).toBeInViewport({ ratio: 1 })
  await expect(menu).toHaveCount(0)
  await expect(confirm.getByRole('button', { name: '取消' })).toBeFocused()
  await page.screenshot({ path: testInfo.outputPath('delete-confirm.png'), animations: 'disabled' })
  await page.keyboard.press('Escape')
  await expect(trigger).toBeFocused()
  await page.getByRole('button', { name: '切换主题' }).click()
  await trigger.click()
  await expect(menu).toBeInViewport({ ratio: 1 })
  await page.screenshot({ path: testInfo.outputPath('actions-dark.png'), animations: 'disabled' })
  await menu.getByRole('menuitem', { name: '删除任务' }).click()
  // 核实确认时提交当前行的表单，保留同一批测试记录供后续检查。
  const form = row('canceled').locator('form[data-confirm]')
  const deletion = await form.getAttribute('action')
  await page.evaluate(() =>
    window.addEventListener(
      'submit',
      (event) => {
        event.preventDefault()
        if (event.target instanceof HTMLFormElement)
          document.body.dataset.lastSubmit = event.target.getAttribute('action') || ''
      },
      { once: true },
    ),
  )
  await confirm.getByRole('button', { name: '删除任务' }).click()
  await expect(page.locator('body')).toHaveAttribute('data-last-submit', deletion!)
  await expect(confirm).not.toBeVisible()
  await trigger.click()
  await page.evaluate(() =>
    window.addEventListener('submit', (event) => event.preventDefault(), { once: true }),
  )
  await menu.getByRole('menuitem', { name: '重试' }).click()
  await expect(menu.getByRole('menuitem', { name: '重试中' })).toBeDisabled()
})
