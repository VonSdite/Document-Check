import { expect, test } from '@playwright/test'

test('选择列表与主题一致，选项保留鼠标选择和键盘导航', async ({ page }, testInfo) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  await page.goto('/')
  const form = page.locator('.ui-task-composer')
  const rounds = form.locator('select[name=check_rounds]')
  await rounds.selectOption('1')
  await rounds.click()
  await expect(rounds).toHaveCSS('appearance', 'base-select')
  await expect(form.locator('select:open')).toHaveCount(1)
  const one = rounds.locator('option:checked')
  await expect(one).toHaveText('1 轮')
  await expect(one).toBeInViewport({ ratio: 1 })
  await page.screenshot({ animations: 'disabled', path: testInfo.outputPath('rounds-light.png') })
  await page.keyboard.press('ArrowDown')
  await page.keyboard.press('Enter')
  await expect(rounds).toHaveValue('2')
  await expect(form.locator('select:open')).toHaveCount(0)
  await rounds.click()
  await rounds.locator('option[value="4"]').click()
  await expect(rounds).toHaveValue('4')
  await expect(rounds.locator('selectedcontent')).toHaveText('4 轮')
  expect(await form.evaluate((el: HTMLFormElement) => new FormData(el).get('check_rounds'))).toBe(
    '4',
  )
  await expect(rounds).toHaveCSS('box-shadow', 'none')
  await page.getByRole('button', { name: '切换主题' }).click()
  const model = form.locator('select[name=model_id]')
  await model.click()
  await expect(model.locator('option:checked')).toBeInViewport({ ratio: 1 })
  await page.screenshot({ animations: 'disabled', path: testInfo.outputPath('model-dark.png') })
  await page.keyboard.press('Escape')
  await expect(form.locator('select:open')).toHaveCount(0)
})

test('文件选择和拖放在单个、多个和移除后保持原位，焦点提示跟随键盘', async ({ page }, testInfo) => {
  await page.setViewportSize({ width: 1920, height: 870 })
  await page.goto('/')
  const form = page.locator('.ui-task-composer')
  const drop = form.locator('.ui-file-drop')
  const input = form.locator('[type=file]')
  await expect(drop).toBeVisible()
  const initial = await drop.boundingBox()
  const choose = page.waitForEvent('filechooser')
  await input.click()
  const chooser = await choose
  await chooser.setFiles({
    name: 'ETP48200-C5B6 嵌入式电源 用户手册.pdf',
    mimeType: 'application/pdf',
    buffer: Buffer.from('文件一'),
  })
  await expect(form.locator('.ui-file-row')).toHaveCount(1)
  await expect(drop).toHaveCSS('box-shadow', 'none')
  await expect(drop).toContainText('或拖入此处')
  expect(await drop.boundingBox()).toEqual(initial)
  const file = form.locator('.ui-file-row').first()
  const fileBounds = await file.boundingBox()
  await form.screenshot({ path: testInfo.outputPath('upload-one.png'), animations: 'disabled' })
  const transfer = await page.evaluateHandle(() => {
    const dt = new DataTransfer()
    dt.items.add(
      new File(['文件二'], '接口测试用例.xlsx', {
        type: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
      }),
    )
    return dt
  })
  await input.dispatchEvent('dragover', { dataTransfer: transfer })
  await expect(form.locator('.ui-file-picker')).toHaveClass(/is-dragging/)
  await input.dispatchEvent('drop', { dataTransfer: transfer })
  await transfer.dispose()
  await expect(form.locator('.ui-file-row')).toHaveCount(2)
  await expect(drop).toContainText('或拖入此处')
  await expect(drop).toHaveCSS('box-shadow', 'none')
  expect(await drop.boundingBox()).toEqual(initial)
  expect(await file.boundingBox()).toEqual(fileBounds)
  expect(
    await input.evaluate((e: HTMLInputElement) => Array.from(e.files!, (f) => f.name)),
  ).toEqual(['ETP48200-C5B6 嵌入式电源 用户手册.pdf', '接口测试用例.xlsx'])
  await form.screenshot({ path: testInfo.outputPath('upload-two.png'), animations: 'disabled' })
  await form.getByRole('button', { name: '移除 接口测试用例.xlsx' }).click()
  await expect(form.locator('.ui-file-row')).toHaveCount(1)
  expect(await drop.boundingBox()).toEqual(initial)
  expect(await file.boundingBox()).toEqual(fileBounds)
  await form.locator('.ui-file-control .help-tip').press('Tab')
  await expect(input).toBeFocused()
  await expect(drop).not.toHaveCSS('box-shadow', 'none')
  await page.keyboard.press('Tab')
  await expect(drop).toHaveCSS('box-shadow', 'none')
  await expect(file.getByRole('button')).toBeFocused()
  await page.keyboard.press('Enter')
  await expect(input).toBeFocused()
  await expect(form.locator('.ui-file-row')).toHaveCount(0)
  await expect(drop).toContainText('选择文件')
})

