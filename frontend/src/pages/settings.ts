import '@/features/settings/runtime'
import '@/features/settings/ip-users'
import '@/features/settings/check-items'
import '@/features/settings/file-cache'
import { mountComponent } from '@/app/mount'
import RuleAnalysis from '@/features/settings/RuleAnalysis.vue'

const root = document.querySelector<HTMLElement>('[data-rule-analysis]')
if (root) mountComponent(root, RuleAnalysis, { config: { ...root.dataset } })

const checkId = location.hash.match(/^#check-item-(\d+)$/)?.[1]
if (checkId) {
  const row = document.querySelector<HTMLElement>('[data-check-item-id="' + checkId + '"]')
  const panel = row?.closest<HTMLElement>('[data-prompt-panel]')
  if (panel?.hidden)
    document
      .querySelector<HTMLElement>('[data-prompt-tab="' + panel.dataset.promptPanel + '"]')
      ?.click()
  row?.querySelector<HTMLElement>('[data-check-item-toggle][aria-expanded="false"]')?.click()
  row?.scrollIntoView({ block: 'start' })
}
