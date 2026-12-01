const filterParam = 'report_acceptance'
const root = document.querySelector<HTMLElement>('[data-task-detail]')

function currentFilter() {
  const value = new URL(window.location.href).searchParams.get(filterParam) || 'all'
  return ['pending', 'accepted', 'rejected'].includes(value) ? value : 'all'
}

function setFilter(value: string) {
  const url = new URL(window.location.href)
  if (value === 'all') url.searchParams.delete(filterParam)
  else url.searchParams.set(filterParam, value)
  window.history.replaceState(window.history.state, '', url)
  applyReportFilters()
}

export function applyReportFilters() {
  if (!root) return
  const filter = currentFilter()
  const control = root.querySelector<HTMLSelectElement>('[data-report-acceptance-filter]')
  if (!control) return
  control.value = filter
  let total = 0
  let visible = 0
  root.querySelectorAll<HTMLElement>('[data-detail-result]').forEach((result) => {
    const items = result.querySelectorAll<HTMLElement>('[data-report-item]')
    let matches = 0
    items.forEach((item) => {
      item.hidden = filter !== 'all' && item.dataset.acceptanceStatus !== filter
      if (!item.hidden) matches += 1
    })
    total += items.length
    visible += matches
    const table = result.querySelector<HTMLElement>('[data-report-filter-table]')
    if (table) table.hidden = matches === 0
    const empty = result.querySelector<HTMLElement>('[data-report-filter-empty]')
    if (empty) empty.hidden = matches > 0
  })
  const count = root.querySelector<HTMLElement>('[data-report-filter-count]')
  if (count) count.textContent = `显示 ${visible} / ${total} 条`
  const filters = root.querySelector<HTMLElement>('[data-report-filters]')
  if (filters) filters.hidden = false
}

root?.addEventListener('change', (event) => {
  const control = event.target
  if (control instanceof HTMLSelectElement && control.matches('[data-report-acceptance-filter]')) {
    setFilter(control.value)
  }
})

root?.addEventListener('click', (event) => {
  const target = event.target
  if (!(target instanceof Element)) return
  const link = target.closest<HTMLAnchorElement>('a[href^="#"]')
  const item = link && document.getElementById(link.hash.slice(1))
  if (item?.matches('[data-report-item][hidden]') && root.contains(item)) setFilter('all')
})

window.addEventListener('popstate', applyReportFilters)
applyReportFilters()
