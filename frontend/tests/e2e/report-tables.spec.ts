import { expect, test } from '@playwright/test'

const taskTypes = [
  ['document_check', '单文档'],
  ['consistency_check', '多文档'],
  ['language_consistency_check', '跨语种'],
  ['image_check', '图片'],
  ['video_check', '视频'],
] as const

for (const [taskType, label] of taskTypes) {
  test(`${label}报告在用户端和管理端使用表格并保存初审`, async ({ page }, testInfo) => {
    const errors: string[] = []
    page.on('pageerror', (error) => errors.push(error.message))
    try {
      const fixture = await page.request.post(
        `/__frontend__/review-fixture?mode=ip&task_type=${taskType}`,
      )
      expect(fixture.ok()).toBe(true)
      const { task_id: taskId } = await fixture.json()
      await page.setViewportSize({ width: 1440, height: 1000 })
      await page.goto(`/tasks/${taskId}`)
      const table = page.locator('.report-table').first()
      const rows = table.locator('tr[data-report-item]')
      const filter = page.getByRole('combobox', { name: '确认状态', exact: true })
      const visibleRows = page.locator('[data-report-item]:visible')
      const filterCount = page.locator('[data-report-filter-count]')
      await expect(rows).toHaveCount(2)
      await expect(filter).toHaveValue('all')
      await filter.selectOption('pending')
      await expect(visibleRows).toHaveCount(2)
      await expect(filterCount).toHaveText('显示 2 / 2 条')
      await expect(page.locator('.report-review-card, [data-final-review-form]')).toHaveCount(0)
      await expect(page.locator('[data-save-initial]')).toHaveCount(0)
      const expectedHeaders =
        taskType === 'image_check'
          ? ['条目', 'AI检查结论', 'AI判定', '是否认可 AI 结论']
          : [
              '条目',
              '严重程度',
              '证据可信度',
              '问题类型',
              '位置',
              '原文/证据',
              '问题描述',
              '影响',
              '修改建议',
              'AI判定',
              '是否认可 AI 结论',
            ]
      await expect(table.locator('thead th')).toHaveText(expectedHeaders)
      await rows.first().locator('input[value=accepted]').check()
      await expect(rows.first().locator('[data-initial-save-status]')).toHaveText('已保存')
      await expect(rows.first()).toBeHidden()
      await expect(visibleRows).toHaveCount(1)
      await expect(filterCount).toHaveText('显示 1 / 2 条')
      await page.reload()
      await expect(filter).toHaveValue('pending')
      await expect(rows.first()).toBeHidden()
      await expect(rows.last()).toBeVisible()
      await rows.last().locator('input[value=rejected]').check()
      await page.locator('[data-report-rejection-choice=evidence_insufficient]').click()
      await expect(rows.last().locator('[data-initial-save-status]')).toHaveText('已保存')
      await expect(visibleRows).toHaveCount(0)
      await expect(filterCount).toHaveText('显示 0 / 2 条')
      await expect(page.locator('[data-report-filter-empty]')).toBeVisible()
      await expect(page.locator('[data-report-count=pending_review]')).toHaveText('0')
      await filter.selectOption('accepted')
      await expect(visibleRows).toHaveCount(1)
      await expect(rows.first()).toBeVisible()
      await filter.selectOption('rejected')
      await expect(visibleRows).toHaveCount(1)
      await expect(rows.last()).toBeVisible()
      await filter.selectOption('all')
      await expect(visibleRows).toHaveCount(2)
      await page.reload()
      await expect(rows.first().locator('input[value=accepted]')).toBeChecked()
      await expect(rows.last().locator('input[value=rejected]')).toBeChecked()
      await expect(rows.last().locator('[data-report-rejection-reason]')).toHaveValue(
        'evidence_insufficient',
      )
      await page.getByRole('link', { name: '报告终审与记录', exact: true }).click()
      await expect(page.locator('[data-report-audit] [data-report-item]')).toHaveCount(1)
      await expect(page.locator('[data-final-review-form]')).toHaveCount(0)
      await expect(page.locator('[data-report-acceptance-status]')).toHaveCount(0)
      await page.getByRole('link', { name: '检查报告', exact: true }).click()
      await expect(rows).toHaveCount(2)

      await page.goto('/__frontend__/admin')
      await page.goto(`/admin/tasks/${taskId}`)
      await filter.selectOption('pending')
      await expect(visibleRows).toHaveCount(0)
      await expect(page.locator('[data-report-filter-empty]')).toBeVisible()
      await filter.selectOption('accepted')
      await expect(visibleRows).toHaveCount(1)
      await expect(rows.first()).toBeVisible()
      await filter.selectOption('rejected')
      await expect(visibleRows).toHaveCount(1)
      await expect(rows.last()).toBeVisible()
      await filter.selectOption('all')
      await expect(table.locator('thead th')).toHaveText(expectedHeaders)
      await expect(rows.first().locator('input[value=accepted]')).toBeChecked()
      await expect(page.locator('.report-review-card, [data-final-review-form]')).toHaveCount(0)
      await page.getByRole('link', { name: '报告终审与记录', exact: true }).click()
      await expect(page.locator('[data-report-audit] [data-report-item]')).toHaveCount(1)
      await expect(page.locator('[data-final-review-form]')).toHaveCount(1)
      await expect(page.locator('[data-report-acceptance-status]')).toHaveCount(0)
      await page.getByRole('link', { name: '检查报告', exact: true }).click()
      await expect(rows).toHaveCount(2)
      await table.screenshot({ path: testInfo.outputPath(`${taskType}-desktop.png`) })
      await page.locator('[data-report-summary]').screenshot({
        path: testInfo.outputPath(`${taskType}-filters-desktop.png`),
      })
      await page.getByRole('button', { name: '切换主题' }).click()
      await expect(page.locator('html')).toHaveAttribute('data-theme', 'dark')
      await page.setViewportSize({ width: 390, height: 844 })
      await filter.selectOption('pending')
      await expect(visibleRows).toHaveCount(0)
      await page.locator('[data-report-summary]').screenshot({
        path: testInfo.outputPath(`${taskType}-filters-mobile.png`),
      })
      await filter.selectOption('all')
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(
        390,
      )
      await rows.last().locator('input[value=rejected]').scrollIntoViewIfNeeded()
      await expect(rows.last().locator('input[value=rejected]')).toBeVisible()
      expect(
        await table.locator('..').evaluate((node) => node.scrollWidth - node.clientWidth),
      ).toBeLessThanOrEqual(1)
      await table.locator('..').screenshot({ path: testInfo.outputPath(`${taskType}-mobile.png`) })

      const exported = await page.request.get(`/admin/tasks/${taskId}/export`)
      expect(exported.ok()).toBe(true)
      const exportPage = await page.context().newPage()
      try {
        await exportPage.setContent(await exported.text())
        await expect(exportPage.locator('.report-table tbody tr')).toHaveCount(2)
        await expect(exportPage.locator('.report-review-card')).toHaveCount(0)
        await expect(exportPage.locator('.report-table th').first()).toHaveText('条目')
        await exportPage.setViewportSize({ width: 390, height: 844 })
        expect(
          await exportPage
            .locator('.report-table-wrap')
            .first()
            .evaluate((node) => node.scrollWidth - node.clientWidth),
        ).toBeLessThanOrEqual(1)
      } finally {
        await exportPage.close()
      }
      const excel = await page.request.get(`/admin/tasks/${taskId}/export.xlsx`)
      expect(excel.ok()).toBe(true)
      expect(excel.headers()['content-type']).toContain('spreadsheetml.sheet')
      expect(errors).toEqual([])
    } finally {
      await page.request.delete('/__frontend__/review-fixture')
    }
  })
}

