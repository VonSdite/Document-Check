import { join } from 'node:path'
import { expect, test } from '@playwright/test'

test('各工作区在桌面窗口下使用统一侧栏并把表格滚动限制在容器内', async ({ page }) => {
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
    ['ip-users', '/admin/settings?tab=ip_users'],
    ['final-reviews', '/admin/final-reviews'],
    ['permissions', '/admin/permissions'],
    ['overview', '/admin/overview'],
  ] as const
  for (const [name, path] of pages) {
    await page.setViewportSize({ width: 1440, height: 960 })
    await page.goto(path)
    if (name !== 'login') await expect(page.locator('.app-sidebar')).toBeAttached()
    if (['tasks', 'comparison', 'language', 'images', 'videos', 'admin'].includes(name)) {
      await expect(page.locator('.ui-task-composer')).toBeVisible()
    }
    for (const width of [1440, 1024, 1280, 1920, 2560]) {
      await page.setViewportSize({ width, height: width === 1024 ? 768 : 960 })
      await page.evaluate(async () => {
        await document.fonts.ready
        await new Promise(requestAnimationFrame)
      })
      const overflow = await page.evaluate(
        () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
      )
      if (name !== 'login') {
        await expect(page.locator('.app-sidebar')).toBeVisible()
        const account = await page.locator('.app-account').boundingBox()
        const theme = await page.getByRole('button', { name: '切换主题' }).boundingBox()
        expect(
          Math.abs(account!.y + account!.height / 2 - theme!.y - theme!.height / 2),
        ).toBeLessThan(2)
        expect(theme!.x).toBeGreaterThanOrEqual(account!.x + account!.width)
        expect(
          await page
            .locator('.app-sidebar-footer')
            .evaluate((node) => node.scrollWidth - node.clientWidth),
        ).toBeLessThanOrEqual(1)
        expect(
          await page.locator('main.page').evaluate((el) => el.getBoundingClientRect().left),
        ).toBeGreaterThanOrEqual(70)
      }
      if (name === 'report') {
        const table = page.locator('.report-table').first()
        await expect(table.locator('thead')).toBeVisible()
        const head = table.locator('th.report-field-confidence_label')
        expect((await head.boundingBox())!.width).toBeGreaterThanOrEqual(70)
        const acceptance = table.locator('td.report-acceptance-cell').first()
        const bounds = await acceptance.boundingBox()
        expect(bounds!.x + bounds!.width).toBeLessThanOrEqual(width)
        await expect(table.locator('tbody tr').first()).toHaveCSS('display', 'table-row')
        await expect(
          table.getByRole('radio', { name: '不认可', exact: true }).first(),
        ).toBeVisible()
      }
      if (name === 'tasks' || name === 'admin') {
        await expect(page.getByRole('button', { name: '提交检查', exact: true })).toBeInViewport({
          ratio: 1,
        })
        const row = page.locator('[data-task-id]').first()
        await expect(row).toHaveCSS('display', 'table-row')
        await expect(row.locator('.task-status-cell')).toBeVisible()
        if (name === 'tasks') {
          const list = page.locator('.task-table-wrap')
          expect(
            await list.evaluate((node) => node.scrollWidth - node.clientWidth),
          ).toBeLessThanOrEqual(1)
        }
        const view = row.locator('.task-view-action')
        await expect(view).toBeVisible()
        expect((await row.locator('.task-file-cell').boundingBox())!.width).toBeGreaterThanOrEqual(
          180,
        )
        const box = await view.boundingBox()
        expect(box!.x + box!.width).toBeLessThanOrEqual(width)
      }
      expect.soft(overflow, '/' + name + ' ' + width + 'px').toBeLessThanOrEqual(1)
      if (process.env.REVIEW_LAYOUT && /^[\w-]+$/.test(process.env.REVIEW_LAYOUT)) {
        if (
          width === 1440 ||
          width === 1024 ||
          (width === 2560 && ['tasks', 'admin', 'report', 'overview'].includes(name))
        )
          await page.screenshot({
            path: join(
              process.env.DOCUMENTCHECK_TEST_DIR || '../tmp',
              `layout-review/${process.env.REVIEW_LAYOUT}/${name}-${width}.png`,
            ),
            animations: 'disabled',
            fullPage: name === 'report' || name === 'tasks',
          })
      }
    }
  }
  expect(errors).toEqual([])
})

