;(() => {
  'use strict'

  const MIN_COLUMN_WIDTH = 56
  const KEYBOARD_RESIZE_STEP = 12

  function tableHeaderCells(table) {
    const headerRow = table.tHead?.rows?.[0]
    if (!headerRow) {
      return []
    }
    const cells = Array.from(headerRow.cells)
    if (cells.length < 2 || cells.some((cell) => cell.colSpan !== 1 || cell.rowSpan !== 1)) {
      return []
    }
    return cells
  }

  function resizeColgroup(table, columnCount) {
    let colgroup = Array.from(table.children).find(
      (child) =>
        child instanceof HTMLTableColElement && child.dataset.tableResizeColumns === 'true',
    )
    if (!colgroup) {
      colgroup = document.createElement('colgroup')
      colgroup.dataset.tableResizeColumns = 'true'
      const reference = table.caption?.nextSibling || table.firstChild
      table.insertBefore(colgroup, reference)
    }
    while (colgroup.children.length < columnCount) {
      colgroup.appendChild(document.createElement('col'))
    }
    while (colgroup.children.length > columnCount) {
      colgroup.lastElementChild?.remove()
    }
    return colgroup
  }

  // 局部刷新可能增加操作按钮，手动列宽也要遵循当前内容所需的最小值。
  function columnWidth(pixels, width, total) {
    return pixels ? `max(var(--column-min-width, 0px), ${width}px)` : `${(width / total) * 100}%`
  }

  function prepareResize(table, headerCells) {
    const widths = headerCells.map((cell) => cell.getBoundingClientRect().width)
    const totalWidth = widths.reduce((total, width) => total + width, 0)
    if (!totalWidth || widths.some((width) => width <= 0)) {
      return null
    }

    const blockLayout = getComputedStyle(table).display === 'block'
    // 可滚动的业务表格保留手动设定的像素宽度，窗口改变时审核和操作列仍可用。
    const pixels = blockLayout || table.matches('.report-table, .task-table, .admin-task-table')
    const minimums = headerCells.map((cell, index) => minimumWidth(cell, widths[index]))
    const colgroup = resizeColgroup(table, widths.length)
    Array.from(colgroup.children).forEach((column, index) => {
      column.style.width = columnWidth(pixels, widths[index], totalWidth)
    })
    table.classList.add(blockLayout ? 'table-block-resized' : 'table-columns-resized')
    return {
      minimums,
      pixels,
      columns: Array.from(colgroup.children),
      totalWidth,
      widths,
    }
  }

  function minimumWidth(cell, width) {
    const limit = Number.parseFloat(getComputedStyle(cell).getPropertyValue('--column-min-width'))
    return Math.min(limit || MIN_COLUMN_WIDTH, width)
  }

  function resetTable(table) {
    table.querySelector(':scope > colgroup[data-table-resize-columns]')?.remove()
    table.classList.remove('table-columns-resized', 'table-block-resized')
  }

  function applyResize(state, boundaryIndex, delta) {
    const startLeftWidth = state.widths[boundaryIndex]
    const startRightWidth = state.widths[boundaryIndex + 1]
    const pairWidth = startLeftWidth + startRightWidth
    const minLeftWidth = state.minimums[boundaryIndex]
    const minRightWidth = state.minimums[boundaryIndex + 1]
    const leftWidth = Math.min(
      Math.max(startLeftWidth + delta, minLeftWidth),
      pairWidth - minRightWidth,
    )
    const rightWidth = pairWidth - leftWidth

    state.columns[boundaryIndex].style.width = columnWidth(
      state.pixels,
      leftWidth,
      state.totalWidth,
    )
    state.columns[boundaryIndex + 1].style.width = columnWidth(
      state.pixels,
      rightWidth,
      state.totalWidth,
    )
    return { value: leftWidth, min: minLeftWidth, max: pairWidth - minRightWidth }
  }

  function headerLabel(cell, index) {
    const copy = cell.cloneNode(true)
    copy
      .querySelectorAll(".table-column-resizer, .help-tip, [aria-hidden='true']")
      .forEach((node) => node.remove())
    return copy.textContent.trim() || `第 ${index + 1} 列`
  }

  function updateSeparatorValue(separator, { value, min, max }) {
    separator.setAttribute('aria-valuemin', String(Math.round(min)))
    separator.setAttribute('aria-valuemax', String(Math.round(max)))
    separator.setAttribute('aria-valuenow', String(Math.round(value)))
  }

  function readSeparator(separator, left, right) {
    const value = left.getBoundingClientRect().width
    const next = right.getBoundingClientRect().width
    updateSeparatorValue(separator, {
      value,
      min: minimumWidth(left, value),
      max: value + next - minimumWidth(right, next),
    })
  }

  function beginPointerResize(event, table, headerCells, separator, boundaryIndex) {
    if (event.button !== 0) {
      return
    }
    const state = prepareResize(table, headerCells)
    if (!state) {
      return
    }

    event.preventDefault()
    event.stopPropagation()
    const startX = event.clientX
    separator.classList.add('is-active')
    document.body.classList.add('table-column-resize-active')
    separator.setPointerCapture?.(event.pointerId)

    const move = (moveEvent) => {
      const resized = applyResize(state, boundaryIndex, moveEvent.clientX - startX)
      updateSeparatorValue(separator, resized)
    }
    const finish = () => {
      separator.classList.remove('is-active')
      document.body.classList.remove('table-column-resize-active')
      separator.removeEventListener('pointermove', move)
      separator.removeEventListener('pointerup', finish)
      separator.removeEventListener('pointercancel', finish)
      separator.removeEventListener('lostpointercapture', finish)
    }

    separator.addEventListener('pointermove', move)
    separator.addEventListener('pointerup', finish)
    separator.addEventListener('pointercancel', finish)
    separator.addEventListener('lostpointercapture', finish)
  }

  function resizeWithKeyboard(event, table, headerCells, separator, boundaryIndex) {
    if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') {
      return
    }
    const state = prepareResize(table, headerCells)
    if (!state) {
      return
    }
    event.preventDefault()
    const direction = event.key === 'ArrowLeft' ? -1 : 1
    const resized = applyResize(state, boundaryIndex, direction * KEYBOARD_RESIZE_STEP)
    updateSeparatorValue(separator, resized)
  }

  function enhanceTable(table) {
    if (!(table instanceof HTMLTableElement) || table.dataset.tableResizeReady === 'true') {
      return
    }
    const headerCells = tableHeaderCells(table)
    if (headerCells.length < 2) {
      return
    }

    table.dataset.tableResizeReady = 'true'
    const labels = headerCells.map(headerLabel)
    headerCells.slice(0, -1).forEach((cell, boundaryIndex) => {
      const separator = document.createElement('span')
      separator.className = 'table-column-resizer'
      separator.dataset.tableColumnResizer = String(boundaryIndex)
      separator.tabIndex = 0
      separator.title = '拖动或按左右方向键调整列宽，双击或按 Enter 恢复整表默认列宽'
      separator.setAttribute('role', 'separator')
      separator.setAttribute('aria-orientation', 'vertical')
      separator.setAttribute(
        'aria-label',
        `调整${labels[boundaryIndex]}与${labels[boundaryIndex + 1]}的列宽`,
      )
      const readValue = () => readSeparator(separator, cell, headerCells[boundaryIndex + 1])
      const reset = (event) => {
        event.preventDefault()
        event.stopPropagation()
        resetTable(table)
        readValue()
      }
      separator.addEventListener('focus', readValue)
      separator.addEventListener('dblclick', reset)
      separator.addEventListener('pointerdown', (event) => {
        beginPointerResize(event, table, headerCells, separator, boundaryIndex)
      })
      separator.addEventListener('keydown', (event) => {
        if (event.key === 'Enter') return reset(event)
        resizeWithKeyboard(event, table, headerCells, separator, boundaryIndex)
      })
      cell.classList.add('table-column-resizable')
      cell.appendChild(separator)
    })
  }

  function enhanceTables(root) {
    if (root instanceof HTMLTableElement) {
      enhanceTable(root)
    }
    if (root instanceof Document || root instanceof DocumentFragment || root instanceof Element) {
      root.querySelectorAll('table').forEach(enhanceTable)
    }
  }

  function initializeTableResize() {
    enhanceTables(document)
    const observer = new MutationObserver((records) => {
      records.forEach((record) => {
        record.addedNodes.forEach((node) => enhanceTables(node))
      })
    })
    observer.observe(document.body, { childList: true, subtree: true })
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', initializeTableResize, { once: true })
  } else {
    initializeTableResize()
  }
})()
