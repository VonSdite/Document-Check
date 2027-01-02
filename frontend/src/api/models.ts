import { postJson, request } from './client'
import type { ModelCapabilities, ModelConfig } from '@/features/models/configuration'

export interface ProviderConnection {
  provider_type: string
  provider_id?: string
  revision?: number
  draft_id: string
  config: Record<string, string | number | boolean>
  secrets: Record<string, string>
  request_timeout: string
  api_base?: string
  api_key?: string
}
export type ModelDetail = ModelCapabilities & { id: string; catalog_proof?: string }
type Feedback = { ok: boolean; message?: string; elapsed_ms?: number }
export const modelsApi = {
  reveal: (
    url: string,
    body: { provider_id: string; revision: number; field: string },
    signal: AbortSignal,
  ) => postJson<{ value: string }>(url, body, signal),
  discover: (url: string, body: ProviderConnection, signal?: AbortSignal) =>
    postJson<{ fetched_models: string[]; model_details?: ModelDetail[] }>(url, body, signal),
  test: (url: string, body: ProviderConnection & ModelConfig, signal?: AbortSignal) =>
    postJson<Feedback>(url, body, signal),
  verify: (url: string, body: ProviderConnection, signal?: AbortSignal) =>
    postJson<Feedback>(url, body, signal),
  warmup: (url: string, body: ProviderConnection & ModelConfig, signal?: AbortSignal) =>
    postJson<Feedback>(url, body, signal),
  cancel: (url: string, draft_id: string) => postJson(url, { draft_id }),
  async save(url: string, body: FormData, signal: AbortSignal) {
    const response = await request(url, {
      method: 'POST',
      headers: { Accept: 'application/json' },
      body,
      signal,
    })
    const result = await response.json()
    if (!response.ok || !result.ok)
      throw new Error(result.hint || result.error || '保存失败，请重试。')
  },
}