test('切换方案、跳过无效文件和清空筛选时保留有效草稿', async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 800 })
  await page.goto('/')
  const form = page.locator('.ui-task-composer')
  const profile = form.locator('select[name=profile_id]')
  await profile.selectOption('software')
  await page.goto('/?profile_id=default')
  await expect(profile).toHaveValue('default')
  const first = form.locator('.check-chip').first()
  await expect(first).toBeVisible()
  await form.getByRole('button', { name: '收起检查项' }).click()
  await expect(first).not.toBeVisible()
  const toggle = form.getByRole('button', { name: '展开检查项' })
  await expect(toggle).toHaveAttribute('aria-expanded', 'false')
  await toggle.click()
  await expect(first).toBeVisible()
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

test('模型标签在悬停时保持可辨，长清单仅滚动弹窗内容区', async ({ page }) => {
  const name = '模型列表布局验证'
  const headers = { Accept: 'application/json', 'Sec-Fetch-Site': 'same-origin' }
  const create = await page.request.post('/models', {
    headers,
    form: {
      name,
      api_base: 'https://example.test',
      models: ['a', 'b', 'c', 'd', 'e', 'z'.repeat(200)].join('\n'),
    },
  })
  expect(create.ok()).toBe(true)
  await page.setViewportSize({ width: 1024, height: 640 })
  await page.goto('/models')
  const row = page.locator('.provider-table tbody tr').filter({ hasText: name })
  const providerId = await row.locator('[name=provider_id]').inputValue()
  try {
    const chips = row.locator('[data-provider-model]:visible')
    await expect(chips).toHaveCount(5)
    await row.hover()
    expect(await chips.first().evaluate((el) => getComputedStyle(el).borderTopStyle)).toBe('solid')
    await row.getByRole('button', { name: '查看全部' }).click()
    await expect(chips).toHaveCount(6)
    expect(
      await chips.last().evaluate((el) => el.scrollWidth - el.clientWidth),
    ).toBeLessThanOrEqual(1)
    await row.getByRole('button', { name: '收起' }).click()
    await row.getByRole('button', { name: '编辑' }).click()
    const dialog = page.locator('.provider-modal[open]')
    const first = dialog.locator('[data-model-row]').first()
    await first.hover()
    for (const control of [first.locator('[data-model-name]'), first.locator('select')]) {
      expect(await control.evaluate((el) => getComputedStyle(el).borderColor)).not.toBe(
        'rgba(0, 0, 0, 0)',
      )
    }
    await dialog.getByRole('button', { name: /添加模型/ }).click()
    await expect(dialog.locator('[data-model-name]').last()).toBeInViewport({ ratio: 1 })
    await expect(dialog.getByRole('button', { name: '保存' })).toBeInViewport({ ratio: 1 })
    await expect(dialog.getByRole('heading', { name: '编辑提供商' })).toBeInViewport({ ratio: 1 })
    expect(
      await dialog.locator('[data-model-editor]').evaluate((el) => el.scrollTop),
    ).toBeGreaterThan(0)
    expect(
      await dialog
        .locator('.model-editor-table-wrap')
        .evaluate((el) => el.scrollHeight - el.clientHeight),
    ).toBeLessThanOrEqual(1)
  } finally {
    await page.request.post('/models', {
      headers,
      form: { action: 'delete', provider_id: providerId },
    })
  }
})

