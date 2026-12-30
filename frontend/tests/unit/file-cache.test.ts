import { it, expect } from 'vitest'
import { CacheList, type CacheItem } from '@/features/settings/file-cache-list'

const rows: CacheItem[] = Array.from({ length: 103 }, (_, i) => ({
  id: 103 - i,
  title: '任务' + i,
  task_type_label: '文档',
  finished_at: '2026-10-01',
  size_bytes: 103 - i,
  file_count: 1,
  report_url: '/tasks/' + i,
}))

it('文件清理翻页、排序、后台刷新都保留仍然可选的任务及最新大小', () => {
  const list = new CacheList()
  list.replace(rows)
  expect(list.visible).toHaveLength(50)
  list.select(list.visible[0], true)
  list.page = 3
  expect(list.visible).toHaveLength(3)
  list.select(list.visible[2], true)
  expect(list.selectedBytes).toBe(104)
  list.sortBy('size_bytes')
  list.sortBy('size_bytes')
  expect(list.page).toBe(1)
  expect(list.visible[0].id).toBe(103)
  expect(list.selectedIds).toEqual([1, 103])
  const previous = list.selectedIds
  list.replace([{ ...rows[0], size_bytes: 12 }])
  expect(previous).toEqual([1, 103])
  expect(list.selectedIds).toEqual([103])
  expect(list.selectedBytes).toBe(12)
})
it('全选跨页生效，清理后自动回到可用页且保留失败的条目', () => {
  const list = new CacheList()
  list.replace(rows)
  list.selectAll(true)
  expect(list.selectedCount).toBe(103)
  list.page = 3
  list.remove([1, 2, 3])
  expect(list.pages).toBe(2)
  expect(list.page).toBe(2)
  expect(list.selectedCount).toBe(100)
  list.selectAll(false)
  expect(list.selectedBytes).toBe(0)
})
