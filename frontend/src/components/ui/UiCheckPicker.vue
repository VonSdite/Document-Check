<script setup lang="ts">
import { computed, onBeforeUnmount, ref, useId } from 'vue'
import UiIcon from './UiIcon.vue'
const props = defineProps<{
  modelValue: string[]
  options: { value: string; label: string; help: string }[]
  label: string
  help?: string
  readonly?: boolean
}>()
const emit = defineEmits<{ 'update:modelValue': [value: string[]] }>()
const group = useId()
const narrow = window.matchMedia?.('(max-width: 640px)')
const compact = ref(narrow?.matches ?? false)
const expanded = ref<boolean>()
const collapsible = computed(() => props.readonly && props.options.length > 0)
const showChecks = computed(() => !collapsible.value || (expanded.value ?? !compact.value))
function resize() {
  compact.value = Boolean(narrow?.matches)
}
narrow?.addEventListener('change', resize)
onBeforeUnmount(() => narrow?.removeEventListener('change', resize))
function change(values: string[], value: string, checked: boolean) {
  emit('update:modelValue', checked ? [...values, value] : values.filter((item) => item !== value))
}
</script>
<template>
  <div class="check-row" :class="{ 'check-row--fixed': readonly }">
    <div class="check-row-title">
      <span>{{ label }}</span>
      <span v-if="help" class="help-tip" tabindex="0" :aria-label="help" :data-tip="help">?</span>
      <span class="check-count" aria-live="polite">
        {{
          readonly
            ? `按方案执行 ${options.length} 项`
            : `已选 ${modelValue.length} / ${options.length} 项`
        }}
      </span>
      <button
        v-if="collapsible"
        type="button"
        class="check-expander"
        :aria-controls="group"
        :aria-expanded="showChecks"
        @click="expanded = !showChecks"
      >
        {{ showChecks ? '收起' : '展开' }}检查项
        <UiIcon name="chevron" :size="14" />
      </button>
      <button
        v-else-if="!readonly && options.length > 1"
        type="button"
        class="check-expander"
        @click="
          emit(
            'update:modelValue',
            modelValue.length === options.length ? [] : options.map((option) => option.value),
          )
        "
      >
        {{ modelValue.length === options.length ? '清空选择' : '全部选择' }}
      </button>
    </div>
    <div v-show="showChecks" :id="group" class="check-chip-grid">
      <label v-for="option in options" :key="option.value" class="check-chip">
        <input
          name="checks"
          type="checkbox"
          :value="option.value"
          :checked="modelValue.includes(option.value)"
          :disabled="readonly"
          autocomplete="off"
          @change="change(modelValue, option.value, ($event.target as HTMLInputElement).checked)"
        />
        <UiIcon v-if="readonly" name="check" :size="15" />
        <span>{{ option.label }}</span>
        <span
          v-if="option.help && option.help !== option.label"
          class="help-tip check-chip-tip"
          tabindex="0"
          :aria-label="option.help"
          :data-tip="option.help"
          @click.prevent
        >
          ?
        </span>
        <input
          v-if="readonly && modelValue.includes(option.value)"
          type="hidden"
          name="checks"
          :value="option.value"
        />
      </label>
      <template v-if="!options.length">
        <input
          class="check-validation-input"
          data-check-validation
          :aria-label="label"
          tabindex="-1"
          required
        />
        <div class="empty-state compact">
          <h3>暂无可用{{ label }}</h3>
        </div>
      </template>
    </div>
  </div>
</template>
