import { expect, test } from '@playwright/test'

test('各工作区在桌面和窄屏下把滚动限制在内容容器中', async ({ page }) => {
  test.setTimeout(90_000)
  const errors: string[] = []
  page.on('pageerror', (error) => errors.push(error.message))
  const pages = [
    ['tasks', '/'],
    ['comparison', '/consistency'],
    ['language', '/language-consistency'],
    ['images', '/images'],
    ['videos', '/videos'],
    ['models', '/models'],
    ['report', '/tasks/1'],
    ['audit', '/tasks/1/reviews'],
    ['guide', '/guide'],
    ['login', '/admin/login'],
    ['admin', '/__frontend__/admin'],
    ['rules', '/admin/rules'],
    ['settings', '/admin/settings'],
    ['permissions', '/admin/permissions'],
    ['overview', '/admin/overview'],
  ] as const
  for (const [name, path] of pages) {
    await page.setViewportSize({ width: 1440, height: 960 })
    await page.goto(path)
    if (name !== 'login')
      await expect(page.locator('.app-sidebar, .app-mobile-header')).toBeAttached()
    if (['tasks', 'comparison', 'language', 'images', 'videos', 'admin'].includes(name)) {
      await expect(page.locator('.ui-task-composer')).toBeVisible()
    }
    for (const width of [1440, 1024, 390, 320]) {
      await page.setViewportSize({ width, height: width > 900 ? 960 : 844 })
      await page.evaluate(async () => {
        await document.fonts.ready
        await new Promise(requestAnimationFrame)
      })
      const overflow = await page.evaluate(
        () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
      )
      if (name === 'report' && width <= 390) {
        const table = page.locator('.report-table-wrap').first()
        expect(
          await table.evaluate((node) => node.scrollWidth - node.clientWidth),
        ).toBeLessThanOrEqual(1)
        const download = page.locator('.source-file-download-link')
        expect(
          await download.evaluate((node) => node.scrollWidth - node.clientWidth),
        ).toBeLessThanOrEqual(1)
        const choice = table.getByRole('radio', { name: '不认可', exact: true }).first()
        const rect = await choice.boundingBox()
        expect(rect).not.toBeNull()
        expect(rect!.x + rect!.width).toBeLessThanOrEqual(width)
      }
      if (width <= 390 && (name === 'tasks' || name === 'admin')) {
        await expect(page.getByRole('button', { name: '提交检查', exact: true })).toBeInViewport({
          ratio: 1,
        })
        const table = page.locator('.task-table-wrap')
        expect(await table.evaluate((el) => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(1)
        const row = page.locator('[data-task-id]').first()
        await expect(row.locator('.task-status-cell')).toBeVisible()
        await expect(row.locator('.task-view-action')).toBeVisible()
        await expect(row.locator('.task-download-link')).toHaveCSS('opacity', '1')
      }
      expect.soft(overflow, '/' + name + ' ' + width + 'px').toBeLessThanOrEqual(1)
      if (process.env.REVIEW_LAYOUT && /^[\w-]+$/.test(process.env.REVIEW_LAYOUT)) {
        if (width === 1440 || width === 390)
          await page.screenshot({
            path: `../instance/layout-review/${process.env.REVIEW_LAYOUT}/${name}-${width}.png`,
            animations: 'disabled',
            fullPage: name === 'report' || name === 'tasks',
          })
      }
    }
  }
  expect(errors).toEqual([])
})

test('移动端切换方案、跳过无效文件和清空筛选时保留有效草稿', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 })
  await page.goto('/')
  const form = page.locator('.ui-task-composer')
  const profile = form.locator('select[name=profile_id]')
  await profile.selectOption('software')
  await page.goto('/?profile_id=default')
  await expect(profile).toHaveValue('default')
  const toggle = form.getByRole('button', { name: '展开检查项' })
  await expect(toggle).toHaveAttribute('aria-expanded', 'false')
  await toggle.click()
  await expect(form.locator('.check-chip').first()).toBeVisible()
  await form.getByRole('button', { name: '收起检查项' }).click()
  const upload = form.locator('[type=file]')
  await upload.setInputFiles({
    name: '待核实.PDF',
    mimeType: 'application/pdf',
    buffer: Buffer.from('test'),
  })
  await upload.setInputFiles({
    name: '跳过.zip',
    mimeType: 'application/zip',
    buffer: Buffer.from('test'),
  })
  await expect(form.locator('.ui-file-notice')).toContainText('格式不支持')
  await expect(form.locator('.ui-file-list')).toContainText('待核实.PDF')
  await page.locator('[data-task-filters] input[name=keyword]').fill('不存在的任务名称')
  await page.locator('[data-task-filters] button').click()
  await expect(page.getByText('没有匹配任务')).toBeVisible()
  await page.getByRole('link', { name: '清空筛选' }).click()
  await expect(page.locator('[data-task-filters] input[name=keyword]')).toHaveValue('')
  await expect(page.locator('.task-table-wrap')).toBeVisible()
  expect(await upload.evaluate((el: HTMLInputElement) => el.files?.[0]?.name)).toBe('待核实.PDF')
  await form.getByRole('button', { name: '移除 待核实.PDF' }).click()
  await expect(form.locator('.ui-file-notice')).toHaveCount(0)
  expect(await upload.evaluate((el: HTMLInputElement) => el.validationMessage)).toBe('请选择文档。')
})
