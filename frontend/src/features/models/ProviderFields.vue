<script setup lang="ts">
import { ref } from 'vue'
import { UiSelect, UiSecretInput } from '@/components/ui'
import { inputName, type ProviderType, type Settings, type ProviderField } from './connection'
const props = defineProps<{
  provider: ProviderType
  settings: Settings
}>()
const initial = (field: ProviderField) => props.settings.config?.[field.name] ?? field.default
const selected = ref<Record<string, string>>(
  Object.fromEntries(
    props.provider.fields
      .filter((field) => field.type === 'select')
      .map((field) => [field.name, String(initial(field) ?? '')]),
  ),
)
function secretAttributes(field: ProviderField): Record<string, string> {
  const stored = props.settings.secret_names?.includes(field.name)
  return {
    name: inputName(props.provider, field),
    'data-provider-input': field.name,
    'aria-label': field.label,
    autocomplete: 'new-password',
    placeholder: stored ? '已设置，留空沿用当前凭据' : '请输入' + field.label,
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
    v-memo="[field, selected[field.name]]"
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
          data-tip="可填写服务根地址、API 基础路径或完整请求地址。根地址自动补全 /v1/chat/completions，基础路径自动补全 /chat/completions。携带凭据时使用 HTTPS。"
        >
          ?
        </span>
      </span>
      <UiSecretInput
        v-if="field.type === 'secret'"
        value=""
        :attributes="secretAttributes(field)"
      />
      <UiSelect
        v-else-if="field.type === 'select'"
        v-model="selected[field.name]"
        :name="inputName(provider, field)"
        :aria-label="field.label"
        :data-provider-input="field.name"
        :required="field.required"
        :options="[
          { value: '', label: '请选择' },
          ...(field.options ?? []).map((value) => ({ value, label: value })),
        ]"
      />
      <input
        v-else-if="field.type === 'number'"
        type="number"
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
        :placeholder="
          provider.id === 'openai' ? 'https://api.example.com/v1/chat/completions' : undefined
        "
      />
    </template>
    <small v-if="field.description" class="ui-section-description">{{ field.description }}</small>
  </div>
</template>
