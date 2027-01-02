import { showToast } from '@/components/ui/toast'
import { request } from '@/api/client'
import { checkItemDetailFor, updateMoveButtons } from './check-item-order'

const PROMPT_TAB_SESSION_KEY = 'document-check:admin-prompt-tab'

function syncCheckMethod(form) {
  const method = form.querySelector('[data-check-method]')
  if (!method) return
  const skill = method.value === 'skill'
  form.querySelector('[data-prompt-editor]').hidden = skill
  form.querySelector('[data-skill-editor]').hidden = !skill
  const prompt = form.querySelector('[name=prompt]')
  prompt.disabled = skill
  prompt.required = !skill
  const file = form.querySelector('[data-skill-file]')
  file.disabled = !skill
  file.required = skill && file.dataset.hasSkill !== '1'
  form.querySelector('[name=name]').required = !skill
}

document.querySelectorAll('[data-check-method]').forEach((select) => syncCheckMethod(select.form))
document.addEventListener('change', (event) => {
  if (event.target.matches('[data-check-method]')) syncCheckMethod(event.target.form)
})

document.querySelectorAll('[data-profile-switch]').forEach((select) => {
  const switchProfile = () => select.form?.requestSubmit()
  select.addEventListener('change', switchProfile)
  const initial = Array.from(select.options).find((option) => option.defaultSelected)?.value
  if (initial && initial !== select.value) switchProfile()
})

document.querySelectorAll('[data-profile-composition]').forEach((form) => {
  const choices = Array.from(form.querySelectorAll('[data-profile-check-choice]'))
  const search = form.querySelector('[data-profile-check-search]')
  const updateCount = () => {
    form.querySelector('[data-profile-check-count]').textContent = String(
      form.querySelectorAll('[name=profile_checks]:checked').length,
    )
  }
  form.addEventListener('change', updateCount)
  updateCount()
  const filterChoices = () => {
    const terms = search.value.trim().toLocaleLowerCase().split(/\s+/).filter(Boolean)
    choices.forEach((choice) => {
      const text = choice.dataset.searchText.toLocaleLowerCase()
      choice.hidden = !terms.every((term) => text.includes(term))
    })
    form.querySelector('[data-profile-check-empty]').hidden = choices.some(
      (choice) => !choice.hidden,
    )
  }
  search.addEventListener('input', filterChoices)
  filterChoices()
})

function promptTabButtons(container) {
  return Array.from(container.querySelectorAll('[data-prompt-tab]'))
}

function activatePromptTab(container, taskType, focus = false) {
  const tabs = promptTabButtons(container)
  const activeTab = tabs.find((tab) => tab.dataset.promptTab === taskType)
  if (!activeTab) {
    return
  }

  tabs.forEach((tab) => {
    const active = tab === activeTab
    tab.classList.toggle('is-active', active)
    tab.setAttribute('aria-selected', active ? 'true' : 'false')
    tab.tabIndex = active ? 0 : -1
  })
  container.querySelectorAll('[data-prompt-panel]').forEach((panel) => {
    panel.hidden = panel.dataset.promptPanel !== taskType
  })

  try {
    window.sessionStorage.setItem(PROMPT_TAB_SESSION_KEY, taskType)
  } catch (_error) {
    // 浏览器禁用会话存储时，当前页面内的切换仍然有效。
  }
  if (focus) {
    activeTab.focus()
  }
}

document.querySelectorAll('[data-prompt-tabs]').forEach((container) => {
  const tabs = promptTabButtons(container)
  let savedTaskType = ''
  try {
    savedTaskType = window.sessionStorage.getItem(PROMPT_TAB_SESSION_KEY) || ''
  } catch (_error) {
    savedTaskType = ''
  }
  const initialTab =
    tabs.find((tab) => tab.dataset.promptTab === savedTaskType) ||
    tabs.find((tab) => tab.getAttribute('aria-selected') === 'true') ||
    tabs[0]
  if (initialTab) {
    activatePromptTab(container, initialTab.dataset.promptTab || '')
  }
})

document.addEventListener('click', (event) => {
  const tab = event.target.closest('[data-prompt-tab]')
  const container = tab?.closest('[data-prompt-tabs]')
  if (!tab || !container) {
    return
  }
  activatePromptTab(container, tab.dataset.promptTab || '')
})

