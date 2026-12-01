import { expect, test } from '@playwright/test'

test('报告终审按任务类型组合筛选，分页保留条件并兼容普通用户入口', async ({ page }, testInfo) => {
  test.setTimeout(60_000)
  expect((await page.request.post('/__frontend__/review-queue-fixture')).ok()).toBe(true)
  try {
    await page.goto('/__frontend__/admin')
    await page.goto('/admin/final-reviews?keyword=终审筛选示例')
    const form = page.locator('.final-review-queue-filter')
    const type = form.getByRole('combobox', { name: '任务类型', exact: true })
    const status = form.getByRole('combobox', { name: '终审状态', exact: true })
    const rows = page.locator('.final-review-queue-table tbody tr:has(a)')
    const taskTypes = [
      ['document_check', '单文档检查'],
      ['consistency_check', '多文档对照'],
      ['language_consistency_check', '跨语种检查'],
      ['image_check', '图片检查'],
      ['video_check', '视频检查'],
    ] as const
    await expect(type.locator('option')).toHaveText([
      '全部类型',
      ...taskTypes.map(([, label]) => label),
    ])
    await expect(page.locator('.pagination-summary')).toContainText('共 27 条')
    for (const [value, label] of taskTypes) {
      await type.selectOption(value)
      await form.getByRole('button', { name: '筛选', exact: true }).click()
      await expect(type).toHaveValue(value)
      await expect(rows).toHaveCount(value === 'image_check' ? 20 : 1)
      expect(await rows.locator('td:nth-child(2)').allTextContents()).toEqual(
        Array(value === 'image_check' ? 20 : 1).fill(label),
      )
    }
    await type.selectOption('image_check')
    await status.selectOption('empty')
    await form.getByRole('button', { name: '筛选', exact: true }).click()
    await page.getByRole('link', { name: '下一页', exact: true }).click()
    await expect(rows).toHaveCount(3)
    await page.reload()
    await expect(type).toHaveValue('image_check')
    await expect(status).toHaveValue('empty')
    await expect(form.getByRole('textbox', { name: '文件名称' })).toHaveValue('终审筛选示例')
    await expect(page.getByRole('spinbutton', { name: '跳转页码' })).toHaveValue('2')
    await page.getByRole('combobox', { name: '每页条数' }).selectOption('50')
    await expect(rows).toHaveCount(23)
    await expect(type).toHaveValue('image_check')
    await type.selectOption('language_consistency_check')
    await form.getByRole('button', { name: '筛选', exact: true }).click()
    await expect(rows).toHaveCount(1)
    await expect(page.getByRole('spinbutton', { name: '跳转页码' })).toHaveValue('1')
    await expect(page.getByRole('combobox', { name: '每页条数' })).toHaveValue('50')
    await page.screenshot({ path: testInfo.outputPath('final-review-filter-desktop.png') })

    await page.setViewportSize({ width: 768, height: 900 })
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
    await form.screenshot({ path: testInfo.outputPath('final-review-filter-tablet.png') })

    await page.getByRole('button', { name: '切换主题' }).click()
    await page.setViewportSize({ width: 390, height: 844 })
    await expect(page.locator('html')).toHaveAttribute('data-theme', 'dark')
    await type.selectOption('video_check')
    await form.getByRole('button', { name: '筛选', exact: true }).click()
    await expect(rows).toHaveCount(1)
    await expect(type).toHaveValue('video_check')
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
    await page.screenshot({ path: testInfo.outputPath('final-review-filter-mobile-dark.png') })

    expect((await page.request.post('/__frontend__/review-fixture')).ok()).toBe(true)
    await page.goto('/__frontend__/review-identity/final-reviewer')
    await page.goto('/final-reviews?keyword=终审筛选示例&task_type=video_check')
    await expect(rows).toHaveCount(1)
    await expect(type).toHaveValue('video_check')
    await type.selectOption('consistency_check')
    await form.getByRole('button', { name: '筛选', exact: true }).click()
    expect(new URL(page.url()).pathname).toBe('/final-reviews')
    await expect(rows.locator('td:nth-child(2)')).toHaveText('多文档对照')
    await expect(rows.getByRole('link', { name: '审核报告' })).toHaveAttribute(
      'href',
      /^\/tasks\/\d+\/reviews$/,
    )
  } finally {
    await page.request.delete('/__frontend__/review-queue-fixture')
    await page.request.delete('/__frontend__/review-fixture')
  }
})
