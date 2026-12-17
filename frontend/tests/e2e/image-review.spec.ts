import { expect, test } from '@playwright/test'

test('图片报告展示抽样范围，支持放大和切换原页', async ({ page }) => {
  const response = await page.request.post('/__frontend__/image-review-fixture')
  const { task_id: taskId } = await response.json()
  await page.goto(`/tasks/${taskId}`)
  await expect(page.locator('[data-image-review-root]')).toHaveAttribute(
    'data-component-ready',
    'true',
  )
  await page.getByText('图片检查范围', { exact: false }).first().click()
  await expect(page.getByText(/未生成截图的页码/)).toContainText('2–3')
  const button = page.getByRole('button', { name: '查看图片证据' })
  await button.click()
  const drawer = page.getByRole('dialog', { name: '图片核实' })
  const image = drawer.getByRole('img')
  await expect(image).toBeVisible()
  await drawer.getByRole('button', { name: '放大' }).click()
  await expect(drawer).toContainText('125%')
  const first = await image.getAttribute('src')
  await drawer.getByRole('button', { name: 'PDF 原页' }).click()
  await expect(image).toBeVisible()
  await expect(image).not.toHaveAttribute('src', first!)
  await expect
    .poll(() => image.evaluate((node: HTMLImageElement) => node.naturalWidth))
    .toBeGreaterThan(0)
  await expect(drawer).toContainText('100%')
  await page.keyboard.press('Escape')
  await expect(button).toBeFocused()
})
