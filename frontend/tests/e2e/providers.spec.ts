import { expect, test, type Page, type Locator } from '@playwright/test'
import { join } from 'node:path'

test.beforeEach(async ({ page }) => {
  page.on('pageerror', (error) => {
    throw error
  })
  expect((await page.request.post('/__frontend__/providers')).ok()).toBe(true)
})
test.afterEach(async ({ page }) => {
  await page.request.delete('/__frontend__/providers')
})

async function create(page: Page, type: string, name: string) {
  await page.goto('/models')
  await page.getByRole('button', { name: '添加提供商' }).click()
  const dialog = page.locator('#provider-modal-new')
  await dialog.locator('[name=name]').fill(name)
  await dialog.getByLabel('提供商类型').selectOption(type)
  await expect(dialog.locator('[name=name]')).toHaveValue(name)
  await expect(dialog.locator('[name=api_base]')).toHaveCount(0)
  await expect(dialog.locator('[name=is_active]')).toHaveCount(0)
  await expect(page.locator('.provider-table th')).toHaveText([
    '提供商',
    /连接信息/,
    '模型 ID',
    '限制',
    '操作',
  ])
  return dialog
}
async function checkWidth(page: Page, dialog: Locator, id: string) {
  for (const width of [1024, 1440]) {
    await page.setViewportSize({ width, height: width === 1024 ? 768 : 900 })
    await page.evaluate(() => new Promise(requestAnimationFrame))
    for (const node of [
      dialog.locator('.modal-card'),
      dialog.locator('.model-editor-table-wrap'),
    ]) {
      expect(await node.evaluate((el) => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(1)
    }
    await expect(dialog.getByRole('button', { name: '保存' })).toBeInViewport({ ratio: 1 })
    if (process.env.REVIEW_LAYOUT && /^[\w-]+$/.test(process.env.REVIEW_LAYOUT)) {
      await page.screenshot({
        path: join(
          process.env.DOCUMENTCHECK_TEST_DIR || '../tmp',
          'layout-review',
          process.env.REVIEW_LAYOUT,
          id + '-' + width + '.png',
        ),
        animations: 'disabled',
      })
    }
  }
}

test('提供商说明随类型切换，新窗口显示随包图片并保留表单草稿', async ({ page }) => {
  await page.goto('/models')
  await page.getByRole('button', { name: '添加提供商' }).click()
  const dialog = page.locator('#provider-modal-new')
  const type = dialog.getByLabel('提供商类型')
  const link = dialog.getByRole('link', { name: '使用说明' })
  await expect(link).toHaveCount(0)
  await type.selectOption('demo_account')
  await dialog.getByLabel('账号', { exact: true }).fill('alice')
  const opened = page.waitForEvent('popup')
  await link.click()
  const guide = await opened
  await expect(guide.locator('.guide-index [aria-current]')).toHaveText('示例账号服务')
  await expect(guide.locator('.guide-index')).not.toContainText('示例工作区')
  await guide
    .getByAltText('示例账号服务的连接设置')
    .evaluate((img: HTMLImageElement) => img.decode())
  await guide.close()
  await expect(dialog.getByLabel('账号', { exact: true })).toHaveValue('alice')
  await type.selectOption('demo_workspace')
  await expect(link).toHaveCount(0)
})

test('内置 API Key 按需查看，收起和关闭弹窗都清除明文', async ({ page }) => {
  await page.goto('/models')
  const provider = page.locator('.provider-table tbody tr').filter({ hasText: '示例模型服务' })
  await expect(provider.getByRole('cell').first()).toHaveText('示例模型服务')
  await expect(provider).not.toContainText('已设置')
  const open = provider.getByRole('button', { name: '编辑' })
  await open.click()
  const edit = page.locator('.provider-modal[open]')
  const key = edit.getByLabel('API Key', { exact: true })
  const show = edit.getByRole('button', { name: '显示密码' })
  await expect(key).toHaveValue('')
  await show.click()
  await expect(key).toHaveValue('example-frontend-key')
  await edit.getByRole('button', { name: '隐藏密码' }).click()
  await expect(key).toHaveValue('')
  await show.click()
  await expect(key).toHaveValue('example-frontend-key')
  await edit.getByRole('button', { name: '取消', exact: true }).click()
  await open.click()
  await expect(key).toHaveValue('')
  await expect(key).toHaveAttribute('type', 'password')
})

test('账号扩展按当前草稿认证、搜索、增量拉取、测试和保存，两个管理入口共享配置', async ({
  page,
}) => {
  const name = '浏览器验证·账号'
  const dialog = await create(page, 'demo_account', name)
  const toolbar = dialog.locator('.model-editor-head')
  await expect(toolbar.getByRole('button')).toHaveText(['验证账号', '拉取模型', '＋ 添加模型'])
  await expect(toolbar).not.toContainText('测试模型可能消耗额度')
  const header = dialog.getByRole('columnheader', { name: /^思考强度/ })
  const effort = dialog.getByRole('combobox', { name: '思考强度' })
  await expect(header).toHaveCSS('text-align', 'center')
  await expect(effort).toHaveCSS('text-align', 'center')
  const textCenter = (node: Element) => {
    const rect = node.getBoundingClientRect()
    const style = getComputedStyle(node)
    const offset = parseFloat(style.paddingLeft) - parseFloat(style.paddingRight)
    return (rect.left + rect.right + offset) / 2
  }
  expect(await effort.evaluate(textCenter)).toBeCloseTo(await header.evaluate(textCenter), 0)
  expect(await effort.evaluate((node) => node.clientWidth)).toBeLessThanOrEqual(96)
  await expect(dialog.getByLabel('账号', { exact: true })).toHaveAttribute(
    'placeholder',
    '请输入工作账号',
  )
  await expect(dialog.getByLabel('密码', { exact: true })).toHaveAttribute(
    'placeholder',
    '请输入密码',
  )
  await expect(dialog.getByLabel('区域', { exact: true }).locator('option').first()).toHaveText(
    '请选择服务区域',
  )
  const pass = 'ui-example-password'
  await dialog.getByLabel('账号', { exact: true }).fill('alice')
  await dialog.getByLabel('密码', { exact: true }).fill(pass)
  await expect(dialog.getByLabel('区域', { exact: true })).toHaveValue('east')
  await dialog.getByLabel('区域', { exact: true }).selectOption('west')
  await dialog.getByRole('button', { name: '验证账号' }).click()
  await expect(dialog.getByRole('status')).toContainText('账号验证通过')
  await expect(dialog.getByRole('button', { name: '预热' })).toHaveCount(0)
  await dialog.locator('[data-model-name]').fill('manual-extra')
  await dialog.locator('[data-model-reasoning-effort]').selectOption('high')
  await dialog.getByRole('button', { name: '拉取模型' }).click()
  const picker = page.getByRole('dialog', { name: '选择拉取模型' })
  await expect(picker).toContainText('8192 Token')
  await picker.getByLabel('搜索模型').fill('图文')
  await expect(picker.locator('.ui-fetched-models label')).toHaveCount(2)
  await picker.getByLabel('vision-a').check()
  await picker.getByLabel('搜索模型').fill('text')
  await picker.getByLabel('text-only').check()
  await picker.getByRole('button', { name: '加入当前清单' }).click()
  const rows = dialog.locator('[data-model-row]')
  await expect(rows).toHaveCount(3)
  await expect(rows.nth(0).locator('[data-model-reasoning-effort]')).toHaveValue('high')
  await expect(rows.nth(1).locator('[data-model-reasoning-effort] option')).toHaveCount(3)
  await expect(rows.nth(2).locator('[data-model-thinking]')).toBeDisabled()
  await expect(rows.nth(2).locator('[data-model-reasoning-effort]')).toBeDisabled()
  await rows.nth(1).locator('[data-model-reasoning-effort]').selectOption('low')
  await rows.nth(1).getByRole('button', { name: '测试' }).click()
  await expect(rows.nth(1).getByRole('status')).toContainText('毫秒')
  await rows.nth(1).locator('[data-model-reasoning-effort]').selectOption('high')
  await expect(rows.nth(1).getByRole('status')).toHaveCount(0)
  await dialog.getByRole('button', { name: '拉取模型' }).click()
  await picker.getByLabel('vision-a').uncheck()
  await picker.getByRole('button', { name: '加入当前清单' }).click()
  await expect(rows).toHaveCount(3)
  await expect(rows.nth(1).locator('[data-model-reasoning-effort]')).toHaveValue('high')
  await dialog.getByRole('button', { name: /添加模型/ }).click()
  await rows.last().locator('[data-model-name]').fill('vision-a')
  await rows.last().locator('[data-model-thinking]').check()
  await expect(dialog.locator('[data-model-summary]')).toContainText('4 个模型')
  await checkWidth(page, dialog, 'account')
  await dialog.getByRole('button', { name: '保存' }).click()
  const provider = page.locator('.provider-table tbody tr').filter({ hasText: name })
  await expect(provider).toContainText('最近认证通过')
  await expect(provider).toContainText('关闭思考')
  await expect(provider).toContainText('仅文本')
  expect(await page.content()).not.toContain(pass)
  await page.goto('/__frontend__/admin')
  await page.goto('/admin/models')
  await expect(provider).toContainText('区域 west')
  await provider.getByRole('button', { name: '编辑' }).click()
  const edit = page.locator('.provider-modal[open]')
  await expect(edit.getByLabel('提供商类型')).toBeDisabled()
  await expect(edit.getByRole('link', { name: '使用说明' })).toHaveAttribute(
    'href',
    '/admin/guide?topic=provider.demo_account',
  )
  await expect(edit.getByLabel('密码', { exact: true })).toHaveValue('')
  await expect(edit.getByLabel('密码', { exact: true })).toHaveAttribute(
    'placeholder',
    '请输入密码',
  )
  await expect(edit).not.toContainText('已设置')
  await edit.getByRole('button', { name: '显示密码' }).click()
  await expect(edit.getByLabel('密码', { exact: true })).toHaveValue(pass)
  const verify = page.waitForRequest('**/models/verify')
  await edit.getByRole('button', { name: '验证账号' }).click()
  expect((await verify).postDataJSON().secrets).toEqual({})
  await expect(edit.getByRole('status')).toContainText('验证通过')
  await edit.getByLabel('账号', { exact: true }).fill('other')
  await expect(edit.getByRole('note')).toContainText('请重新填写密码')
  await expect(edit.getByLabel('密码', { exact: true })).toHaveValue('')
  await edit.getByRole('button', { name: '验证账号' }).click()
  await expect(edit.getByRole('status')).toContainText('请填写密码')
  await edit.getByLabel('密码', { exact: true }).fill('discard-me')
  await edit.locator('[data-model-name]').first().fill('discard-this-too')
  await expect(edit.locator('[name=is_active]')).toHaveCount(0)
  await edit.getByRole('button', { name: '取消', exact: true }).click()
  await expect(edit).toHaveCount(0)
  await provider.getByRole('button', { name: '编辑' }).click()
  await expect(edit.getByLabel('账号', { exact: true })).toHaveValue('alice')
  await expect(edit.getByLabel('密码', { exact: true })).toHaveValue('')
  await expect(edit.locator('[data-model-name]').first()).toHaveValue('manual-extra')
  await expect(edit.getByRole('note')).toHaveCount(0)
  await edit.getByRole('button', { name: '保存' }).click()
  await expect(edit).toHaveCount(0)
  await page.goto('/images')
  await expect(page.locator('select[name=model_id]')).toContainText('仅文本')
})

test('目录专用扩展按清单约束字段和预热操作，停用时提示并可删除', async ({ page }) => {
  const name = '浏览器验证·工作区'
  const dialog = await create(page, 'demo_workspace', name)
  await expect(dialog.getByLabel('紧凑输出')).toBeChecked()
  await dialog.getByLabel('紧凑输出').uncheck()
  await dialog.getByLabel('工作区', { exact: true }).fill('team')
  await expect(dialog.getByLabel('优先级')).toHaveAttribute('placeholder', '请输入优先级')
  await dialog.getByLabel('优先级').fill('10')
  expect(
    await dialog
      .getByLabel('优先级')
      .evaluate((field: HTMLInputElement) => field.validity.rangeOverflow),
  ).toBe(true)
  await dialog.getByLabel('优先级').fill('5')
  await expect(dialog.locator('[data-model-name]')).toHaveCount(0)
  await expect(dialog.getByRole('button', { name: /添加模型|验证账号/ })).toHaveCount(0)
  await dialog.getByRole('button', { name: '拉取模型' }).click()
  const picker = page.getByRole('dialog', { name: '选择拉取模型' })
  await picker.getByLabel('workspace-vision').check()
  await picker.getByRole('button', { name: '加入当前清单' }).click()
  await expect(dialog.locator('[data-model-name]')).toHaveAttribute('readonly', '')
  await dialog.locator('[name=request_timeout]').fill('180')
  await expect(dialog.locator('[data-model-thinking],[data-model-reasoning-effort]')).toHaveCount(0)
  await dialog.getByRole('button', { name: '预热' }).click()
  await expect(dialog.getByRole('status')).toContainText('已预热')
  const request = page.waitForRequest('**/models/test')
  await dialog.getByRole('button', { name: '测试' }).click()
  expect((await request).postDataJSON().config).toEqual({
    workspace: 'team',
    priority: 5,
    compact: false,
  })
  await expect(dialog.getByRole('status')).toContainText('通过')
  await checkWidth(page, dialog, 'workspace')
  await dialog.getByRole('button', { name: '保存' }).click()
  const saved = page.locator('.provider-table tbody tr').filter({ hasText: name })
  await expect(saved).toContainText('workspace-vision')
  await page.request.delete('/__frontend__/providers')
  await page.reload()
  await expect(saved).toContainText('扩展未启用')
  await expect(saved.getByRole('button', { name: '编辑' })).toHaveCount(0)
  await page.request.post('/__frontend__/providers')
  await page.reload()
  await expect(saved.getByRole('button', { name: '编辑' })).toBeVisible()
  await saved.getByRole('button', { name: '删除' }).click()
  await page.locator('[data-confirm-ok]').click()
  await expect(saved).toHaveCount(0)
})

test('模型页先绑定确认弹窗再启用删除，取消后保留原记录', async ({ page }) => {
  const script = '**/static/frontend/assets/main-*.js'
  let release!: () => void
  const ready = new Promise<void>((resolve) => {
    release = resolve
  })
  await page.route(script, async (route) => {
    await ready
    await route.continue()
  })
  const row = page.locator('.provider-table tbody tr').filter({ hasText: '示例模型服务' })
  const remove = row.getByRole('button', { name: '删除' })
  const posts: string[] = []
  page.on('request', (request) => {
    if (request.method() === 'POST' && new URL(request.url()).pathname === '/models')
      posts.push(request.url())
  })
  try {
    await Promise.all([page.waitForRequest(script), page.goto('/models', { waitUntil: 'commit' })])
    await expect(page.getByRole('button', { name: '添加提供商' })).toBeDisabled()
    await expect(row.getByRole('button', { name: '编辑' })).toBeDisabled()
    await expect(remove).toBeDisabled()
  } finally {
    release()
  }
  await remove.click()
  await expect(page.locator('.confirm-popover')).toContainText('凭据和认证缓存')
  await page.locator('[data-confirm-cancel]').click()
  await expect(page.locator('.confirm-popover')).toHaveCount(0)
  await expect(row).toBeVisible()
  expect(posts).toEqual([])
})

test('空目录、拉取失败和模型无权限时保留手工项，换类型会撤销旧请求', async ({ page }) => {
  const dialog = await create(page, 'demo_account', '临时草稿')
  const account = dialog.getByLabel('账号', { exact: true })
  await account.fill('empty')
  await dialog.getByLabel('密码', { exact: true }).fill('browser-secret')
  const model = dialog.locator('[data-model-name]')
  await model.fill('forbidden')
  await dialog.getByRole('button', { name: '拉取模型' }).click()
  await expect(dialog.getByRole('status')).toContainText('未返回')
  await account.fill('offline')
  await dialog.getByRole('button', { name: '拉取模型' }).click()
  await expect(dialog.locator('.ui-model-result.is-error')).toBeVisible()
  await expect(model).toHaveValue('forbidden')
  const row = dialog.locator('[data-model-row]')
  await row.getByRole('button', { name: '测试' }).click()
  await expect(row.getByRole('status')).toContainText('无权限')
  await model.fill('manual-any')
  await row.getByRole('button', { name: '测试' }).click()
  await expect(row.getByRole('status')).toContainText('通过')
  await account.fill('slow')
  const pending = page.waitForRequest('**/models/fetch')
  await dialog.getByRole('button', { name: '拉取模型' }).click()
  const id = (await pending).postDataJSON().draft_id
  const canceled = page.waitForRequest(
    (r) => r.url().endsWith('/models/cancel') && r.postDataJSON().draft_id === id,
  )
  await dialog.getByLabel('提供商类型').selectOption('openai')
  await canceled
  await expect(dialog.locator('[name=api_key]')).toHaveValue('')
  await expect(model).toHaveValue('')
  await expect(dialog.getByRole('status')).toHaveCount(0)
  await expect(dialog.locator('[data-fetch-models]')).toBeEnabled()
})

test('限流和本地校验失败保留输入，修正后可跳过验证直接保存', async ({ page }) => {
  const name = '浏览器验证·保存草稿'
  const dialog = await create(page, 'demo_account', name)
  const account = dialog.getByLabel('账号', { exact: true })
  const password = dialog.getByLabel('密码', { exact: true })
  const model = dialog.locator('[data-model-name]')
  await account.fill('alice')
  await password.fill('limited-ui-secret')
  await model.fill('busy')
  const result = page.waitForResponse('**/models/test')
  await dialog.getByRole('button', { name: '测试' }).click()
  expect((await (await result).json()).code).toBe('rate_limited')
  await expect(dialog.getByRole('status')).toContainText('限流')
  await expect(model).toHaveValue('busy')
  await model.fill('manual-after-error')
  await account.fill('invalid account')
  await dialog.getByRole('button', { name: '保存' }).click()
  await expect(dialog.getByRole('alert')).toContainText('连续字符')
  await expect(password).toHaveValue('limited-ui-secret')
  await expect(model).toHaveValue('manual-after-error')
  await expect(dialog.getByRole('button', { name: '关闭', exact: true })).toBeEnabled()
  await account.fill('alice')
  await password.fill('wrong')
  await dialog.getByRole('button', { name: '保存' }).click()
  const saved = page.locator('.provider-table tbody tr').filter({ hasText: name })
  await expect(saved).toContainText('manual-after-error')
  await expect(saved).not.toContainText(/已设置|暂无认证记录|最近认证/)
  await saved.getByRole('button', { name: '删除' }).click()
  await page.locator('[data-confirm-ok]').click()
  await expect(saved).toHaveCount(0)
})
