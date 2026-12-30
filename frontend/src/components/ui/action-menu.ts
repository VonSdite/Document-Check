/** 列表刷新复用外层容器，菜单跟随当前行的触发按钮。 */
export function setupActionMenus(root: HTMLElement) {
  const openMenu = () => root.querySelector<HTMLElement>('.action-menu:popover-open')
  const triggerOf = (menu: HTMLElement) => menu.previousElementSibling as HTMLButtonElement
  const itemsOf = (menu: HTMLElement) =>
    Array.from(menu.querySelectorAll<HTMLElement>('[role="menuitem"]:not(:disabled)'))

  function show(menu: HTMLElement) {
    const trigger = triggerOf(menu)
    trigger.focus({ preventScroll: true })
    menu.showPopover()
    const rect = trigger.getBoundingClientRect()
    const above = rect.bottom + menu.offsetHeight + 16 > window.innerHeight
    menu.style.left = `${Math.max(12, rect.right - menu.offsetWidth)}px`
    menu.style.top = `${Math.max(12, above ? rect.top - menu.offsetHeight - 6 : rect.bottom + 6)}px`
  }

  root.addEventListener(
    'beforetoggle',
    (event) => {
      const menu = event.target
      if (!(menu instanceof HTMLElement) || !menu.matches('.action-menu')) return
      triggerOf(menu).setAttribute('aria-expanded', String(event.newState === 'open'))
    },
    true,
  )

  root.addEventListener('click', (event) => {
    if (!(event.target instanceof Element)) return
    const trigger = event.target.closest<HTMLButtonElement>('[aria-haspopup="menu"]')
    const menu = trigger?.popoverTargetElement
    if (menu instanceof HTMLElement && menu.matches('.action-menu')) {
      event.preventDefault()
      if (menu === openMenu()) return menu.hidePopover()
      show(menu)
      if (event.detail === 0) itemsOf(menu)[0]?.focus({ preventScroll: true })
    } else if (event.target.closest('.action-menu a')) {
      openMenu()?.hidePopover()
    }
  })

  root.addEventListener('keydown', (event) => {
    if (!(event.target instanceof HTMLElement)) return
    const trigger = event.target.closest<HTMLButtonElement>('[aria-haspopup="menu"]')
    const menu = trigger?.popoverTargetElement || event.target.closest('.action-menu')
    if (!(menu instanceof HTMLElement) || !menu.matches('.action-menu')) return
    const open = menu === openMenu()
    if (open && (event.key === 'Escape' || event.key === 'Tab')) {
      if (event.key === 'Escape') event.preventDefault()
      menu.hidePopover()
      triggerOf(menu).focus({ preventScroll: true })
      return
    }
    if (!['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(event.key)) return
    if (!open && !event.key.startsWith('Arrow')) return
    event.preventDefault()
    if (!open) show(menu)
    const items = itemsOf(menu)
    const current = items.indexOf(event.target)
    const last = items.length - 1
    let index = 0
    if (event.key === 'End') index = last
    if (event.key === 'ArrowDown') index = current >= last ? 0 : current + 1
    if (event.key === 'ArrowUp') index = current <= 0 ? last : current - 1
    items[index]?.focus({ preventScroll: true })
  })

  const close = () => openMenu()?.hidePopover()
  window.addEventListener('resize', close)
  window.addEventListener('scroll', close, true)
}