document.addEventListener('keydown', (event) => {
  const tab = event.target.closest('[data-prompt-tab]')
  const container = tab?.closest('[data-prompt-tabs]')
  if (!tab || !container || !['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) {
    return
  }

  const tabs = promptTabButtons(container)
  const currentIndex = tabs.indexOf(tab)
  let targetIndex
  if (event.key === 'Home') {
    targetIndex = 0
  } else if (event.key === 'End') {
    targetIndex = tabs.length - 1
  } else {
    const offset = event.key === 'ArrowRight' ? 1 : -1
    targetIndex = (currentIndex + offset + tabs.length) % tabs.length
  }

  const targetTab = tabs[targetIndex]
  if (targetTab) {
    event.preventDefault()
    activatePromptTab(container, targetTab.dataset.promptTab || '', true)
  }
})

function enableCheckItemControls(root) {
  root.querySelectorAll('[data-prompt-tab], [data-check-item-toggle]').forEach((button) => {
    button.disabled = false
  })
}

function addItem(form, table, data) {
  const template = document.createElement('template')
  template.innerHTML = String(data.html || '').trim()
  const detail = template.content.querySelector('[data-check-item-detail]')
  if (!table.tBodies[0] || !template.content.querySelector('[data-check-item-row]') || !detail) {
    throw new Error('检查项已创建，但列表更新失败，请刷新页面查看。')
  }
  enableCheckItemControls(template.content)
  table.tBodies[0].prepend(template.content)
  detail.querySelectorAll('[data-check-method]').forEach((select) => syncCheckMethod(select.form))
  form.reset()
  syncCheckMethod(form)
  updateMoveButtons(table)
  return form.querySelector('input[name="name"]')
}

function removeItem(form, table) {
  const row = form.closest('[data-check-item-row]')
  const detail = checkItemDetailFor(row)
  const next = detail?.nextElementSibling || row.previousElementSibling?.previousElementSibling
  detail?.remove()
  row.remove()
  updateMoveButtons(table)
  return next?.querySelector('[data-check-item-toggle]')
}

document.addEventListener('submit', async (event) => {
  const form = event.target
  if (
    !(form instanceof HTMLFormElement) ||
    !form.matches(
      '[data-create-check-item-form],[data-delete-check-item-form],[data-update-check-item-form]',
    )
  )
    return
  event.preventDefault()
  const panel = form.closest('[data-prompt-panel]')
  const table = panel?.querySelector('[data-check-item-table]')
  if (!table || table.dataset.reordering || panel.querySelector('form[aria-busy=true]')) {
    showToast('请等待当前修改保存后再操作。', 'error')
    return
  }
  const body = new FormData(form, event.submitter)
  const submit = event.submitter
  const creating = form.hasAttribute('data-create-check-item-form')
  const original = submit?.textContent
  let focus = submit
  form.setAttribute('aria-busy', 'true')
  form.inert = true
  if (creating && submit) submit.textContent = '创建中…'
  try {
    const response = await request(form.getAttribute('action') || window.location.href, {
      method: 'POST',
      body,
      headers: { Accept: 'application/json' },
      signal: AbortSignal.timeout(120_000),
    })
    const data = await response.json().catch(() => null)
    if (!response.ok || response.redirected || !data?.ok)
      throw new Error(data?.error || '保存失败，请刷新后核对。')
    if (creating) focus = addItem(form, table, data)
    else if (form.hasAttribute('data-delete-check-item-form')) focus = removeItem(form, table)
    else {
      window.location.assign(data.redirect || window.location.href)
      return
    }
    showToast(data.message || '修改已保存。')
  } catch (error) {
    showToast(error instanceof Error ? error.message : '保存失败，请稍后重试。', 'error')
  } finally {
    form.removeAttribute('aria-busy')
    form.inert = false
    if (creating && submit) submit.textContent = original
    if (document.activeElement === document.body) focus?.focus({ preventScroll: true })
  }
})

document.addEventListener('click', (event) => {
  const row = event.target.closest('[data-check-item-row]')
  if (!row || event.target.closest('.check-item-delete-button')) return
  const detail = checkItemDetailFor(row)
  const toggle = row.querySelector('[data-check-item-toggle]')
  if (!detail || !toggle) return
  const open = detail.hidden
  row.classList.toggle('is-expanded', open)
  row.setAttribute('aria-expanded', String(open))
  toggle.setAttribute('aria-expanded', String(open))
  detail.hidden = !open
})

enableCheckItemControls(document)
