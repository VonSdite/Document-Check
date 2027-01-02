export interface ModelCapabilities {
  display_name?: string
  context_tokens?: number
  input_tokens?: number
  output_tokens?: number
  supports_images?: boolean
  disable_thinking?: boolean
  reasoning_efforts?: string[]
}
export interface ModelConfig {
  model_name: string
  reasoning_effort: string
  force_disable_thinking: boolean
  capabilities?: ModelCapabilities
  catalog_proof?: string
}
export function describeModel(info?: ModelCapabilities) {
  if (!info) return ''
  return [
    info.display_name,
    info.supports_images === false ? '仅文本' : info.supports_images ? '支持图片' : '',
    info.context_tokens && '上下文 ' + info.context_tokens + ' Token',
    info.input_tokens && '输入 ' + info.input_tokens + ' Token',
    info.output_tokens && '输出 ' + info.output_tokens + ' Token',
    info.reasoning_efforts?.length ? '思考 ' + info.reasoning_efforts.join(' / ') : '',
    info.disable_thinking === false ? '不支持关闭思考' : '',
  ]
    .filter(Boolean)
    .join(' · ')
}
export const efforts = ['', 'low', 'medium', 'high', 'xhigh', 'max']
export function normalizeModels(values: Partial<ModelConfig>[]): ModelConfig[] {
  const seen = new Set<string>()
  return values.flatMap((value) => {
    const name = String(value.model_name || '').trim()
    const disabled = Boolean(value.force_disable_thinking)
    const key = JSON.stringify([name, disabled])
    if (!name || seen.has(key)) return []
    seen.add(key)
    return [
      {
        model_name: name,
        force_disable_thinking: disabled,
        reasoning_effort: efforts.includes(value.reasoning_effort || '')
          ? value.reasoning_effort || ''
          : '',
        ...(value.capabilities && { capabilities: value.capabilities }),
        ...(value.catalog_proof && { catalog_proof: value.catalog_proof }),
      },
    ]
  })
}
export function mergeFetched(
  current: ModelConfig[],
  fetched: string[],
  selected: string[],
  incremental = false,
) {
  const incoming = new Set(fetched)
  const selection = new Set(selected)
  return normalizeModels([
    ...current.filter(
      (item) =>
        incremental ||
        item.force_disable_thinking ||
        !incoming.has(item.model_name) ||
        selection.has(item.model_name),
    ),
    ...selected.map((model_name) => ({
      model_name,
      reasoning_effort: '',
      force_disable_thinking: false,
    })),
  ])
}
