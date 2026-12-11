import { afterEach, expect, it, vi } from 'vitest'
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import SourceReview from '@/features/reports/SourceReview.vue'
import { request } from '@/api/client'

vi.mock('@/api/client', () => ({ request: vi.fn() }))
HTMLDialogElement.prototype.showModal = function () {
  this.open = true
}
HTMLDialogElement.prototype.close = function () {
  this.open = false
}
enableAutoUnmount(afterEach)
afterEach(() => {
  document.body.innerHTML = ''
  vi.resetAllMocks()
})

function source(status = 'matched') {
  return {
    status,
    message: '核实上下文',
    filename: '配置手册.pdf',
    location: '配置说明',
    excerpt: '<img src=x onerror=alert(1)>',
    file_type: 'pdf',
    download_url: '/tasks/1/document',
    original_available: true,
    matches: [
      {
        line: 1,
        pages: [1],
        before: '前文',
        highlight: '<img src=x onerror=alert(1)>',
        after: '后文',
        page_previews: [{ page: 1, url: '/tasks/1/source-pages/1' }],
      },
    ],
  }
}

function response(data: unknown) {
  return new Response(JSON.stringify(data), { headers: { 'Content-Type': 'application/json' } })
}

function setup() {
  const root = document.createElement('div')
  root.dataset.taskDetail = ''
  root.innerHTML =
    '<button data-source-review data-source-result-code="consistency" data-source-item-id="item-a">查看原文</button>'
  document.body.append(root)
  const wrapper = mount(SourceReview, {
    attachTo: document.body,
    props: { endpoint: '/tasks/1/source-review' },
  })
  return { wrapper, button: root.querySelector('button')! }
}

it('用户文档作为文本高亮，PDF 原页按点击读取', async () => {
  vi.mocked(request).mockResolvedValue(response(source()))
  const { wrapper, button } = setup()
  button.click()
  await flushPromises()
  expect(wrapper.get('mark').text()).toBe('<img src=x onerror=alert(1)>')
  expect(wrapper.find('img').exists()).toBe(false)
  expect(request).toHaveBeenCalledTimes(1)
  expect(new URL(String(vi.mocked(request).mock.calls[0][0])).searchParams.get('item_id')).toBe(
    'item-a',
  )
})

it('重复位置和部分摘录均要求选择候选', async () => {
  const data = source('multiple')
  data.matches.push({ ...data.matches[0]!, line: 9, pages: [2], page_previews: [] })
  vi.mocked(request).mockResolvedValue(response(data))
  const { wrapper, button } = setup()
  button.click()
  await flushPromises()
  expect(wrapper.find('mark').exists()).toBe(false)
  expect(wrapper.findAll('.source-review-candidate')).toHaveLength(2)
  await wrapper.findAll('.source-review-candidate')[1]!.trigger('click')
  expect(wrapper.get('.source-review-context').text()).toContain('PDF 第 2 页')
})

it('关闭时取消读取并丢弃晚到响应，重新打开只显示新请求', async () => {
  let finish: (response: Response) => void = () => {}
  vi.mocked(request).mockImplementationOnce(
    () =>
      new Promise((resolve) => {
        finish = resolve
      }),
  )
  const { wrapper, button } = setup()
  button.click()
  await flushPromises()
  const signal = vi.mocked(request).mock.calls[0][1]!.signal!
  await wrapper.get('button[aria-label="关闭"]').trigger('click')
  expect(signal.aborted).toBe(true)
  vi.mocked(request).mockResolvedValueOnce(response({ ...source(), filename: '新的文档.pdf' }))
  button.click()
  await flushPromises()
  finish(response(source()))
  await flushPromises()
  expect(wrapper.text()).toContain('新的文档.pdf')
  expect(wrapper.text()).not.toContain('配置手册.pdf')
})

it('切换候选时取消 PDF 请求，晚到图片不会覆盖当前候选', async () => {
  const data = source('multiple')
  data.matches.push({ ...data.matches[0]!, line: 9, pages: [2], page_previews: [] })
  vi.mocked(request).mockResolvedValueOnce(response(data))
  const { wrapper, button } = setup()
  button.click()
  await flushPromises()
  await wrapper.findAll('.source-review-candidate')[0]!.trigger('click')
  let finish: (response: Response) => void = () => {}
  vi.mocked(request).mockImplementationOnce(
    () =>
      new Promise((resolve) => {
        finish = resolve
      }),
  )
  await wrapper
    .findAll('button')
    .find((item) => item.text().includes('查看 PDF'))!
    .trigger('click')
  const signal = vi.mocked(request).mock.calls[1][1]!.signal!
  await wrapper.findAll('.source-review-candidate')[1]!.trigger('click')
  expect(signal.aborted).toBe(true)
  finish(new Response('png', { headers: { 'Content-Type': 'image/png' } }))
  await flushPromises()
  expect(wrapper.find('img').exists()).toBe(false)
  expect(wrapper.get('.source-review-context').text()).toContain('PDF 第 2 页')
})
