import { mountComponent } from '@/app/mount'
import ModelEditor from '@/features/models/ModelEditor.vue'
import '@/features/models/provider'
const types = JSON.parse(
  document.querySelector<HTMLElement>('[data-provider-types]')!.dataset.providerTypes!,
)
document.querySelectorAll<HTMLElement>('[data-model-editor]').forEach((root) => {
  const form = root.closest('form')!
  const dialog = form.closest('dialog')
  const mount = () => {
    const input = root.querySelector<HTMLInputElement>('[data-model-configs]')!
    mountComponent(root, ModelEditor, {
      form,
      initial: JSON.parse(input.value || '[]'),
      types,
      settings: JSON.parse(root.dataset.settings || '{}'),
    })
  }
  if (!dialog || dialog.open) mount()
  else dialog.addEventListener('document-check:before-open', mount, { once: true })
})

document.querySelectorAll<HTMLButtonElement>('[data-provider-action]').forEach((button) => {
  button.disabled = false
})
