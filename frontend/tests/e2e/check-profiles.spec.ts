import { expect, test } from '@playwright/test'

test('方案切换固定执行配置的检查项、保留文件并提交方案快照', async ({ page }) => {
  await page.goto('/__frontend__/user')
  const form = page.locator('.ui-task-composer')
  await expect(form).toBeVisible()
  const first = form.locator('input[type=checkbox][name=checks]').first()
  const defaultId = await first.inputValue()
  await expect(first).toBeChecked()
  await expect(first).toBeDisabled()
  const file = form.locator('input[type=file]')
  await file.setInputFiles({
    name: '软件方案验证.txt',
    mimeType: 'text/plain',
    buffer: Buffer.from('接口 POST /users 的请求字段为 userId，响应字段为 userId。'),
  })
  await form.locator('select[name=profile_id]').selectOption('software')
  await expect(form.locator(`input[name=checks][value="${defaultId}"]`)).toHaveCount(0)
  await expect(form.locator('input[name=checks]:checked')).not.toHaveCount(0)
  await form.locator('select[name=profile_id]').selectOption('default')
  await expect(
    form.locator(`input[type=checkbox][name=checks][value="${defaultId}"]`),
  ).toBeChecked()
  await form.locator('select[name=profile_id]').selectOption('software')
  expect(await file.evaluate((node: HTMLInputElement) => node.files?.[0]?.name)).toBe(
    '软件方案验证.txt',
  )
  expect(
    await form
      .locator('input[type=checkbox][name=checks]')
      .evaluateAll((nodes: HTMLInputElement[]) =>
        nodes.every((node) => node.checked && node.disabled),
      ),
  ).toBe(true)
  expect(
    await form.evaluate((node: HTMLFormElement) => new FormData(node).getAll('checks').length),
  ).toBe(await form.locator('input[type=checkbox][name=checks]').count())
  await form.getByRole('button', { name: '提交检查', exact: true }).click()
  const row = page.locator('tr[data-task-id]').filter({ hasText: '软件方案验证.txt' }).first()
  await expect(row).toContainText('软件文档方案')
  const href = await row.locator('.task-report-link').getAttribute('href')
  await page.goto(href!)
  await expect(page.locator('.report-meta-list')).toContainText('软件文档方案')
  await expect(page.locator('.report-meta-list')).toContainText('版本')
  await page.goto('/')
  await expect(page.locator('.ui-task-composer select[name=profile_id]')).toHaveValue('software')
})

