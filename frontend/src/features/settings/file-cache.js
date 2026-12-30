import { showToast } from '@/components/ui/toast'
import { showConfirmPopover } from '@/components/ui/confirmation'
import { openModal } from '@/components/ui/modal'
import { formatStorageSize } from '@/features/shared/format'
import { request, postJson } from '@/api/client'
import { CacheList } from './file-cache-list'

const taskCacheRoot = document.querySelector('[data-task-cache]')
const taskCacheRefreshIntervalMs = 60_000
const modal = document.getElementById('task-cache-modal')
const list = new CacheList()
let loading
let cleaning = false
let retryTimer

function updateTaskCacheSortHeadings() {
  document.querySelectorAll('[data-task-cache-sort-heading]').forEach((heading) => {
    const active = heading.dataset.taskCacheSortHeading === list.field
    heading.setAttribute(
      'aria-sort',
      active ? (list.direction === 'asc' ? 'ascending' : 'descending') : 'none',
    )
    const icon = heading.querySelector('button span')
    if (icon) {
      icon.textContent = active ? (list.direction === 'asc' ? '↑' : '↓') : ''
    }
  })
}

function updateTaskCacheSelection() {
  const toggle = document.querySelector('[data-task-cache-toggle]')
  const cleanupButton = document.querySelector('[data-task-cache-cleanup]')
  const selection = document.querySelector('[data-task-cache-selection]')
  const count = list.selectedCount
  if (toggle) {
    toggle.disabled = !list.count || cleaning
    toggle.checked = list.count > 0 && count === list.count
    toggle.indeterminate = count > 0 && count < list.count
  }
  if (cleanupButton) cleanupButton.disabled = count === 0 || cleaning
  if (selection) {
    selection.textContent = count
      ? `已选择 ${count} 个任务，共 ${formatStorageSize(list.selectedBytes)}`
      : '未选择任务'
  }
}

