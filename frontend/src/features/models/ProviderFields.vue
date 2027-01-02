<script setup lang="ts">
import { ref } from 'vue'
import { modelsApi } from '@/api/models'
import { UiSelect, UiSecretInput } from '@/components/ui'
import { inputName, type ProviderType, type Settings, type ProviderField } from './connection'
const props = defineProps<{
  form: HTMLFormElement
  provider: ProviderType
  settings: Settings
  hints: Record<string, string>
  dialogId: string
}>()
const placeholder = (field: ProviderField) => field.placeholder ?? `请输入${field.label}`
const initial = (field: ProviderField) => props.settings.config?.[field.name] ?? field.default
const selected = ref<Record<string, string>>(
  Object.fromEntries(
    props.provider.fields
      .filter((field) => field.type === 'select')
      .map((field) => [field.name, String(initial(field) ?? '')]),
  ),
)
function savedSecret(field: ProviderField) {
  const { settings, form, hints } = props
  const { revision } = settings
  if (revision === undefined || !settings.secret_names?.includes(field.name) || hints[field.name])
    return
  const provider_id = (form.elements.namedItem('provider_id') as HTMLInputElement).value
  return async (signal: AbortSignal) => {
    const result = await modelsApi.reveal(
      form.dataset.revealUrl!,
      { provider_id, revision, field: field.name },
      signal,
    )
    return result.value
  }
}
function secretAttributes(field: ProviderField): Record<string, string> {
  const stored = props.settings.secret_names?.includes(field.name)
  return {
    name: inputName(props.provider, field),
    'data-provider-input': field.name,
    'aria-label': field.label,
    ...(props.hints[field.name] && {
      'aria-describedby': props.dialogId + '-hint-' + field.name,
    }),
    autocomplete: 'new-password',
    placeholder: placeholder(field),
    ...(field.required && !stored && { required: '' }),
    minlength: String(field.min_length ?? 0),
    maxlength: String(field.max_length ?? 16384),
  }
}
</script>
<template>
  <div
    v-for="(field, index) in provider.fields"
    :key="field.name"
    v-memo="[field, selected[field.name], hints[field.name]]"
    class="form-field provider-field"
    :class="{ 'provider-field-wide': index % 2 === 0 && index === provider.fields.length - 1 }"
  >
    <label v-if="field.type === 'boolean'" class="ui-checkbox-label">
      <input
        type="checkbox"
        :name="inputName(provider, field)"
        :data-provider-input="field.name"
        :checked="initial(field) === true"
      />
      {{ field.label }}
    </label>
    <template v-else>
      <span class="field-with-help">
        <span class="field-label">{{ field.label }}</span>
        <span v-if="field.required" aria-hidden="true" class="provider-required">*</span>
        <span
          v-if="provider.id === 'openai' && field.name === 'api_base'"
          class="help-tip"
          tabindex="0"
          data-tip="支持 HTTP 和 HTTPS。可填写服务根地址、API 基础路径或完整请求地址。根地址自动补全 /v1/chat/completions，基础路径自动补全 /chat/completions。"
        >
          ?
        </span>
      </span>
      <template v-if="field.type === 'secret'">
        <UiSecretInput
          value=""
          :attributes="secretAttributes(field)"
          :load-saved="savedSecret(field)"
        />
        <small
          v-if="hints[field.name]"
          :id="dialogId + '-hint-' + field.name"
          class="provider-field-hint"
          role="note"
        >
          {{ hints[field.name] }}
        </small>
      </template>
      <UiSelect
        v-else-if="field.type === 'select'"
        v-model="selected[field.name]"
        :name="inputName(provider, field)"
        :aria-label="field.label"
        :data-provider-input="field.name"
        :required="field.required"
        :options="[
          { value: '', label: placeholder(field) },
          ...(field.options ?? []).map((value) => ({ value, label: value })),
        ]"
      />
      <input
        v-else-if="field.type === 'number'"
        type="number"
        :placeholder="placeholder(field)"
        :name="inputName(provider, field)"
        :aria-label="field.label"
        :data-provider-input="field.name"
        :value="initial(field)"
        :required="field.required"
        :min="field.min"
        :max="field.max"
        step="any"
      />
      <input
        v-else
        type="text"
        :name="inputName(provider, field)"
        :aria-label="field.label"
        :data-provider-input="field.name"
        :value="initial(field)"
        :required="field.required"
        :minlength="field.min_length"
        :maxlength="field.max_length ?? 16384"
        :inputmode="provider.id === 'openai' ? 'url' : 'text'"
        :placeholder="placeholder(field)"
      />
    </template>
    <small v-if="field.description" class="ui-section-description">{{ field.description }}</small>
  </div>
</template>