test('长选项和长文件名不挤占表单，底部的分页选项保持在视口内', async ({ page }, testInfo) => {
  await page.setViewportSize({ width: 1024, height: 768 })
  await page.goto('/')
  const form = page.locator('.ui-task-composer')
  const model = form.locator('select[name=model_id]')
  const longName = 'provider / api_openai/' + 'long-model-name-'.repeat(8) + 'preview'
  await model.evaluate((input: HTMLSelectElement, name: string) => {
    input.add(new Option(name, '199'), 0)
    for (let i = 0; i < 28; i++)
      input.add(new Option('备用服务 / model-' + (i + 1), String(i + 200)))
  }, longName)
  await model.selectOption('199')
  const selected = model.locator('selectedcontent')
  await expect(selected).toHaveText(longName)
  await expect(selected).toHaveCSS('text-overflow', 'ellipsis')
  expect(await form.evaluate((el: HTMLFormElement) => new FormData(el).get('model_id'))).toBe('199')
  const checkWidth = async () => {
    expect(
      await page.evaluate(
        () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
      ),
    ).toBeLessThanOrEqual(1)
  }
  await checkWidth()
  await model.click()
  const option = model.locator('option:checked')
  await expect(option).toBeInViewport({ ratio: 1 })
  expect(await option.evaluate((e) => e.scrollWidth - e.clientWidth)).toBeLessThanOrEqual(1)
  await page.screenshot({ animations: 'disabled', path: testInfo.outputPath('long-dropdown.png') })
  await page.keyboard.press('Escape')
  const filename = '设备测试说明书'.repeat(12) + '.xlsx'
  const input = form.locator('[type=file]')
  await input.setInputFiles(
    [filename, 'B.xlsx'].map((name) => ({
      name,
      mimeType: 'application/octet-stream',
      buffer: Buffer.alloc(8192),
    })),
  )
  const first = form.locator('.ui-file-name').first()
  await expect(first).toHaveText(filename)
  const stem = first.locator('.ui-file-stem')
  expect(await stem.evaluate((e) => e.scrollWidth > e.clientWidth)).toBe(true)
  expect(await first.evaluate((e) => e.scrollWidth - e.clientWidth)).toBeLessThanOrEqual(1)
  await form.screenshot({ animations: 'disabled', path: testInfo.outputPath('long-upload.png') })
  await checkWidth()
  await form.locator('.ui-file-row button').first().press('Enter')
  await expect(form.getByRole('button', { name: '移除 B.xlsx' })).toBeFocused()
  const size = page.locator('[data-page-size-select]')
  await size.scrollIntoViewIfNeeded()
  await size.click()
  await expect(size.locator('option').last()).toBeInViewport({ ratio: 1 })
  await page.screenshot({
    animations: 'disabled',
    path: testInfo.outputPath('bottom-selector.png'),
  })
  await page.keyboard.press('Escape')
  await checkWidth()
})

test('鼠标勾选后移开可恢复轮询，键盘焦点和展开的操作菜单暂缓刷新', async ({ page }) => {
  await page.clock.install()
  await page.goto('/')
  const toggle = page.getByRole('button', { name: '自动刷新', exact: true })
  await expect(toggle).toBeVisible()
  await expect(toggle).toBeEnabled()
  if ((await toggle.getAttribute('aria-pressed')) === 'true') await toggle.click()
  await page
    .locator('[data-refresh-region="stats"]')
    .evaluate((node) => node.setAttribute('data-refresh-active', '1'))
  await toggle.click()
  await expect(toggle).toHaveAttribute('aria-pressed', 'true')
  const row = page.locator('.task-table tbody tr').first()
  const checkbox = row.locator('[data-bulk-task]')
  const trigger = row.getByRole('button', { name: '更多操作' })
  const requests: string[] = []
  page.on('request', (request) => {
    if (request.url().includes('/task-statuses')) requests.push(request.url())
  })
  await trigger.click()
  await page.mouse.move(4, 4)
  await page.clock.fastForward(12000)
  await expect(trigger).toHaveAttribute('aria-expanded', 'true')
  expect(requests).toHaveLength(0)
  await page.keyboard.press('Escape')
  await expect(trigger).toBeFocused()
  await page.clock.fastForward(12000)
  expect(requests).toHaveLength(0)
  await checkbox.check()
  await expect(checkbox).toBeFocused()
  await page.mouse.move(4, 4)
  await page.clock.fastForward(12000)
  await expect.poll(() => requests.length).toBe(1)
  await expect(checkbox).toBeChecked()
})
