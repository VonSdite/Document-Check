import { expect, test } from '@playwright/test'

test('五类检查显示对应操作指南，关闭后保留草稿和焦点', async ({ page }, testInfo) => {
  await page.setViewportSize({ width: 1440, height: 1000 })
  for (const [route, heading, field, topic, filenames] of [
    ['/', '单文档检查', '检查轮数', 'document_check', ['产品安装手册.pdf']],
    [
      '/consistency',
      '多文档对照',
      '素材文档',
      'consistency_check',
      ['产品规格书.pdf', '安装手册.docx'],
    ],
    [
      '/language-consistency',
      '跨语种检查',
      '文档B',
      'language_consistency_check',
      ['用户指南（中文）.docx', 'User Guide.docx'],
    ],
    ['/images', '图片检查', '多模态模型', 'image_check', ['设备接线示意图.pdf']],
    ['/videos', '视频检查', '采样帧', 'video_check', ['设备安装操作.mp4']],
  ] as const) {
    await page.goto(route)
    await page.locator('[data-guide-root][data-component-ready]').waitFor({ state: 'attached' })
    const trigger = page.getByRole('button', { name: '如何使用？' })
    await expect(trigger).toBeVisible()
    const composer = page.locator('.ui-task-composer')
    const fields = composer.locator('input[type=file]')
    await expect(fields).toHaveCount(filenames.length)
    for (const [index, name] of filenames.entries()) {
      await fields.nth(index).setInputFiles({
        name,
        mimeType: 'application/octet-stream',
        buffer: Buffer.alloc(1024 * (280 + index * 32)),
      })
      await expect(composer.locator('.ui-file-list').nth(index)).toContainText(name)
    }
    if (route === '/') await page.locator('[name=check_rounds]').selectOption('1')
    await page.mouse.move(0, 0)
    await composer.screenshot({ path: testInfo.outputPath(topic + '.png'), animations: 'disabled' })
    await trigger.click()
    const drawer = page.getByRole('dialog', { name: '使用指南' })
    await expect(drawer.getByRole('heading', { name: heading, exact: true })).toBeVisible()
    await expect(drawer).toContainText(field)
    await drawer.locator('img').scrollIntoViewIfNeeded()
    await drawer.locator('img').evaluate((img: HTMLImageElement) => img.decode())
    if (route === '/') {
      await drawer.screenshot({ path: testInfo.outputPath('guide-drawer.png') })
    }
    await page.keyboard.press('Escape')
    await expect(trigger).toBeFocused()
    for (const [index, name] of filenames.entries()) {
      await expect(composer.locator('.ui-file-list').nth(index)).toContainText(name)
    }
    if (route === '/') await expect(page.locator('[name=check_rounds]')).toHaveValue('1')
  }
})

test('桌面导航打开使用指南，指南目录按权限显示', async ({ page }, testInfo) => {
  await page.setViewportSize({ width: 1440, height: 1000 })
  await page.goto('/__frontend__/user')
  await page.locator('.app-nav').getByRole('link', { name: '使用指南' }).click()
  const index = page.getByRole('navigation', { name: '指南目录' })
  await expect(index).not.toContainText('系统设置与用户授权')
  await expect(page.locator('article h2')).toHaveText('快速上手')
  await page.locator('article img').evaluate((img: HTMLImageElement) => img.decode())
  await page.screenshot({ path: testInfo.outputPath('guide-desktop.png'), fullPage: true })
  await page.setViewportSize({ width: 2560, height: 900 })
  const reading = page.locator('.guide-reading')
  const example = reading.locator('figure')
  const copy = reading.locator('.guide-copy')
  const box = (await reading.boundingBox())!
  expect(box.x + box.width).toBeGreaterThan(2500)
  expect((await example.boundingBox())!.x).toBeGreaterThan(
    (await copy.boundingBox())!.x + (await copy.boundingBox())!.width,
  )
  await page.screenshot({ path: testInfo.outputPath('guide-wide.png') })
  await index.getByRole('link', { name: '常见问题' }).click()
  await expect(reading.locator('section')).toHaveCount(6)
  await page.screenshot({ path: testInfo.outputPath('guide-faq.png') })
  await index.getByRole('link', { name: '多文档对照' }).click()
  await expect(page.getByRole('link', { name: '前往多文档对照' })).toHaveAttribute(
    'href',
    '/consistency',
  )
  await page.goto('/__frontend__/admin')
  await page.setViewportSize({ width: 1280, height: 800 })
  await page.getByRole('button', { name: '切换主题' }).click()
  await page.getByRole('link', { name: '使用指南' }).click()
  await expect(index).toContainText('系统设置与用户授权')
  await expect(page.locator('.app-nav a[aria-current=page]')).toHaveText('使用指南')
  await index.getByRole('link', { name: '图片检查' }).click()
  await expect(page.getByRole('link', { name: '前往图片检查' })).toHaveAttribute(
    'href',
    '/admin/images',
  )
  await expect
    .poll(() => page.evaluate(() => document.documentElement.scrollWidth))
    .toBeLessThanOrEqual(1280)
  await page.screenshot({ path: testInfo.outputPath('guide-1280.png'), fullPage: true })
})

test('检查报告的帮助加载失败后可重试，关闭指南后可以返回报告', async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 800 })
  try {
    const fixture = await page.request.post('/__frontend__/source-review-fixture')
    const { task_id: taskId } = await fixture.json()
    await page.goto(`/tasks/${taskId}`)
    await page.locator('[data-guide-root][data-component-ready]').waitFor({ state: 'attached' })
    await page.route('**/guide?topic=report&fragment=1', (route) => route.abort(), { times: 1 })
    await page.getByRole('button', { name: '如何看懂报告？' }).click()
    const drawer = page.getByRole('dialog', { name: '使用指南' })
    await expect(drawer.getByRole('alert')).toBeVisible()
    await drawer.getByRole('button', { name: '重新加载' }).click()
    await expect(drawer).toContainText('查看原文')
    await expect(drawer.getByRole('link', { name: /查看完整指南/ })).toHaveAttribute(
      'href',
      '/guide?topic=report',
    )
    expect(await drawer.evaluate((el) => el.scrollWidth)).toBeLessThanOrEqual(1280)
    await drawer.getByRole('button', { name: '返回操作' }).click()
    await expect(drawer).not.toBeVisible()
    await expect(page.locator('[data-source-review]')).toHaveCount(4)
  } finally {
    await page.request.delete('/__frontend__/source-review-fixture')
  }
})
