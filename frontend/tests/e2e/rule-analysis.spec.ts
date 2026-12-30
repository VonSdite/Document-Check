import { expect, test } from '@playwright/test'

test('误报分析支持勾选、版本对比、人工核对和导出', async ({ page }) => {
  test.setTimeout(90000)
  await page.goto('/__frontend__/admin')
  await page.goto('/admin/rules#report-suppression-rules')
  const section = page.locator('[data-report-suppression-rules]')
  const row = section.locator('[data-report-suppression-row]').first()
  const box = row.locator('[data-analysis-rule]')
  const rule = Number(await box.getAttribute('data-analysis-rule'))
  const sample = {
    check: '1',
    method: 'Skill 包',
    target: 'abcd1234',
    name: '接口检查',
    rules: [rule],
    shared: ['通用方案'],
    profile: 'default',
    task_type: 'document_check',
    count: 1,
    groups: [{ label: '接口检查', value: '1' }],
    models: [{ label: '测试模型', value: 'm' }],
    active: 'v2',
    options: [
      { label: '当前版本', value: 'v2' },
      { label: '历史版本', value: 'v1' },
    ],
    paths: ['SKILL.md', 'references/checklist.md'],
    topics: { references: '参考资料优化' },
    token: 'preview',
  }
  const record = {
    ...sample,
    id: 12,
    created: '2026-12-16',
    model: '测试模型',
    version: '历史版本',
    status: 'completed',
    topics: ['参考资料优化'],
  }
  let started = false
  await page.route('**/admin/rules/analysis*', async (route) => {
    const req = route.request()
    if (req.method() === 'GET') {
      await route.fulfill({
        json: req.url().includes('?id=')
          ? {
              ...record,
              report: {
                summary: '请核对条件必填',
                changes: [
                  {
                    path: 'references/checklist.md',
                    before: '所有字段必填',
                    after: '满足条件时必填',
                    reason: '补充限定',
                    status: '修改',
                  },
                ],
              },
            }
          : { history: [record] },
      })
      return
    }
    const data = req.postDataJSON()
    expect(data.ids).toEqual([rule])
    if (data.action === 'preview') {
      await route.fulfill({
        json: { ...sample, selected: data.version || 'v2', compare: !!data.compare },
      })
    } else {
      expect(data).toMatchObject({
        model: 'm',
        version: 'v1',
        check: '1',
        compare: true,
        topics: ['references'],
      })
      started = true
      await route.fulfill({ json: { id: 12 }, status: 202 })
    }
  })
  await box.check()
  await section.getByRole('button', { name: '分析已选（1）' }).click()
  const dialog = page.getByRole('dialog')
  await dialog.locator('[name=analysis-version]').selectOption('v1')
  await dialog.getByRole('checkbox', { name: /对比历史/ }).check()
  await expect(dialog.getByRole('checkbox', { name: /对比历史/ })).toBeChecked()
  await dialog.getByRole('button', { name: '开始分析' }).click()
  await expect(dialog).toContainText('请核对条件必填')
  expect(started).toBe(true)
  await expect(dialog).toContainText('所有字段必填')
  await expect(dialog).toContainText('满足条件时必填')
  const download = page.waitForEvent('download')
  await dialog.getByRole('button', { name: '导出报告' }).click()
  expect((await download).suggestedFilename()).toContain('检查项优化报告')
  await page.keyboard.press('Escape')
  await section.getByRole('button', { name: '分析记录' }).click()
  await dialog.getByRole('button', { name: /接口检查/ }).click()
  await expect(dialog).toContainText('references/checklist.md')
  await page.setViewportSize({ width: 1280, height: 800 })
  await expect.poll(() => dialog.evaluate((el) => el.scrollWidth <= el.clientWidth)).toBe(true)
})
