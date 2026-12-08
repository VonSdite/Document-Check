import { request } from '@/api/client'
import { showToast } from '@/components/ui/toast'

let downloading = false

function selectedReports() {
  return [...document.querySelectorAll<HTMLInputElement>('[data-bulk-task]:checked')].filter(
    (input) => input.dataset.taskDownloadable === '1',
  )
}

export function updateBulkDownloadControls() {
  const button = document.querySelector<HTMLButtonElement>('[data-bulk-download-button]')
  if (!button) return
  const count = selectedReports().length
  button.disabled = downloading || count === 0
  button.setAttribute('aria-busy', String(downloading))
  const label = button.querySelector('[data-bulk-download-label]')
  const badge = button.querySelector('[data-bulk-download-count]')
  if (label) label.textContent = downloading ? '正在打包…' : '批量下载'
  if (badge) badge.textContent = count ? ` (${count})` : ''
}

document.addEventListener('submit', async (event) => {
  const form = event.target
  if (!(form instanceof HTMLFormElement) || !form.matches('[data-bulk-download-form]')) return
  event.preventDefault()
  if (downloading) return
  const selected = selectedReports()
  if (!selected.length) return
  const body = new FormData()
  selected.forEach((input) => body.append('task_ids', input.value))
  const controller = new AbortController()
  const abort = () => controller.abort()
  window.addEventListener('pagehide', abort, { once: true })
  downloading = true
  updateBulkDownloadControls()
  try {
    const response = await request(form.action, { method: 'POST', body, signal: controller.signal })
    if (!response.ok) {
      const data = await response.json().catch(() => ({}))
      throw new Error(data.error || '报告下载失败，请刷新列表后重试。')
    }
    if (!response.headers.get('Content-Type')?.includes('application/zip')) {
      throw new Error('报告下载失败，请刷新列表或重新登录后重试。')
    }
    const url = URL.createObjectURL(await response.blob())
    const link = document.createElement('a')
    link.href = url
    link.download = '检查报告.zip'
    document.body.append(link)
    link.click()
    link.remove()
    window.setTimeout(() => URL.revokeObjectURL(url), 60_000)
    const count = Number(response.headers.get('X-Report-Count')) || selected.length
    const skipped = Number(response.headers.get('X-Skipped-Count')) || 0
    showToast(
      `已下载 ${count} 份检查报告。${skipped ? `另有 ${skipped} 个任务暂无可下载报告。` : ''}`,
    )
  } catch (error) {
    if (!controller.signal.aborted) {
      showToast(error instanceof Error ? error.message : '报告下载失败，请稍后重试。', 'error')
    }
  } finally {
    window.removeEventListener('pagehide', abort)
    downloading = false
    updateBulkDownloadControls()
  }
})
