<script setup lang="ts">
defineOptions({ inheritAttrs: false })
const selectedContentTag = 'HTMLSelectedContentElement' in globalThis ? 'selectedcontent' : null
defineProps<{
  modelValue: string
  name: string
  options: { value: string; label: string; badge?: string }[]
  required?: boolean
  disabled?: boolean
}>()
defineEmits<{ 'update:modelValue': [value: string] }>()
</script>
<template>
  <span class="ui-select">
    <select
      v-bind="$attrs"
      :name="name"
      :value="modelValue"
      :required="required"
      :disabled="disabled"
      @change="$emit('update:modelValue', ($event.target as HTMLSelectElement).value)"
    >
      <button v-if="selectedContentTag" type="button" aria-hidden="true">
        <component :is="selectedContentTag" />
      </button>
      <option v-for="option in options" :key="option.value" :value="option.value">
        {{ option.label }}{{ option.badge ? `（${option.badge}）` : '' }}
      </option>
    </select>
  </span>
</template>