test('未确认筛选在取消原因选择、补充原因和保存失败时保留条目', async ({ page }) => {
  try {
    const fixture = await page.request.post('/__frontend__/review-fixture?mode=ip')
    const { task_id: taskId } = await fixture.json()
    await page.goto(`/tasks/${taskId}?report_acceptance=pending`)
    const rows = page.locator('[data-report-item]')
    const first = rows.first()
    await expect(page.getByRole('combobox', { name: '确认状态', exact: true })).toHaveValue(
      'pending',
    )
    await first.locator('input[value=rejected]').check()
    await page.locator('[data-report-rejection-modal]').press('Escape')
    await expect(first.locator('input[value=pending]')).toBeChecked()
    await expect(first).toBeVisible()

    const saveUrl = await page
      .locator('[data-report-results]')
      .getAttribute('data-report-classification-url')
    await page.route(
      `**${saveUrl}`,
      (route) =>
        route.fulfill({
          status: 503,
          contentType: 'application/json',
          body: JSON.stringify({ ok: false, error: '暂时无法保存，请重试。' }),
        }),
      { times: 1 },
    )
    await first.locator('input[value=accepted]').click()
    await expect(first.locator('[data-initial-save-status]')).toHaveText('暂时无法保存，请重试。')
    await expect(first.locator('input[value=pending]')).toBeChecked()
    await expect(page.locator('[data-report-item]:visible')).toHaveCount(2)
    await expect(page.locator('[data-report-filter-count]')).toHaveText('显示 2 / 2 条')

    await first.locator('input[value=rejected]').check()
    await page.locator('[data-report-rejection-choice=other]').click()
    await expect(first).toBeVisible()
    await expect(first).toHaveAttribute('data-acceptance-status', 'pending')
    await first.locator('[data-report-rejection-note]').fill('需要核对适用条件。')
    await first.locator('[data-report-rejection-note]').press('Tab')
    await expect(first.locator('[data-initial-save-status]')).toHaveText('已保存')
    await expect(first).toBeHidden()
    await expect(rows.last()).toBeVisible()
    await expect(page.locator('[data-report-filter-count]')).toHaveText('显示 1 / 2 条')
  } finally {
    await page.request.delete('/__frontend__/review-fixture')
  }
})

