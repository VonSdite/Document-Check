import { request } from '@/api/client'
import { showToast } from '@/components/ui/toast'

const rowSelector = '[data-check-item-row]'
const tableSelector = '[data-check-item-table]'

export function checkItemDetailFor(row: Element) {
  const next = row.nextElementSibling
  return next instanceof HTMLTableRowElement && next.matches('[data-check-item-detail]')
    ? next
    : null
}

function rowsOf(table: Element) {
  return Array.from(table.querySelectorAll<HTMLTableRowElement>(rowSelector))
}

export function updateMoveButtons(table: HTMLElement) {
  const busy = table.dataset.reordering === 'true'
  const rows = rowsOf(table)
  rows.forEach((row, index) => {
    checkItemDetailFor(row)
      ?.querySelectorAll<HTMLButtonElement>('[data-check-move]')
      .forEach((button) => {
        const next = index + Number(button.dataset.checkMove)
        button.disabled = busy || next < 0 || next >= rows.length
      })
  })
}

function insertBefore(row: HTMLTableRowElement, reference: Element | null) {
  const detail = checkItemDetailFor(row)
  const body = row.parentElement
  if (!detail || !body) return
  const pair = document.createDocumentFragment()
  pair.append(row, detail)
  body.insertBefore(pair, reference)
}

async function move(row: HTMLTableRowElement, target: number, trigger?: HTMLElement) {
  const table = row.closest<HTMLElement>(tableSelector)
  if (
    !table ||
    table.dataset.reordering ||
    table.closest('[data-prompt-panel]')?.querySelector('form[aria-busy=true]')
  )
    return
  const previous = rowsOf(table)
  const origin = previous.indexOf(row)
  if (origin < 0 || target === origin || target < 0 || target >= previous.length) return
  const reference = previous[target + (target > origin ? 1 : 0)] || null
  insertBefore(row, reference)
  table.dataset.reordering = 'true'
  updateMoveButtons(table)
  const formData = new FormData()
  formData.set('action', 'reorder_check_items')
  formData.set('profile_id', table.dataset.checkProfile || 'default')
  formData.set('task_type', table.dataset.checkItemTaskType || 'document_check')
  previous.forEach((item) => formData.append('previous_ids', item.dataset.checkItemId!))
  rowsOf(table).forEach((item) => formData.append('item_ids', item.dataset.checkItemId!))
  try {
    const response = await request(window.location.href, {
      method: 'POST',
      body: formData,
      signal: AbortSignal.timeout(30_000),
    })
    if (response.status !== 204 || response.redirected) {
      const payload = await response.json().catch(() => null)
      throw new Error(payload?.error || '顺序未保存，请刷新后重试。')
    }
    showToast(`检查项已移至第 ${target + 1} 位。`)
  } catch (error) {
    insertBefore(row, previous[origin + 1] || null)
    showToast(error instanceof Error ? error.message : '排序保存失败，请稍后重试。', 'error')
  } finally {
    delete table.dataset.reordering
    updateMoveButtons(table)
    if (trigger && document.activeElement === document.body) {
      const focus = trigger.matches(':disabled')
        ? row.querySelector<HTMLButtonElement>('[data-check-item-toggle]')
        : trigger
      focus?.focus({ preventScroll: true })
    }
    if (trigger) row.scrollIntoView({ block: 'nearest' })
  }
}

let armed: HTMLTableRowElement | null = null
let dragged: HTMLTableRowElement | null = null

document.querySelectorAll<HTMLElement>(tableSelector).forEach(updateMoveButtons)
document.addEventListener('click', (event) => {
  if (!(event.target instanceof Element)) return
  const button = event.target.closest<HTMLButtonElement>('[data-check-move]')
  const row = button?.closest('[data-check-item-detail]')?.previousElementSibling
  const table = row?.closest(tableSelector)
  if (button && table && row instanceof HTMLTableRowElement) {
    void move(row, rowsOf(table).indexOf(row) + Number(button.dataset.checkMove), button)
  }
})
document.addEventListener('keydown', (event) => {
  if (
    !(event.target instanceof HTMLElement) ||
    !event.target.closest('[data-check-item-drag]') ||
    !event.altKey ||
    !['ArrowUp', 'ArrowDown'].includes(event.key)
  )
    return
  const row = event.target.closest<HTMLTableRowElement>(rowSelector)
  const table = row?.closest(tableSelector)
  if (!table || !row) return
  event.preventDefault()
  void move(row, rowsOf(table).indexOf(row) + (event.key === 'ArrowUp' ? -1 : 1), event.target)
})

document.addEventListener('pointerdown', (event) => {
  armed =
    event.target instanceof Element
      ? event.target.closest('[data-check-item-drag]')?.closest<HTMLTableRowElement>(rowSelector) ||
        null
      : null
})
document.addEventListener('pointerup', () => {
  armed = null
})
document.addEventListener('dragstart', (event) => {
  const row =
    event.target instanceof Element ? event.target.closest<HTMLTableRowElement>(rowSelector) : null
  if (!row) return
  if (row !== armed || !event.dataTransfer || row.closest('[data-reordering]')) {
    event.preventDefault()
    return
  }
  dragged = row
  row.classList.add('is-dragging')
  event.dataTransfer.effectAllowed = 'move'
  event.dataTransfer.setData('text/plain', row.dataset.checkItemId!)
})
function dropTarget(event: DragEvent) {
  const row =
    event.target instanceof Element ? event.target.closest<HTMLTableRowElement>(rowSelector) : null
  return row && dragged && row !== dragged && row.parentElement === dragged.parentElement
    ? row
    : null
}
document.addEventListener('dragover', (event) => {
  if (!dropTarget(event) || !event.dataTransfer) return
  event.preventDefault()
  event.dataTransfer.dropEffect = 'move'
})
document.addEventListener('drop', (event) => {
  const target = dropTarget(event)
  const table = target?.closest(tableSelector)
  if (!target || !table || !dragged) return
  event.preventDefault()
  const rows = rowsOf(table)
  const rect = target.getBoundingClientRect()
  const below = event.clientY > rect.top + rect.height / 2
  const insertion = rows.indexOf(target) + Number(below)
  void move(dragged, insertion - Number(rows.indexOf(dragged) < insertion))
})
document.addEventListener('dragend', () => {
  dragged?.classList.remove('is-dragging')
  dragged = null
  armed = null
})
