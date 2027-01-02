<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { UiButton, UiDialog } from '@/components/ui'
import type { ModelDetail } from '@/api/models'
import { describeModel, type ModelConfig } from './configuration'

const props = defineProps<{
  items: ModelDetail[]
  current: ModelConfig[]
  incremental: boolean
}>()
const emit = defineEmits<{ apply: [models: string[]]; close: [] }>()
const open = computed({
  get: () => props.items.length > 0,
  set: (value) => {
    if (!value) emit('close')
  },
})
const search = ref('')
const selected = ref(new Set<string>())
watch(
  () => props.items,
  (items) => {
    const previous = new Set(
      props.current.filter((item) => !item.force_disable_thinking).map((item) => item.model_name),
    )
    selected.value = new Set(items.filter((item) => previous.has(item.id)).map((item) => item.id))
    search.value = ''
  },
)
const filtered = computed(() => {
  const query = search.value.trim().toLowerCase()
  return query
    ? props.items.filter((item) =>
        [item.id, item.display_name].some((part) => part?.toLowerCase().includes(query)),
      )
    : props.items
})
const allSelected = computed(
  () => filtered.value.length > 0 && filtered.value.every((item) => selected.value.has(item.id)),
)
function selectAll(checked: boolean) {
  for (const { id } of filtered.value) {
    if (checked) selected.value.add(id)
    else selected.value.delete(id)
  }
}
</script>
<template>
  <UiDialog v-model:open="open" title="选择拉取模型">
    <p class="muted">
      {{
        incremental
          ? '勾选后加入清单，已有模型和思考设置会保留。移除模型请使用行内的“移除”。'
          : '取消勾选会移除对应模型。本次未返回的模型和关闭思考的配置会保留。'
      }}
    </p>
    <input
      v-model="search"
      type="search"
      autofocus
      placeholder="搜索模型 ID 或名称"
      aria-label="搜索模型"
      @keydown.enter.prevent
    />
    <div class="ui-fetched-heading">
      <label class="ui-checkbox-label">
        <input
          type="checkbox"
          :checked="allSelected"
          @change="selectAll(($event.target as HTMLInputElement).checked)"
        />
        选择当前结果
      </label>
      <span>{{ filtered.length }} 个结果 · 已选 {{ selected.size }} 个</span>
    </div>
    <div class="ui-fetched-models">
      <label v-for="item in filtered" :key="item.id" class="ui-checkbox-label">
        <input v-model="selected" type="checkbox" :value="item.id" :aria-label="item.id" />
        <span>
          {{ item.id }}
          <small v-if="describeModel(item)" class="model-capabilities">
            {{ describeModel(item) }}
          </small>
        </span>
      </label>
      <p v-if="!filtered.length" class="empty-state compact">没有匹配模型</p>
    </div>
    <template #footer="{ close }">
      <UiButton @click="close">取消</UiButton>
      <UiButton variant="primary" @click="emit('apply', [...selected])">加入当前清单</UiButton>
    </template>
  </UiDialog>
</template>