test('连续审核不同条目时迟到响应保留较新汇总', async ({ page }) => {
  const held = Promise.withResolvers<void>()
  const release = Promise.withResolvers<void>()
  try {
    const fixture = await page.request.post('/__frontend__/review-fixture?mode=ip')
    const { task_id: taskId } = await fixture.json()
    await page.goto(`/tasks/${taskId}`)
    const rows = page.locator('[data-report-item]')
    await expect(page.locator('[data-report-filter-count]')).toHaveText('显示 2 / 2 条')
    await page.route(
      `**/tasks/${taskId}/report-items`,
      async (route) => {
        const saved = await route.fetch()
        held.resolve()
        await release.promise
        await route.fulfill({ response: saved })
      },
      { times: 1 },
    )
    await rows.first().locator('input[value=accepted]').check()
    await held.promise
    await rows.last().locator('input[value=accepted]').check()
    await expect(rows.last().locator('[data-initial-save-status]')).toHaveText('已保存')
    await expect(page.locator('[data-report-count=accepted]')).toHaveText('2')
    release.resolve()
    await expect(rows.first().locator('[data-initial-save-status]')).toHaveText('已保存')
    await expect(page.locator('[data-report-count=accepted]')).toHaveText('2')
    await expect(page.locator('[data-report-count=pending_review]')).toHaveText('0')
  } finally {
    release.resolve()
    await page.request.delete('/__frontend__/review-fixture')
  }
})

test('报告片段刷新保留未确认筛选并按最新保存状态更新条目', async ({ page, context }) => {
  const otherPage = await context.newPage()
  try {
    const fixture = await page.request.post('/__frontend__/review-fixture?mode=ip')
    const { task_id: taskId } = await fixture.json()
    await page.goto(`/tasks/${taskId}?report_acceptance=pending`)
    await expect(page.locator('[data-report-filter-count]')).toHaveText('显示 2 / 2 条')
    await otherPage.goto(`/tasks/${taskId}`)
    const otherItem = otherPage.locator('[data-report-item]').first()
    await otherItem.locator('input[value=accepted]').check()
    await expect(otherItem.locator('[data-initial-save-status]')).toHaveText('已保存')
    await page.bringToFront()
    const refreshed = page.waitForResponse((response) => {
      const url = new URL(response.url())
      return url.pathname === `/tasks/${taskId}` && url.searchParams.get('_poll') === '1'
    })
    await page.evaluate(() => {
      const root = document.querySelector<HTMLElement>('[data-task-detail]')!
      root.dataset.detailActive = '1'
      root.dataset.detailRevision = ''
      document.dispatchEvent(new Event('visibilitychange'))
    })
    expect((await refreshed).ok()).toBe(true)
    await expect(page.getByRole('combobox', { name: '确认状态', exact: true })).toHaveValue(
      'pending',
    )
    await expect(page.locator('[data-report-filter-count]')).toHaveText('显示 1 / 2 条')
    await expect(page.locator('[data-report-item]').first()).toBeHidden()
    await expect(page.locator('[data-report-item]').last()).toBeVisible()
    await expect(page.locator('[data-report-count=accepted]')).toHaveText('1')
  } finally {
    await otherPage.close()
    await page.request.delete('/__frontend__/review-fixture')
  }
})