test('管理表单支持键盘操作，确认删除默认聚焦取消并恢复焦点', async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 800 })
  await page.goto('/models')
  const row = page.locator('.provider-table tbody tr').first()
  const remove = row.getByRole('button', { name: '删除' })
  await expect(remove).toBeInViewport({ ratio: 1 })
  await remove.click()
  await expect(page.locator('[data-confirm-cancel]')).toBeFocused()
  await page.keyboard.press('Escape')
  await expect(remove).toBeFocused()
  await row.getByRole('button', { name: '编辑' }).click()
  const dialog = page.locator('.provider-modal[open]')
  await expect(dialog.locator('input[name=name]')).toBeFocused()
  await expect(dialog.locator('[data-model-editor][data-component-ready]')).toBeVisible()
  await expect(page.locator('#provider-modal-new [data-model-editor]')).not.toHaveAttribute(
    'data-component-ready',
  )
  for (const width of [1440, 1024, 1280]) {
    await page.setViewportSize({ width, height: width === 1024 ? 768 : 960 })
    await page.evaluate(() => new Promise(requestAnimationFrame))
    for (const node of [
      dialog.locator('.modal-card'),
      dialog.locator('.model-editor-table-wrap'),
    ]) {
      expect
        .soft(await node.evaluate((el) => el.scrollWidth - el.clientWidth), '编辑模型 ' + width)
        .toBeLessThanOrEqual(1)
    }
    await expect(dialog.getByRole('button', { name: '保存' })).toBeInViewport({ ratio: 1 })
    if (process.env.REVIEW_LAYOUT && /^[\w-]+$/.test(process.env.REVIEW_LAYOUT)) {
      await page.screenshot({
        path: join(
          process.env.DOCUMENTCHECK_TEST_DIR || '../tmp',
          `layout-review/${process.env.REVIEW_LAYOUT}/editor-${width}.png`,
        ),
        animations: 'disabled',
      })
    }
  }
  await dialog.getByRole('button', { name: /添加模型/ }).click()
  await expect(dialog.locator('[data-model-name]').last()).toBeFocused()
  await page.keyboard.press('Escape')
  await expect(dialog).toHaveCount(0)
  await page.goto('/__frontend__/admin')
  await page.goto('/admin/permissions')
  const first = page.locator('[data-permission-user]').first()
  await expect(first.locator('input[name="permissions"]').last()).toBeVisible()
  await expect(page.locator('.permission-table thead')).toBeVisible()
  await page.getByLabel('选择本页全部用户').check()
  await expect(first.locator('[data-user-domain-select] input')).toBeChecked()
})

test('管理设置收到无效响应时恢复上一次保存值并提示失败', async ({ page }) => {
  await page.goto('/__frontend__/admin')
  await page.goto('/admin/settings')
  await page.route('**/admin/settings*', async (route) => {
    if (route.request().method() !== 'POST') return route.continue()
    await route.fulfill({ status: 200, json: {} })
  })
  const diagnostics = page.locator('[data-auto-save-setting]')
  const saved = await diagnostics.isChecked()
  await diagnostics.click()
  await expect(page.getByText('定位日志设置保存失败，请稍后重试。')).toBeVisible()
  await expect(diagnostics).toBeChecked({ checked: saved })
  await page.goto('/admin/settings?tab=ip_users')
  const editor = page.locator('[data-ip-username-input]').first()
  const value = await editor.inputValue()
  await editor.fill('新名称')
  await editor.press('Enter')
  await expect(page.getByText('IP 用户名保存失败，请稍后重试。')).toBeVisible()
  await expect(editor).toHaveValue(value)
})

test('前端脚本尚未就绪时，管理导航及终审列表也保持在视口内', async ({ page }) => {
  await page.goto('/__frontend__/admin')
  await page.setViewportSize({ width: 1280, height: 800 })
  let resume!: () => void
  const ready = new Promise<void>((resolve) => {
    resume = resolve
  })
  await page.route('**/assets/main-*.js', async (route) => {
    await ready
    await route.continue()
  })
  try {
    await page.goto('/admin/final-reviews', { waitUntil: 'commit' })
    await expect(page.locator('#app-navigation .topbar')).toBeVisible()
    await expect(page.locator('.final-review-queue-table')).toBeVisible()
    await expect(page.locator('.table-wrap').first()).toHaveCSS('overflow-x', 'auto')
    for (const width of [1024, 1280, 1440]) {
      await page.setViewportSize({ width, height: 800 })
      expect
        .soft(
          await page.evaluate(
            () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
          ),
          width + 'px',
        )
        .toBeLessThanOrEqual(1)
    }
  } finally {
    resume()
  }
  await expect(page.locator('.app-sidebar')).toBeAttached()
})

