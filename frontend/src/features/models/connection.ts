import type { ProviderConnection } from '@/api/models'
import { completeProviderApiBase } from './provider'

type FieldValue = string | number | boolean
export interface ProviderField {
  name: string
  type: 'text' | 'secret' | 'number' | 'boolean' | 'select'
  label: string
  required?: boolean
  description?: string
  default?: FieldValue
  options?: string[]
  min?: number
  max?: number
  min_length?: number
  max_length?: number
}

export interface ProviderType {
  id: string
  name: string
  fields: ProviderField[]
  capabilities: Partial<
    Record<
      | 'verify_account'
      | 'fetch_models'
      | 'manual_models'
      | 'test_model'
      | 'reasoning_effort'
      | 'disable_thinking'
      | 'warmup_model',
      boolean
    >
  >
}
export interface Settings {
  provider_type?: string
  config?: Record<string, FieldValue>
  secret_names?: string[]
  revision?: number
  name?: string
  max_input_chars?: number
  request_timeout?: number
}

export function inputName(type: ProviderType, field: ProviderField) {
  return type.id === 'openai' ? field.name : 'field_' + field.name
}
export function newDraft() {
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), (n) =>
    n.toString(16).padStart(2, '0'),
  ).join('')
}

export function connection(
  form: HTMLFormElement,
  type: ProviderType,
  settings: Settings,
  draft: string,
): ProviderConnection {
  const control = (name: string) => form.elements.namedItem(name) as HTMLInputElement
  const config: ProviderConnection['config'] = {}
  const secrets: ProviderConnection['secrets'] = {}
  const api_base = type.id === 'openai' ? completeProviderApiBase(form) : undefined
  for (const field of type.fields) {
    const input = control(inputName(type, field))
    if (field.type === 'boolean') config[field.name] = input.checked
    else if (field.type === 'secret') {
      if (input.value) secrets[field.name] = input.value
    } else if (input.value.trim()) {
      config[field.name] = field.type === 'number' ? input.valueAsNumber : input.value.trim()
    }
  }
  return {
    provider_type: type.id,
    provider_id: control('provider_id')?.value,
    revision: settings.revision,
    request_timeout: control('request_timeout').value,
    config,
    secrets,
    draft_id: draft,
    ...(api_base && { api_base }),
  }
}

export function saveForm(form: HTMLFormElement, body: ProviderConnection, models: string) {
  const data = new FormData(form)
  for (const name of Array.from(data.keys())) {
    if (name.startsWith('field_') || ['api_key', 'api_base', 'models'].includes(name))
      data.delete(name)
  }
  data.set('provider_type', body.provider_type)
  if (body.revision !== undefined) data.set('revision', String(body.revision))
  data.set('draft_id', body.draft_id)
  data.set('config', JSON.stringify(body.config))
  data.set('secrets', JSON.stringify(body.secrets))
  data.set('model_configs', models)
  return data
}
