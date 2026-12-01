import { expect, test } from '@playwright/test'

test('误报规则按检查功能筛选并在分页与管理操作后保留条件', async ({ page }, testInfo) => {
  test.setTimeout(90_000)
  const fixture = await page.request.post('/__frontend__/suppression-fixture')
  expect(fixture.ok()).toBe(true)
  try {
    await page.goto('/__frontend__/admin')
    await page.goto('/admin/rules#report-suppression-rules')
    const section = page.locator('[data-report-suppression-rules]')
    const rows = section.locator('[data-report-suppression-row]')
    const functionSelect = section.getByRole('combobox', { name: '检查功能', exact: true })
    const functions = [
      'document_check',
      'consistency_check',
      'language_consistency_check',
      'image_check',
      'video_check',
    ]
    await expect(functionSelect.locator('option')).toHaveCount(6)
    await expect(section.locator('[data-report-suppression-summary]')).toContainText('116')
    for (const taskType of functions) {
      await functionSelect.selectOption(taskType)
      await section.getByRole('button', { name: '筛选', exact: true }).click()
      await expect(functionSelect).toHaveValue(taskType)
      await expect(rows).toHaveCount(20)
      expect(
        await rows.evaluateAll((nodes) => [
          ...new Set(nodes.map((node) => node.getAttribute('data-rule-task-type'))),
        ]),
      ).toEqual([taskType])
    }
    await section.getByRole('link', { name: '清空筛选' }).click()
    await expect(functionSelect).toHaveValue('')
    await expect(section.locator('[data-report-suppression-summary]')).toContainText('116')

    await page.goto(
      '/admin/rules?profile_id=software&rule_task_type=image_check&rule_status=candidate&rule_keyword=问题#report-suppression-rules',
    )
    await section.getByRole('link', { name: '下一页', exact: true }).click()
    await expect(rows).toHaveCount(3)
    await expect(functionSelect).toHaveValue('image_check')
    await expect(section.getByLabel('搜索规则')).toHaveValue('问题')
    await expect(section.getByRole('combobox', { name: '状态', exact: true })).toHaveValue(
      'candidate',
    )
    await expect(page.locator('[data-profile-switch]')).toHaveValue('software')
    await rows.first().getByRole('button', { name: '启用', exact: true }).click()
    await expect(rows).toHaveCount(2)
    await expect(functionSelect).toHaveValue('image_check')
    await expect(section.getByLabel('跳转页码')).toHaveValue('2')
    await section.getByRole('combobox', { name: '状态', exact: true }).selectOption('enabled')
    await section.getByRole('button', { name: '筛选', exact: true }).click()
    await expect(rows).toHaveCount(1)
    await expect(section.getByLabel('跳转页码')).toHaveValue('1')
    await expect(rows.first()).toHaveAttribute('data-rule-status', 'enabled')
    await page.screenshot({ path: testInfo.outputPath('suppression-filter-desktop.png') })

    await page.getByRole('button', { name: '切换主题' }).click()
    await page.setViewportSize({ width: 390, height: 844 })
    await expect(page.locator('html')).toHaveAttribute('data-theme', 'dark')
    await functionSelect.scrollIntoViewIfNeeded()
    await expect(functionSelect).toBeVisible()
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
    await page.screenshot({ path: testInfo.outputPath('suppression-filter-mobile-dark.png') })
    await rows.first().getByRole('button', { name: '停用', exact: true }).click()
    await expect(rows).toHaveCount(0)
    await expect(section.locator('[data-report-suppression-empty]')).toBeVisible()
    await expect(functionSelect).toHaveValue('image_check')
    await expect(section.getByRole('combobox', { name: '状态', exact: true })).toHaveValue(
      'enabled',
    )
    await section.getByRole('link', { name: '清空筛选' }).click()
    await expect(functionSelect).toHaveValue('')
    await expect(section.getByLabel('搜索规则')).toHaveValue('')
    await expect(section.getByRole('combobox', { name: '状态', exact: true })).toHaveValue('')
    await expect(page.locator('[data-profile-switch]')).toHaveValue('software')
  } finally {
    await page.request.delete('/__frontend__/suppression-fixture')
  }
})
