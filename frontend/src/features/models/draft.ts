import { computed, nextTick, onBeforeUnmount, ref, shallowRef, type ComputedRef } from 'vue'
import { modelsApi, type ModelDetail } from '@/api/models'
import {
  connection,
  credentialHints,
  newDraft,
  saveForm,
  type ProviderType,
  type Settings,
} from './connection'
import type { ModelConfig } from './configuration'

export type DraftChange = 'reset' | 'connection' | 'timeout'

export function errorMessage(error: unknown) {
  if (error instanceof Error && error.name === 'TimeoutError') return '请求超时，请检查网络后重试。'
  if (error instanceof TypeError || error instanceof SyntaxError)
    return '连接失败，请检查网络和登录状态后重试。'
  return error instanceof Error ? error.message : '操作失败，请重试。'
}
export function feedback(result: { message?: string; elapsed_ms?: number }, fallback: string) {
  return (
    (result.message || fallback) +
    (result.elapsed_ms !== undefined ? ' · ' + result.elapsed_ms + ' 毫秒' : '')
  )
}
export function useDraft(
  props: { form: HTMLFormElement; types: ProviderType[]; settings: Settings },
  configs: ComputedRef<ModelConfig[]>,
  invalidateRows: (change: DraftChange) => void,
) {
  const { form, settings } = props
  const initialType = settings.provider_type || 'openai'
  const typeId = ref(initialType)
  const provider = computed(() => props.types.find((value) => value.id === typeId.value)!)
  const generation = ref(0)
  const hints = ref<Record<string, string>>({})
  const probe = shallowRef<{ action: 'verify' | 'fetch'; controller: AbortController }>()
  const candidates = ref<ModelDetail[]>([])
  const message = ref('')
  const error = ref(false)
  const saveError = ref('')
  const saving = shallowRef<AbortController>()
  let draftId = ''
  function read() {
    return connection(form, provider.value, settings, (draftId ||= newDraft()))
  }
  function ready() {
    for (const input of form.querySelectorAll<HTMLInputElement | HTMLSelectElement>(
      '[data-provider-input], [name=request_timeout]',
    )) {
      if (!input.reportValidity()) return false
    }
    return true
  }
  function discard(change: DraftChange = 'connection') {
    if (change === 'reset') hints.value = {}
    probe.value?.controller.abort()
    probe.value = undefined
    candidates.value = []
    message.value = ''
    saveError.value = ''
    invalidateRows(change)
    if (draftId && form.dataset.cancelUrl) {
      void modelsApi.cancel(form.dataset.cancelUrl, draftId).catch(() => {})
    }
    draftId = ''
  }
  function switchType(next: string) {
    if (settings.provider_type || next === typeId.value) return
    typeId.value = next
    discard('reset')
  }
  function changed(event: Event) {
    const input = event.target as HTMLInputElement
    saveError.value = ''
    if (input.hasAttribute('data-provider-input') || input.name === 'request_timeout') {
      discard(input.name === 'request_timeout' ? 'timeout' : 'connection')
      if (input.hasAttribute('data-provider-input')) {
        hints.value = credentialHints(form, provider.value, settings)
      }
    }
  }
  async function startProbe(action: 'verify' | 'fetch') {
    if (!ready()) return
    const body = read()
    const controller = new AbortController()
    probe.value?.controller.abort()
    probe.value = { action, controller }
    const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(150_000)])
    const current = () =>
      !controller.signal.aborted && JSON.stringify(read()) === JSON.stringify(body)
    message.value = ''
    error.value = false
    try {
      if (action === 'verify') {
        const result = await modelsApi.verify(form.dataset.verifyUrl!, body, signal)
        if (current()) message.value = feedback(result, '账号验证通过。')
      } else {
        const result = await modelsApi.discover(form.dataset.fetchModelsUrl!, body, signal)
        if (!current()) return
        const details = new Map(result.model_details?.map((item) => [item.id, item]))
        candidates.value = [...new Set(result.fetched_models)]
          .sort()
          .map((id) => details.get(id) ?? { id })
        if (!candidates.value.length) message.value = '当前账号未返回可用模型，已保留当前清单。'
      }
    } catch (reason) {
      if (current()) {
        error.value = true
        message.value = errorMessage(reason)
      }
    } finally {
      if (probe.value?.controller === controller) probe.value = undefined
    }
  }

  const parent = form.closest('dialog')
  const submitButton = form.querySelector<HTMLButtonElement>('button[type=submit]')
  const closeButton = parent?.querySelector<HTMLButtonElement>('.modal-head [data-modal-close]')
  function reset() {
    if (parent?.open) return
    typeId.value = initialType
    discard('reset')
    form.reset()
    generation.value++
  }
  function showSaveError(message: string) {
    saveError.value = message
    void nextTick(() =>
      form.querySelector('.provider-save-error')?.scrollIntoView({ block: 'nearest' }),
    )
  }
  async function save(event: SubmitEvent) {
    event.preventDefault()
    if (saving.value) return
    saveError.value = ''
    if (!configs.value.length) {
      showSaveError('至少需要填写一个模型 ID。')
      return
    }
    const data = saveForm(form, read(), JSON.stringify(configs.value))
    const controller = new AbortController()
    saving.value = controller
    if (submitButton) submitButton.disabled = true
    if (closeButton) closeButton.disabled = true
    form.inert = true
    try {
      await modelsApi.save(
        form.action,
        data,
        AbortSignal.any([controller.signal, AbortSignal.timeout(60_000)]),
      )
      if (!controller.signal.aborted) {
        draftId = ''
        window.location.reload()
      }
    } catch (reason) {
      if (!controller.signal.aborted) showSaveError(errorMessage(reason))
    } finally {
      if (submitButton) submitButton.disabled = false
      if (closeButton) closeButton.disabled = false
      saving.value = undefined
      form.inert = false
    }
  }
  function stopWhileSaving(event: Event) {
    if (saving.value) event.preventDefault()
  }
  form.addEventListener('input', changed)
  form.addEventListener('submit', save)
  parent?.addEventListener('close', reset)
  parent?.addEventListener('cancel', stopWhileSaving)
  onBeforeUnmount(() => {
    saving.value?.abort()
    discard()
    form.removeEventListener('input', changed)
    form.removeEventListener('submit', save)
    parent?.removeEventListener('close', reset)
    parent?.removeEventListener('cancel', stopWhileSaving)
  })
  return {
    provider,
    hints,
    generation,
    probe,
    candidates,
    message,
    error,
    saveError,
    saving,
    read,
    ready,
    switchType,
    startProbe,
  }
}