test('方案从检查项池勾选组合，池中提示词集中维护', async ({ page }, testInfo) => {
  await page.goto('/__frontend__/admin')
  await page.goto('/admin/settings')
  await expect(page.locator('[name=global_concurrency]')).toBeVisible()
  await expect(page.locator('[data-prompt-panel]')).toHaveCount(4)
  await expect(page.locator('select[name=profile_id]')).toHaveCount(0)
  await page.goto('/admin/rules?profile_id=software')
  await expect(page.locator('[name=global_concurrency]')).toHaveCount(0)
  const composition = page.locator('[data-profile-composition]')
  await expect(composition).toBeVisible()
  const choice = composition
    .locator('[data-profile-check-choice]')
    .filter({ has: page.getByText('文档规范性检查', { exact: true }) })
  const check = choice.locator('[name=profile_checks]')
  const itemId = await check.inputValue()
  const originalChecked = await check.isChecked()
  await composition.locator('[data-profile-check-search]').fill('文档规范性')
  await expect(choice).toBeVisible()
  await check.check()
  await composition.getByRole('button', { name: '保存方案', exact: true }).click()
  await expect(check).toBeChecked()
  await page.screenshot({ path: testInfo.outputPath('check-pool-desktop.png'), fullPage: true })
  await page.goto('/?profile_id=software')
  const submitted = page.locator(
    `.ui-task-composer input[type=checkbox][name=checks][value="${itemId}"]`,
  )
  await expect(submitted).toBeChecked()
  await expect(submitted).toBeDisabled()

  await page.goto('/admin/rules?tab=items&profile_id=software')
  await expect(page.locator('[data-prompt-tab]')).toHaveCount(0)
  const panel = page.locator('[data-prompt-panel=document_check]')
  await panel
    .locator(`[data-check-item-row][data-check-item-id="${itemId}"] [data-check-item-toggle]`)
    .click()
  const editor = page.locator(`#check-item-detail-${itemId}`)
  await expect(editor).toBeVisible()
  const prompt = editor.locator('[name=prompt]')
  const original = await prompt.inputValue()
  await prompt.fill(original + '\n软件方案浏览器验证标记。')
  await expect(editor.locator('[name=default_selected]')).toHaveCount(0)
  await Promise.all([
    page.waitForEvent('domcontentloaded'),
    editor.getByRole('button', { name: '保存', exact: true }).click(),
  ])
  await expect(page).toHaveURL(/tab=items/)
  await panel
    .locator(`[data-check-item-row][data-check-item-id="${itemId}"] [data-check-item-toggle]`)
    .click()
  await expect(prompt).toHaveValue(original + '\n软件方案浏览器验证标记。')
  await prompt.fill(original)
  await Promise.all([
    page.waitForEvent('domcontentloaded'),
    editor.getByRole('button', { name: '保存', exact: true }).click(),
  ])
  await page.goto('/admin/rules?profile_id=software')
  await check.setChecked(originalChecked)
  await composition.getByRole('button', { name: '保存方案', exact: true }).click()
  await page.locator('[data-profile-switch]').selectOption('default')
  await expect(page).toHaveURL(/profile_id=default/)
  await page.locator('[data-profile-switch]').selectOption('software')
  await expect(page).toHaveURL(/profile_id=software/)
  await page.setViewportSize({ width: 1280, height: 800 })
  await page.getByRole('button', { name: '切换主题' }).click()
  await expect
    .poll(() => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
    .toBe(true)
  await page.screenshot({ path: testInfo.outputPath('check-profiles-1280.png'), fullPage: true })
  await page.getByRole('link', { name: '检查项池', exact: true }).click()
  await expect
    .poll(() => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
    .toBe(true)
  await page.screenshot({ path: testInfo.outputPath('check-pool-1280.png'), fullPage: true })
})

test('其他检查页面使用系统检查项且不展示方案选择', async ({ page }, testInfo) => {
  await page.goto('/__frontend__/admin')
  for (const path of ['/consistency', '/language-consistency', '/images', '/videos']) {
    await page.goto(`${path}?profile_id=software`)
    const form = page.locator('.ui-task-composer')
    await expect(form).toBeVisible()
    await expect(form.locator('[name=profile_id]')).toHaveCount(0)
    await expect(form.locator('input[name=checks]')).not.toHaveCount(0)
  }
  await page.goto('/admin/settings')
  for (const type of [
    'consistency_check',
    'language_consistency_check',
    'image_check',
    'video_check',
  ]) {
    await page.locator(`[data-prompt-tab=${type}]`).click()
    await expect(page.locator(`[data-prompt-panel=${type}]`)).toBeVisible()
  }
  await page.setViewportSize({ width: 1280, height: 800 })
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
  await page.screenshot({
    path: testInfo.outputPath('system-check-settings-1280.png'),
    fullPage: true,
  })
})

test('排序保存冲突保留未提交的提示词，按钮和快捷键移动同一条目', async ({ page }) => {
  await page.goto('/__frontend__/admin')
  await page.setViewportSize({ width: 1280, height: 800 })
  await page.goto('/admin/rules?tab=items')
  const table = page.locator('[data-check-item-table]')
  const order = () =>
    table
      .locator('[data-check-item-row]')
      .evaluateAll((nodes) => nodes.map((n) => n.getAttribute('data-check-item-id')!))
  const before = await order()
  const id = before[0]
  const row = table.locator(`[data-check-item-id="${id}"]`)
  const detail = table.locator(`[data-check-item-detail="${id}"]`)
  await row.locator('[data-check-item-toggle]').click()
  const prompt = detail.locator('textarea[name=prompt]')
  await prompt.fill('正在输入的草稿')
  const up = detail.getByRole('button', { name: '上移' })
  const down = detail.getByRole('button', { name: '下移' })
  await expect(up).toBeDisabled()
  const calls: string[] = []
  await page.route('**/admin/rules?tab=items', async (route) => {
    if (route.request().method() !== 'POST') return route.continue()
    const body = route.request().postDataBuffer()!.toString()
    calls.push(body)
    if (calls.length === 1 || body.includes('name="item_version"'))
      return route.fulfill({ status: 409, json: { ok: false, error: '检查项已更新，请刷新。' } })
    await route.fulfill({ status: 204 })
  })
  await down.click()
  await expect(page.getByText('检查项已更新，请刷新。')).toBeVisible()
  expect(await order()).toEqual(before)
  await expect(detail).toBeVisible()
  await expect(prompt).toHaveValue('正在输入的草稿')
  await down.click()
  await expect(up).toBeEnabled()
  expect((await order())[1]).toBe(id)
  expect(calls[1]).toContain('name="previous_ids"')
  await row.locator('[data-check-item-drag]').press('Alt+ArrowUp')
  await expect.poll(order).toEqual(before)
  await expect(down).toBeEnabled()
  await expect(prompt).toHaveValue('正在输入的草稿')
  await detail.getByRole('button', { name: '保存', exact: true }).click()
  await expect.poll(() => calls.length).toBe(4)
  await expect(detail.locator('form')).not.toHaveAttribute('aria-busy')
  await expect(prompt).toHaveValue('正在输入的草稿')
})

test('设置页加载完交互脚本后才允许切换标签和展开检查项', async ({ page }) => {
  await page.goto('/__frontend__/admin')
  const script = '**/static/frontend/assets/settings-*.js'
  let release!: () => void
  const ready = new Promise<void>((resolve) => {
    release = resolve
  })
  await page.route(script, async (route) => {
    await ready
    await route.continue()
  })
  const tab = page.locator('[data-prompt-tab=image_check]')
  const panel = page.locator('[data-prompt-panel=image_check]')
  const toggle = panel.locator('[data-check-item-toggle]').first()
  try {
    await Promise.all([
      page.waitForRequest(script),
      page.goto('/admin/settings', { waitUntil: 'domcontentloaded' }),
    ])
    await expect(tab).toBeDisabled()
    await expect(toggle).toBeDisabled()
  } finally {
    release()
  }
  await tab.click()
  await expect(panel).toBeVisible()
  await toggle.click()
  await expect(toggle).toHaveAttribute('aria-expanded', 'true')
  await expect(panel.locator('[data-check-item-detail]').first()).toBeVisible()
})