test('调整表格列宽保留操作空间，键盘和鼠标均可恢复整表默认宽度', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 960 })
  await page.goto('/tasks/1')
  const table = page.locator('.report-table').first()
  const acceptance = table.locator('th.report-acceptance-cell')
  const edge = table.locator('th.report-status-cell').getByRole('separator')
  const width = async () => (await acceptance.boundingBox())!.width
  const initial = await width()
  await edge.focus()
  await expect(edge).toHaveAttribute('aria-valuenow', /^\d+$/)
  for (let i = 0; i < 8; i++) await page.keyboard.press('ArrowRight')
  expect(await width()).toBeGreaterThanOrEqual(127)
  await page.setViewportSize({ width: 1024, height: 800 })
  expect(await width()).toBeGreaterThanOrEqual(127)
  await page.keyboard.press('Enter')
  await expect(table.locator('colgroup[data-table-resize-columns]')).toHaveCount(0)
  expect(await width()).toBeCloseTo(initial, 0)

  await page.setViewportSize({ width: 1440, height: 960 })
  const description = table.locator('th.report-field-description')
  const handle = description.getByRole('separator')
  const before = (await description.boundingBox())!.width
  await handle.scrollIntoViewIfNeeded()
  const box = (await handle.boundingBox())!
  await page.mouse.move(box.x + box.width / 2, box.y + 10)
  await page.mouse.down()
  await page.mouse.move(box.x + box.width / 2 + 18, box.y + 10, { steps: 4 })
  await page.mouse.up()
  expect((await description.boundingBox())!.width).toBeGreaterThan(before + 12)
  await handle.dblclick()
  await expect(table.locator('colgroup[data-table-resize-columns]')).toHaveCount(0)
  expect((await description.boundingBox())!.width).toBeCloseTo(before, 0)

  await page.setViewportSize({ width: 1024, height: 768 })
  await page.goto('/')
  const line = page.locator('.task-file-line').filter({ hasText: 'VX120' }).first()
  const name = await line.locator('.task-report-link').boundingBox()
  const icon = await line.locator('.task-download-link').boundingBox()
  expect(icon!.y).toBeLessThan(name!.y + name!.height)
  expect(icon!.x).toBeGreaterThanOrEqual(name!.x + name!.width - 1)
})

test('状态选择即时筛选，批量操作按需出现并保留上传草稿', async ({ page }, testInfo) => {
  await page.setViewportSize({ width: 2560, height: 940 })
  await page.goto('/')
  const form = page.locator('.ui-task-composer')
  const list = page.locator('[data-task-list-panel]')
  await expect(form).toBeVisible()
  const input = form.locator('[type=file]')
  const documents = Array.from({ length: 5 }, (_, i) => ({
    name: [
      '产品安装手册.pdf',
      '参数核对清单.xlsx',
      '发布说明.docx',
      '快速入门.pdf',
      '设备调试指南.docx',
    ][i]!,
    mimeType: 'application/octet-stream',
    buffer: Buffer.alloc(1024 * (18 + i * 25)),
  }))
  await input.setInputFiles(documents)
  await expect(form.locator('.ui-file-row')).toHaveCount(5)
  await expect(form.locator('.ui-file-total')).toContainText('分别生成 5 份报告')
  const status = list.getByRole('combobox', { name: '状态', exact: true })
  const toggle = list.getByRole('button', { name: '自动刷新', exact: true })
  await toggle.click()
  await expect(toggle).toHaveAttribute('aria-pressed', 'false')
  const bulk = list.locator('[data-bulk-download-button]')
  await expect(bulk).toBeHidden()
  await status.selectOption('completed')
  await expect(page).toHaveURL(/status=completed/)
  await list.locator('[data-bulk-task-toggle]').check()
  await expect(bulk).toBeVisible()
  await expect(list.locator('[data-bulk-delete-button]')).toBeEnabled()
  for (const width of [2560, 1920, 1440, 1024]) {
    await page.setViewportSize({ width, height: 940 })
    await expect(bulk).toBeInViewport({ ratio: 1 })
    expect(await list.evaluate((node) => node.scrollWidth - node.clientWidth)).toBeLessThanOrEqual(
      1,
    )
    const files = form.locator('.ui-file-list')
    const fields = (await form.locator('.ui-composer-fields').boundingBox())!
    expect((await files.boundingBox())!.width).toBeCloseTo(fields.width, 0)
    expect(await files.evaluate((el) => el.scrollHeight - el.clientHeight)).toBeLessThanOrEqual(1)
    if (width === 2560) {
      const rows = await form
        .locator('.ui-file-row')
        .evaluateAll((nodes) => nodes.map((n) => n.getBoundingClientRect().top))
      expect(new Set(rows).size).toBe(1)
    }
    if (width === 2560 || width === 1024)
      await page.screenshot({
        path: testInfo.outputPath('selected-' + width + '.png'),
        fullPage: true,
      })
  }
  const checked = await list.locator('[data-bulk-task]:checked').count()
  await expect(list.locator('[data-selection-summary]')).toHaveText(`已选 ${checked} 个任务`)
  await list.getByRole('button', { name: '取消选择' }).click()
  await expect(list.locator('[data-bulk-task-toggle]')).toBeFocused()
  await expect(list.locator('[data-bulk-task]:checked')).toHaveCount(0)
  await expect(bulk).toBeHidden()
  await expect(list.locator('.metric-grid.task-stats')).toBeVisible()
  await list.getByRole('link', { name: '清空筛选' }).click()
  await expect(status).toHaveValue('')
  expect(await input.evaluate((node: HTMLInputElement) => node.files?.length)).toBe(5)
  await form.getByText('清空全部', { exact: true }).click()
  await expect(form.locator('.ui-file-row')).toHaveCount(0)
  await expect(toggle).toHaveAttribute('aria-pressed', 'false')
})

