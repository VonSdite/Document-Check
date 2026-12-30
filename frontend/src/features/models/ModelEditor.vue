<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, shallowRef } from 'vue'
import { modelsApi } from '@/api/models'
import { UiButton, UiDialog, showToast } from '@/components/ui'
import { completeProviderApiBase } from './provider'
import { efforts, mergeFetched, normalizeModels, type ModelConfig } from './configuration'
const props = defineProps<{ form: HTMLFormElement; initial: ModelConfig[] }>()
let sequence = 0
type Row = ModelConfig & { id: number; test?: AbortController; message?: string; failed?: boolean }
const makeRow = (model: ModelConfig): Row => ({ ...model, id: ++sequence })
const empty = (): ModelConfig => ({
  model_name: '',
  reasoning_effort: '',
  force_disable_thinking: false,
})
function createRows(items: ModelConfig[]) {
  return (items.length ? items : [empty()]).map(makeRow)
}
const rows = ref<Row[]>(createRows(normalizeModels(props.initial)))
const configs = computed(() => normalizeModels(rows.value))
const discovery = shallowRef<AbortController>()
const picker = ref(false)
const candidates = ref<string[]>([])
const selected = ref(new Set<string>())
const search = ref('')
const filtered = computed(() => {
  const query = search.value.trim().toLowerCase()
  return query
    ? candidates.value.filter((name) => name.toLowerCase().includes(query))
    : candidates.value
})
const allSelected = computed(
  () => filtered.value.length > 0 && filtered.value.every((name) => selected.value.has(name)),
)
function connection() {
  const field = (name: string) =>
    (props.form.elements.namedItem(name) as HTMLInputElement | null)?.value?.trim() || ''
  return {
    api_base: completeProviderApiBase(props.form),
    api_key: field('api_key'),
    request_timeout: field('request_timeout') || '600',
  }
}
function invalidateTest(row: Row) {
  row.test?.abort()
  row.test = undefined
  row.message = ''
  row.failed = false
}
function cancel() {
  discovery.value?.abort()
  discovery.value = undefined
  picker.value = false
  rows.value.forEach(invalidateTest)
}
function changed(event: Event) {
  const input = event.target as HTMLInputElement
  if (['api_base', 'api_key', 'request_timeout'].includes(input.name)) cancel()
}
props.form.addEventListener('input', changed)
const parentDialog = props.form.closest('dialog')
parentDialog?.addEventListener('close', cancel)
onBeforeUnmount(() => {
  cancel()
  props.form.removeEventListener('input', changed)
  parentDialog?.removeEventListener('close', cancel)
})
async function fetchModels() {
  const body = connection()
  if (!body.api_base) return showToast('请先填写 API 地址。', 'error')
  const controller = new AbortController()
  discovery.value?.abort()
  discovery.value = controller
  try {
    const data = await modelsApi.discover(
      props.form.dataset.fetchModelsUrl!,
      body,
      AbortSignal.any([controller.signal, AbortSignal.timeout(150_000)]),
    )
    if (controller.signal.aborted || JSON.stringify(connection()) !== JSON.stringify(body)) return
    candidates.value = [...new Set(data.fetched_models)].sort()
    const enabled = new Set(
      configs.value.filter((item) => !item.force_disable_thinking).map((item) => item.model_name),
    )
    selected.value = new Set(candidates.value.filter((name) => enabled.has(name)))
    search.value = ''
    picker.value = true
  } catch (error) {
    if (!controller.signal.aborted)
      showToast(error instanceof Error ? error.message : '拉取模型失败。', 'error')
  } finally {
    if (discovery.value === controller) discovery.value = undefined
  }
}
async function testModel(row: Row) {
  const body = { ...connection(), ...normalizeModels([row])[0] }
  if (!body.api_base || !body.model_name) return showToast('请先填写 API 地址和模型 ID。', 'error')
  const controller = new AbortController()
  invalidateTest(row)
  row.test = controller
  row.message = '正在测试模型连通性…'
  const snapshot = JSON.stringify(body)
  const current = () => JSON.stringify({ ...connection(), ...normalizeModels([row])[0] })
  try {
    const data = await modelsApi.test(
      props.form.dataset.testModelUrl!,
      body,
      AbortSignal.any([controller.signal, AbortSignal.timeout(80_000)]),
    )
    if (controller.signal.aborted || current() !== snapshot) return
    row.message = data.message || '模型连通性测试通过。'
    row.failed = false
  } catch (error) {
    if (!controller.signal.aborted && current() === snapshot) {
      row.message = error instanceof Error ? error.message : '模型测试失败。'
      row.failed = true
    }
  } finally {
    if (row.test === controller) {
      row.test = undefined
      if (current() !== snapshot) row.message = ''
    }
  }
}
function replaceRows(items: ModelConfig[]) {
  rows.value.forEach(invalidateTest)
  rows.value = createRows(items)
}
function remove(row: Row) {
  invalidateTest(row)
  rows.value = rows.value.filter((item) => item.id !== row.id)
  if (!rows.value.length) rows.value.push(makeRow(empty()))
}
async function add() {
  rows.value.push(makeRow(empty()))
  await nextTick()
  const inputs = props.form.querySelectorAll<HTMLInputElement>('[data-model-name]')
  inputs[inputs.length - 1]?.focus()
}
function apply() {
  replaceRows(mergeFetched(configs.value, candidates.value, [...selected.value]))
  picker.value = false
}
function selectAll(checked: boolean) {
  filtered.value.forEach((name) =>
    checked ? selected.value.add(name) : selected.value.delete(name),
  )
}
</script>
<template>
  <div class="model-editor-head">
    <div>
      <span class="field-label">模型 ID 列表</span>
      <p class="ui-section-description">每行可设置思考强度、测试连接。</p>
    </div>
    <div class="model-editor-actions">
      <UiButton size="small" @click="replaceRows(configs)">整理</UiButton>
      <UiButton size="small" :loading="!!discovery" data-fetch-models @click="fetchModels">
        拉取模型
      </UiButton>
    </div>
  </div>
  <input type="hidden" name="model_configs" data-model-configs :value="JSON.stringify(configs)" />
  <textarea
    name="models"
    data-model-list-fallback
    hidden
    :value="configs.map((item) => item.model_name).join('\n')"
  ></textarea>
  <div class="model-editor-summary" data-model-summary>共 {{ configs.length }} 个模型</div>
  <div class="model-editor-table-wrap">
    <table class="model-editor-table">
      <thead>
        <tr>
          <th>模型 ID</th>
          <th>思考强度</th>
          <th>强制关闭思考</th>
          <th class="right">操作</th>
        </tr>
      </thead>
      <tbody data-model-rows>
        <tr v-for="row in rows" :key="row.id" data-model-row>
          <td>
            <input
              v-model="row.model_name"
              data-model-name
              aria-label="模型 ID"
              placeholder="输入模型 ID"
              @input="invalidateTest(row)"
            />
            <small
              v-if="row.message"
              class="ui-model-result"
              :class="{ 'is-error': row.failed, 'is-pending': row.test }"
              role="status"
            >
              {{ row.message }}
            </small>
          </td>
          <td>
            <select
              v-model="row.reasoning_effort"
              data-model-reasoning-effort
              aria-label="思考强度"
              :disabled="row.force_disable_thinking"
              @change="invalidateTest(row)"
            >
              <option v-for="effort in efforts" :key="effort" :value="effort">
                {{ effort || '不设置' }}
              </option>
            </select>
          </td>
          <td>
            <label class="ui-checkbox-label">
              <input
                v-model="row.force_disable_thinking"
                type="checkbox"
                data-model-thinking
                aria-label="强制关闭思考"
                @change="invalidateTest(row)"
              />
              <span>关闭思考</span>
            </label>
          </td>
          <td>
            <div class="task-actions">
              <UiButton size="small" :loading="!!row.test" @click="testModel(row)">测试</UiButton>
              <UiButton size="small" variant="danger" @click="remove(row)">移除</UiButton>
            </div>
          </td>
        </tr>
      </tbody>
    </table>
  </div>
  <UiButton size="small" class="ui-model-add" @click="add">＋ 添加模型</UiButton>
  <UiDialog v-model:open="picker" title="选择拉取模型">
    <p class="muted">取消勾选会移除对应模型。本次未返回的模型和关闭思考的配置会保留。</p>
    <input
      v-model="search"
      type="search"
      autofocus
      placeholder="搜索模型"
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
      <label v-for="name in filtered" :key="name" class="ui-checkbox-label">
        <input v-model="selected" type="checkbox" :value="name" />
        <span>{{ name }}</span>
      </label>
      <p v-if="!filtered.length" class="empty-state compact">没有匹配模型</p>
    </div>
    <template #footer="{ close }">
      <UiButton @click="close">取消</UiButton>
      <UiButton variant="primary" @click="apply">加入当前清单</UiButton>
    </template>
  </UiDialog>
</template>
