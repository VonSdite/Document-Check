import { computed, onBeforeUnmount, ref, watchEffect } from 'vue'

const COLLAPSED_KEY = 'document-check:sidebar-collapsed'
const WIDTH_KEY = 'document-check:sidebar-width'
const DEFAULT_WIDTH = 212
const MIN_WIDTH = 180
const MAX_WIDTH = 360
const ICON_WIDTH = 72
const COLLAPSE_AT = 144

function availableWidth() {
  // 保留任务列表的最小桌面工作区，窗口恢复后复用偏好宽度。
  return Math.max(DEFAULT_WIDTH, Math.min(MAX_WIDTH, document.documentElement.clientWidth - 800))
}

export function useSidebar() {
  const collapsed = ref(false)
  const preferred = ref(DEFAULT_WIDTH)
  const maximum = ref(availableWidth())
  const width = computed(() =>
    collapsed.value ? ICON_WIDTH : Math.min(preferred.value, maximum.value),
  )
  const root = document.documentElement
  let drag:
    | {
        id: number
        startX: number
        startWidth: number
        previous: number
        collapsed: boolean
        handle: HTMLElement
      }
    | undefined

  try {
    collapsed.value = localStorage.getItem(COLLAPSED_KEY) === '1'
    const saved = Number(localStorage.getItem(WIDTH_KEY))
    if (Number.isInteger(saved) && saved >= MIN_WIDTH && saved <= MAX_WIDTH) preferred.value = saved
  } catch {
    // 存储不可用时使用当前页面的布局。
  }

  function persist() {
    try {
      localStorage.setItem(COLLAPSED_KEY, collapsed.value ? '1' : '0')
      localStorage.setItem(WIDTH_KEY, String(preferred.value))
    } catch {
      // 当前页面仍可调整宽度。
    }
  }

  function toggle() {
    collapsed.value = !collapsed.value
    persist()
  }

  function reset() {
    preferred.value = DEFAULT_WIDTH
    collapsed.value = false
    persist()
  }

  function begin(event: PointerEvent) {
    if (event.button !== 0 || !event.isPrimary || drag) return
    const handle = event.currentTarget as HTMLElement
    event.preventDefault()
    handle.focus({ preventScroll: true })
    handle.setPointerCapture(event.pointerId)
    drag = {
      id: event.pointerId,
      startX: event.clientX,
      startWidth: width.value,
      previous: preferred.value,
      collapsed: collapsed.value,
      handle,
    }
    root.classList.add('sidebar-resizing')
  }

  function move(event: PointerEvent) {
    if (!drag || event.pointerId !== drag.id) return
    const next = Math.round(drag.startWidth + event.clientX - drag.startX)
    if (next === drag.startWidth) {
      collapsed.value = drag.collapsed
      preferred.value = drag.previous
      return
    }
    collapsed.value = next < COLLAPSE_AT
    preferred.value = collapsed.value
      ? drag.previous
      : Math.max(MIN_WIDTH, Math.min(maximum.value, next))
  }

  function finish(cancel = false) {
    if (!drag) return
    const last = drag
    drag = undefined
    root.classList.remove('sidebar-resizing')
    if (last.handle.hasPointerCapture(last.id)) last.handle.releasePointerCapture(last.id)
    if (cancel) {
      collapsed.value = last.collapsed
      preferred.value = last.previous
    } else if (last.collapsed !== collapsed.value || last.previous !== preferred.value) persist()
  }

  function end(event: PointerEvent) {
    if (drag?.id !== event.pointerId) return
    if (event.type === 'pointerup') move(event)
    finish(event.type !== 'pointerup')
  }

  function keydown(event: KeyboardEvent) {
    if (drag) {
      if (event.key === 'Escape') finish(true)
      return
    }
    const step = event.shiftKey ? 32 : 12
    switch (event.key) {
      case 'Enter':
        collapsed.value = !collapsed.value
        break
      case 'Home':
        collapsed.value = true
        break
      case 'End':
        preferred.value = maximum.value
        collapsed.value = false
        break
      case 'ArrowLeft':
        if (width.value <= MIN_WIDTH) collapsed.value = true
        else preferred.value = Math.max(MIN_WIDTH, width.value - step)
        break
      case 'ArrowRight':
        if (collapsed.value) collapsed.value = false
        else if (width.value < maximum.value)
          preferred.value = Math.min(maximum.value, width.value + step)
        break
      default:
        return
    }
    event.preventDefault()
    persist()
  }

  function cancel() {
    finish(true)
  }

  function resize() {
    maximum.value = availableWidth()
  }
  window.addEventListener('resize', resize)
  window.addEventListener('blur', cancel)
  watchEffect(() => {
    root.dataset.sidebar = collapsed.value ? 'collapsed' : 'expanded'
    root.style.setProperty('--app-sidebar-width', `${width.value}px`)
  })
  onBeforeUnmount(() => {
    finish(true)
    window.removeEventListener('resize', resize)
    window.removeEventListener('blur', cancel)
    root.style.removeProperty('--app-sidebar-width')
    delete root.dataset.sidebar
  })

  return {
    collapsed,
    width,
    maximum,
    iconWidth: ICON_WIDTH,
    toggle,
    reset,
    begin,
    move,
    end,
    keydown,
  }
}