function renderTaskCacheItems(resetScroll = false) {
  if (!modal?.open) return
  const rows = document.querySelector('[data-task-cache-rows]')
  const tableWrap = document.querySelector('[data-task-cache-table-wrap]')
  const empty = document.querySelector('[data-task-cache-empty]')
  const summary = document.querySelector('[data-task-cache-dialog-summary]')
  const fragment = document.createDocumentFragment()
  list.visible.forEach((item) => {
    const row = document.createElement('tr')

    const selectCell = document.createElement('td')
    const checkbox = document.createElement('input')
    checkbox.type = 'checkbox'
    checkbox.dataset.taskCacheItem = String(item.id)
    checkbox.checked = list.has(item.id)
    checkbox.disabled = cleaning
    checkbox.addEventListener('change', () => {
      list.select(item, checkbox.checked)
      updateTaskCacheSelection()
    })
    checkbox.setAttribute('aria-label', `选择清理任务：${item.title || `任务 #${item.id}`}`)
    selectCell.appendChild(checkbox)

    const titleCell = document.createElement('td')
    const link = document.createElement('a')
    link.className = 'strong-link task-cache-item-title'
    link.href = item.report_url
    link.target = '_blank'
    link.rel = 'noopener'
    link.title = '查看报告'
    link.textContent = item.title || `任务 #${item.id}`
    const meta = document.createElement('div')
    meta.className = 'task-cache-item-meta'
    meta.textContent = `${item.task_type_label || '任务'} · 任务 #${item.id}`
    titleCell.append(link, meta)

    const timeCell = document.createElement('td')
    timeCell.dataset.label = '结束时间'
    timeCell.textContent = item.finished_at || '-'

    const sizeCell = document.createElement('td')
    sizeCell.className = 'task-cache-size'
    sizeCell.dataset.label = '大小'
    sizeCell.textContent = formatStorageSize(item.size_bytes)

    const countCell = document.createElement('td')
    countCell.className = 'task-cache-count'
    countCell.dataset.label = '文件数'
    countCell.textContent = String(item.file_count || 0)

    row.append(selectCell, titleCell, timeCell, sizeCell, countCell)
    fragment.appendChild(row)
  })
  rows.replaceChildren(fragment)
  if (resetScroll) tableWrap.scrollTop = 0
  tableWrap.hidden = !list.count
  empty.hidden = Boolean(list.count)
  summary.textContent = list.count
    ? `共 ${list.count} 个任务，${formatStorageSize(list.totalBytes)} 可清理。${list.pages > 1 ? '全选包含所有页。' : ''}`
    : '当前没有仍占用任务文件的已结束任务。'
  const pager = modal.querySelector('[data-cache-pager]')
  pager.hidden = list.pages === 1
  pager.querySelector('[data-cache-page]').textContent = `第 ${list.page} / ${list.pages} 页`
  pager.querySelector('[data-cache-prev]').disabled = list.page <= 1
  pager.querySelector('[data-cache-next]').disabled = list.page >= list.pages
  updateTaskCacheSortHeadings()
  updateTaskCacheSelection()
}

function updateTaskCacheSummary(data) {
  if (!taskCacheRoot) {
    return
  }
  const total = taskCacheRoot.querySelector('[data-task-cache-total]')
  const uploads = taskCacheRoot.querySelector('[data-task-cache-uploads]')
  const generated = taskCacheRoot.querySelector('[data-task-cache-generated]')
  const cleanable = taskCacheRoot.querySelector('[data-task-cache-cleanable]')
  const openButton = taskCacheRoot.querySelector('[data-task-cache-open]')
  const actionStatus = taskCacheRoot.querySelector('[data-task-cache-action-status]')
  const cleanableCount = Number(data.cleanable_count || 0)
  if (total) {
    total.textContent = formatStorageSize(data.total_size_bytes)
  }
  if (uploads) {
    uploads.textContent = formatStorageSize(data.upload_size_bytes)
  }
  if (generated) {
    generated.textContent = formatStorageSize(data.generated_size_bytes)
  }
  if (cleanable) {
    cleanable.textContent = `可清理 ${formatStorageSize(data.cleanable_size_bytes)}`
  }
  if (openButton instanceof HTMLButtonElement) {
    openButton.hidden = cleanableCount === 0
    openButton.textContent =
      cleanableCount === 1 ? '查看 1 个可清理任务' : `查看 ${cleanableCount} 个可清理任务`
  }
  if (actionStatus) {
    actionStatus.hidden = cleanableCount > 0
    actionStatus.textContent = '暂无可清理文件'
  }
}

async function loadTaskFileCache(force = false) {
  if (!taskCacheRoot || cleaning || document.visibilityState === 'hidden') return
  if (loading && !force) return
  clearTimeout(retryTimer)
  loading?.abort()
  const controller = new AbortController()
  loading = controller
  const details = modal.open
  const summary = modal.querySelector('[data-task-cache-dialog-summary]')
  const url = new URL(taskCacheRoot.dataset.taskCacheUrl, window.location.href)
  url.searchParams.set('background', '1')
  if (!details) url.searchParams.set('summary', '1')
  try {
    const response = await request(url, {
      signal: AbortSignal.any([controller.signal, AbortSignal.timeout(20_000)]),
      headers: { Accept: 'application/json' },
    })
    const data = await response.json()
    if (controller.signal.aborted) return
    if (!response.ok || response.redirected) throw new Error(data.error || '缓存统计失败。')
    if (data.ready === false) {
      if (details) summary.textContent = '正在后台统计任务文件，稍后自动刷新…'
      retryTimer = window.setTimeout(() => loadTaskFileCache(), 1000)
      return
    }
    if (details && modal.open) {
      if (!Array.isArray(data.items)) throw new Error('缓存明细格式错误。')
      list.replace(data.items)
      renderTaskCacheItems()
    }
    updateTaskCacheSummary(data)
  } catch (error) {
    if (controller.signal.aborted) return
    const message = error instanceof Error ? error.message : '缓存统计失败。'
    taskCacheRoot.querySelector('[data-task-cache-total]').textContent = '统计失败'
    if (details) summary.textContent = message
  } finally {
    if (loading === controller) loading = undefined
  }
}

async function cleanup(taskIds) {
  if (cleaning || !taskIds.length) return
  const button = modal.querySelector('[data-task-cache-cleanup]')
  const label = button.textContent
  cleaning = true
  loading?.abort()
  clearTimeout(retryTimer)
  button.textContent = '清理中…'
  renderTaskCacheItems()
  try {
    const data = await postJson(
      taskCacheRoot.dataset.taskCacheCleanupUrl,
      { task_ids: taskIds },
      AbortSignal.timeout(180_000),
    )
    const cleaned = data.cleaned_ids || []
    if (cleaned.length) {
      showToast(
        `已清理 ${cleaned.length} 个任务，释放 ${formatStorageSize(data.freed_size_bytes)}。`,
      )
      list.remove(cleaned)
    }
    if (data.failed?.length) {
      showToast(`${data.failed.length} 个任务清理失败：${data.failed[0].error}`, 'error')
    }
    if (data.skipped_ids?.length) {
      showToast(`已跳过 ${data.skipped_ids.length} 个状态变化或正在使用的任务。`, 'error')
    }
  } catch (error) {
    showToast(error instanceof Error ? error.message : '清理失败，请稍后重试。', 'error')
  } finally {
    cleaning = false
    button.textContent = label
    renderTaskCacheItems()
    loadTaskFileCache(true)
  }
}

if (taskCacheRoot && modal) {
  taskCacheRoot.querySelector('[data-task-cache-open]').addEventListener('click', () => {
    openModal(modal.id)
    if (list.count) renderTaskCacheItems()
    loadTaskFileCache(true)
  })
  modal.addEventListener('close', () => {
    if (modal.open) return
    loading?.abort()
    clearTimeout(retryTimer)
    list.replace([])
    modal.querySelector('[data-task-cache-rows]').replaceChildren()
    modal.querySelector('[data-task-cache-table-wrap]').hidden = true
    modal.querySelector('[data-cache-pager]').hidden = true
    modal.querySelector('[data-task-cache-empty]').hidden = true
    modal.querySelector('[data-task-cache-dialog-summary]').textContent = '正在统计可清理内容…'
    updateTaskCacheSelection()
  })
  modal.addEventListener('click', (event) => {
    const sort = event.target.closest('[data-task-cache-sort]')
    if (sort) {
      list.sortBy(sort.dataset.taskCacheSort)
    } else if (event.target.closest('[data-cache-prev]')) {
      list.page = Math.max(list.page - 1, 1)
    } else if (event.target.closest('[data-cache-next]')) {
      list.page = Math.min(list.page + 1, list.pages)
    } else return
    renderTaskCacheItems(true)
  })
  modal.querySelector('[data-task-cache-toggle]').addEventListener('change', (event) => {
    list.selectAll(event.target.checked)
    renderTaskCacheItems()
  })
  const button = modal.querySelector('[data-task-cache-cleanup]')
  button.addEventListener('click', () => {
    if (cleaning || !list.selectedCount) return
    const taskIds = list.selectedIds
    showConfirmPopover(
      button,
      `确认清理选中的 ${taskIds.length} 个任务文件，共 ${formatStorageSize(list.selectedBytes)}？任务历史和报告继续保留。`,
      () => cleanup(taskIds),
    )
  })
  loadTaskFileCache()
  window.setInterval(() => loadTaskFileCache(), taskCacheRefreshIntervalMs)
  document.addEventListener('visibilitychange', () => loadTaskFileCache())
}