test('收起侧栏后账户区只保留一行，问号支持键盘关闭', async ({ page }) => {
  for (const path of ['/', '/__frontend__/admin']) {
    await page.goto(path)
    await page.getByRole('button', { name: '收起侧栏' }).click()
    const footer = page.locator('.app-sidebar-footer')
    const theme = footer.getByRole('button', { name: '切换主题' })
    await expect(theme).toBeVisible()
    expect((await footer.boundingBox())!.height).toBeLessThanOrEqual(52)
    expect(await footer.evaluate((el) => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(1)
    await page.getByRole('button', { name: '展开侧栏' }).click()
    const tip = page.locator('.check-row--fixed .check-chip-tip').first()
    await tip.focus()
    await expect(page.getByRole('tooltip')).toBeVisible()
    await page.keyboard.press('Escape')
    await expect(page.getByRole('tooltip')).toHaveCount(0)
    await expect(tip).toBeFocused()
  }
})

test('侧栏可以拉宽、收起、从图标栏拉出，宽度保留且受工作区约束', async ({ page }) => {
  await page.setViewportSize({ width: 1600, height: 900 })
  await page.goto('/')
  const handle = page.getByRole('separator', { name: '调整侧栏宽度' })
  const sidebar = page.locator('.app-sidebar')
  const width = async () => (await sidebar.boundingBox())!.width
  await expect(handle).toBeVisible()
  const initial = await width()
  const drag = async (to: number, cancel = false) => {
    const box = (await handle.boundingBox())!
    await page.mouse.move(box.x + box.width / 2, 280)
    await page.mouse.down()
    await page.mouse.move(to, 280, { steps: 8 })
    if (cancel) await page.keyboard.press('Escape')
    await page.mouse.up()
    await expect(page.locator('html')).not.toHaveClass(/sidebar-resizing/)
  }
  await drag(310)
  const saved = await width()
  expect(Math.abs(saved - 310)).toBeLessThan(2)
  expect((await page.locator('main.page').boundingBox())!.x).toBe(saved)
  await page.reload()
  await expect(handle).toHaveAttribute('aria-valuenow', String(saved))
  await page.setViewportSize({ width: 1024, height: 800 })
  await expect.poll(width).toBeLessThanOrEqual(224)
  await handle.click()
  await handle.press('ArrowRight')
  await page.setViewportSize({ width: 1600, height: 900 })
  await expect.poll(width).toBe(saved)
  const handleBox = (await handle.boundingBox())!
  await page.mouse.move(handleBox.x + 4, 240)
  await page.mouse.down()
  await page.mouse.move(190, 240)
  await page.evaluate(() => window.dispatchEvent(new Event('blur')))
  await page.mouse.up()
  await expect(page.locator('html')).not.toHaveClass(/sidebar-resizing/)
  expect(await width()).toBe(saved)
  await drag(100, true)
  expect(await width()).toBe(saved)
  await drag(100)
  await expect(page.locator('html')).toHaveAttribute('data-sidebar', 'collapsed')
  expect(await width()).toBe(72)
  await page.reload()
  await expect(handle).toHaveAttribute('aria-valuenow', '72')
  await handle.press('Enter')
  expect(await width()).toBe(saved)
  await handle.press('Home')
  await drag(250)
  await expect(page.locator('html')).toHaveAttribute('data-sidebar', 'expanded')
  const expanded = await width()
  expect(Math.abs(expanded - 250)).toBeLessThan(2)
  await handle.press('ArrowLeft')
  expect(await width()).toBe(expanded - 12)
  await handle.dblclick()
  await expect.poll(width).toBe(initial)
  await page.setViewportSize({ width: 1920, height: 960 })
  await page.goto('/__frontend__/admin')
  await handle.press('Shift+ArrowLeft')
  expect(await width()).toBe(180)
  const brand = sidebar.locator('.app-brand strong')
  const collapse = sidebar.getByRole('button', { name: '收起侧栏' })
  const role = sidebar.locator('.app-identity small')
  const theme = sidebar.getByRole('button', { name: '切换主题' })
  await expect(role).toHaveText('超级管理员')
  await expect(sidebar.getByRole('button', { name: '退出', exact: true })).toBeInViewport({
    ratio: 1,
  })
  for (const [text, button] of [
    [brand, collapse],
    [role, theme],
  ] as const) {
    const rect = (await text.boundingBox())!
    expect(rect.x + rect.width).toBeLessThanOrEqual((await button.boundingBox())!.x)
    expect(await text.evaluate((el) => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(1)
  }
  await handle.press('ArrowLeft')
  expect(await width()).toBe(72)
  await handle.press('ArrowRight')
  expect(await width()).toBe(180)
})

test('上传与设置控件上下对齐，上传限额和方案说明就近展示', async ({ page }) => {
  await page.goto('/')
  const form = page.locator('.ui-task-composer')
  await expect(form).toBeVisible()
  await expect(form.locator('.ui-file-picker .ui-file-limit')).toContainText('上传上限')
  await expect(form.locator('.ui-composer-footer')).not.toContainText('上传上限')
  for (const width of [1280, 1440, 1920, 2560]) {
    await page.setViewportSize({ width, height: 900 })
    const boxes = await form.locator('.ui-file-drop, select').evaluateAll((nodes) =>
      nodes.map((node) => {
        const { top, bottom } = node.getBoundingClientRect()
        return { top, bottom }
      }),
    )
    expect(boxes).toHaveLength(4)
    for (const box of boxes) {
      expect(Math.abs(box.top - boxes[0]!.top)).toBeLessThanOrEqual(1)
      expect(Math.abs(box.bottom - boxes[0]!.bottom)).toBeLessThanOrEqual(1)
    }
  }
  await expect(form.getByRole('combobox', { name: '检查方案', exact: true })).toBeVisible()
  const help = form.locator('.task-profile-field .help-tip')
  await help.focus()
  await expect(page.getByRole('tooltip')).toHaveText((await help.getAttribute('data-tip'))!)
})

test('窄桌面两组文件满选时标签和操作同排，视频批量选择横跨表单', async ({ page }, testInfo) => {
  await page.setViewportSize({ width: 1024, height: 800 })
  const files = Array.from({ length: 5 }, (_, i) => ({
    name: '设备' + (i + 1) + '.pdf',
    mimeType: 'application/pdf',
    buffer: Buffer.from('示例'),
  }))
  const form = page.locator('.ui-task-composer')
  await page.goto('/consistency')
  await page.getByRole('separator', { name: '调整侧栏宽度' }).press('End')
  const inputs = form.locator('input[type=file]')
  await inputs.first().setInputFiles(files)
  await inputs.last().setInputFiles(files.slice(0, 3))
  await expect(form.locator('.ui-file-row')).toHaveCount(8)
  await form.screenshot({ path: testInfo.outputPath('dual-files.png') })
  for (const control of await form.locator('.ui-file-control').all()) {
    expect((await control.locator('.field-label').boundingBox())!.height).toBeLessThanOrEqual(22)
    await expect(control.locator('.ui-file-drop')).toContainText('或拖入此处')
    expect(await control.evaluate((el) => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(1)
    await expect(control.getByRole('button', { name: /清空/ })).toBeVisible()
  }
  await page.goto('/videos')
  await inputs.setInputFiles(
    files.map((file) => ({
      ...file,
      name: file.name.replace('.pdf', '.mp4'),
      mimeType: 'video/mp4',
    })),
  )
  await expect(form.locator('.ui-file-row')).toHaveCount(5)
  const fields = (await form.locator('.ui-composer-fields').boundingBox())!
  expect((await form.locator('.ui-file-list').boundingBox())!.width).toBeCloseTo(fields.width, 0)
})
