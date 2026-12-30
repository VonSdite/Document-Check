export interface CacheItem {
  id: number
  title: string
  task_type_label: string
  finished_at: string
  size_bytes: number
  file_count: number
  report_url: string
}

type OrderField = 'finished_at' | 'size_bytes'
const pageSize = 50

function compare(a: CacheItem, b: CacheItem, field: OrderField) {
  return a[field] < b[field] ? -1 : a[field] > b[field] ? 1 : 0
}

export class CacheList {
  private sorted: CacheItem[] = []
  private selected = new Map<number, number>()
  page = 1
  field: OrderField = 'finished_at'
  direction: 'asc' | 'desc' = 'asc'

  get pages() {
    return Math.max(1, Math.ceil(this.sorted.length / pageSize))
  }
  get visible() {
    return this.sorted.slice((this.page - 1) * pageSize, this.page * pageSize)
  }
  get count() {
    return this.sorted.length
  }
  get selectedIds() {
    return Array.from(this.selected.keys())
  }
  get selectedCount() {
    return this.selected.size
  }
  get selectedBytes() {
    let total = 0
    for (const size of this.selected.values()) total += size
    return total
  }
  get totalBytes() {
    return this.sorted.reduce((sum, item) => sum + item.size_bytes, 0)
  }
  has(id: number) {
    return this.selected.has(id)
  }
  select(item: CacheItem, checked: boolean) {
    if (checked) this.selected.set(item.id, item.size_bytes)
    else this.selected.delete(item.id)
  }
  selectAll(checked: boolean) {
    this.selected.clear()
    if (checked) this.sorted.forEach((item) => this.select(item, true))
  }
  replace(items: CacheItem[]) {
    const selected = this.selected
    this.selected = new Map()
    this.sorted = [...items]
    for (const item of this.sorted) {
      if (selected.has(item.id)) this.select(item, true)
    }
    this.page = Math.min(this.page, this.pages)
    this.sort()
  }
  remove(ids: number[]) {
    const removed = new Set(ids)
    this.replace(this.sorted.filter((item) => !removed.has(item.id)))
  }
  sortBy(field: OrderField) {
    this.direction = this.field === field && this.direction === 'asc' ? 'desc' : 'asc'
    this.field = field
    this.page = 1
    this.sort()
  }
  private sort() {
    const direction = this.direction === 'asc' ? 1 : -1
    const secondary = this.field === 'finished_at' ? 'size_bytes' : 'finished_at'
    this.sorted.sort(
      (a, b) => direction * compare(a, b, this.field) || compare(a, b, secondary) || a.id - b.id,
    )
  }
}
