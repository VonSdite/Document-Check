<script setup lang="ts">
import { computed, nextTick, ref } from 'vue'
import { modelsApi, type ModelDetail } from '@/api/models'
import { UiButton, UiSelect } from '@/components/ui'
import {
  describeModel,
  efforts,
  mergeFetched,
  normalizeModels,
  type ModelConfig,
} from './configuration'
import { type ProviderType, type Settings } from './connection'
import { errorMessage, feedback, useDraft, type DraftChange } from './draft'
import ProviderFields from './ProviderFields.vue'
import ModelPicker from './ModelPicker.vue'

const props = defineProps<{
  form: HTMLFormElement
  initial: ModelConfig[]
  types: ProviderType[]
  settings: Settings
}>()
let sequence = 0
type Row = ModelConfig & {
  id: number
  test?: AbortController
  action?: 'test' | 'warmup'
  message?: string
  failed?: boolean
}
const makeRow = (model: ModelConfig): Row => ({ ...model, id: ++sequence })
const empty = (): ModelConfig => ({
  model_name: '',
  reasoning_effort: '',
  force_disable_thinking: false,
})
const rows = ref<Row[]>([])
const configs = computed(() => normalizeModels(rows.value))
const {
  provider,
  edited,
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
} = useDraft(props, configs, resetRows)
const features = computed(() => provider.value.capabilities)
const builtin = computed(() => provider.value.id === 'openai')
const hasSecrets = computed(() => provider.value.fields.some((field) => field.type === 'secret'))
const known = new Map<string, ModelDetail>()
const typeChoices = props.types.map((type) => ({ value: type.id, label: type.name }))
const availableEfforts = (row: Row) =>
  efforts.filter(
    (effort) =>
      !effort ||
      !row.capabilities?.reasoning_efforts ||
      row.capabilities.reasoning_efforts.includes(effort),
  )
const canDisable = (row: Row) => row.capabilities?.disable_thinking !== false
const invalidEffort = (row: Row) => !availableEfforts(row).includes(row.reasoning_effort)
resetRows('reset')

function resetRows(change: DraftChange) {
  rows.value.forEach(invalidateTest)
  if (change === 'timeout') return
  known.clear()
  rows.value.forEach((row) => {
    delete row.catalog_proof
    delete row.capabilities
  })
  if (change === 'reset') {
    const initial = normalizeModels(props.initial)
    initial.forEach((row) => known.set(row.model_name, { id: row.model_name, ...row.capabilities }))
    replaceRows(initial)
  }
}
function invalidateTest(row: Row) {
  row.test?.abort()
  row.test = undefined
  row.message = ''
  row.failed = false
}
function renamed(row: Row) {
  invalidateTest(row)
  delete row.capabilities
  delete row.catalog_proof
  addDetails(row)
  if (invalidEffort(row)) row.reasoning_effort = ''
  if (!canDisable(row)) row.force_disable_thinking = false
}
function addDetails(model: ModelConfig) {
  const detail = known.get(model.model_name.trim())
  if (!detail) return
  const { id, catalog_proof, ...capabilities } = detail
  if (id === model.model_name.trim()) {
    model.capabilities = capabilities
    model.catalog_proof = catalog_proof
  }
}
async function run(row: Row, action: 'test' | 'warmup') {
  if (!ready()) return
  invalidateTest(row)
  if (!row.model_name.trim()) {
    row.message = '请先填写模型 ID。'
    row.failed = true
    return
  }
  const body = () => ({ ...read(), ...normalizeModels([row])[0] })
  const request = body()
  const snapshot = JSON.stringify(request)
  const controller = new AbortController()
  const current = () => !controller.signal.aborted && JSON.stringify(body()) === snapshot
  row.test = controller
  row.action = action
  const test = action === 'test'
  row.message = test ? '正在测试模型连通性…' : '正在预热…'
  try {
    const result = await modelsApi[action](
      test ? props.form.dataset.testModelUrl! : props.form.dataset.warmupUrl!,
      request,
      AbortSignal.any([controller.signal, AbortSignal.timeout(80_000)]),
    )
    if (current()) row.message = feedback(result, test ? '模型连通性测试通过。' : '模型已预热。')
  } catch (reason) {
    if (current()) {
      row.message = errorMessage(reason)
      row.failed = true
    }
  } finally {
    if (row.test === controller) {
      row.test = undefined
      if (!current()) row.message = ''
    }
  }
}
function replaceRows(items: ModelConfig[]) {
  rows.value.forEach(invalidateTest)
  rows.value = (items.length || !features.value.manual_models ? items : [empty()]).map(makeRow)
}
function remove(row: Row) {
  invalidateTest(row)
  rows.value = rows.value.filter((item) => item.id !== row.id)
  if (!rows.value.length && features.value.manual_models) rows.value.push(makeRow(empty()))
}
async function add() {
  rows.value.push(makeRow(empty()))
  await nextTick()
  const inputs = props.form.querySelectorAll<HTMLInputElement>('[data-model-name]')
  inputs[inputs.length - 1]?.focus()
}
function apply(selected: string[]) {
  const fetched = candidates.value.map((item) => item.id)
  const incoming = mergeFetched(configs.value, fetched, selected, !builtin.value)
  for (const item of candidates.value) known.set(item.id, item)
  for (const item of incoming) addDetails(item)
  replaceRows(incoming)
  candidates.value = []
}
</script>
<template>
  <div :key="generation" class="form-grid provider-connection">
    <label v-memo="[generation]" :class="{ 'provider-field-wide': types.length === 1 }">
      提供商名称
      <input
        name="name"
        autofocus
        :value="settings.name"
        maxlength="256"
        placeholder="例如 OpenAI 兼容服务"
        required
      />
    </label>
    <label v-if="types.length > 1">
      提供商类型
      <UiSelect
        name="provider_type"
        aria-label="提供商类型"
        :options="typeChoices"
        :model-value="provider.id"
        :disabled="!!settings.provider_type"
        @update:model-value="switchType"
      />
    </label>
    <ProviderFields :key="provider.id" :provider="provider" :settings="settings" />
    <label v-memo="[generation]">
      <span class="field-with-help">
        <span class="field-label">读取超时（秒）</span>
        <span
          class="help-tip"
          tabindex="0"
          :data-tip="
            '连接超时为 ' +
            form.dataset.connectTimeout +
            ' 秒。读取超时为等待首次响应及后续有效输出的最长间隔，收到正文或推理内容时重新计时。'
          "
        >
          ?
        </span>
      </span>
      <input
        name="request_timeout"
        type="number"
        min="30"
        max="7200"
        step="1"
        :value="settings.request_timeout || 600"
        required
      />
    </label>
    <label v-memo="[generation]">
      文本上限（字）
      <input
        name="max_input_chars"
        type="number"
        min="5000"
        max="1000000"
        step="1"
        :value="settings.max_input_chars || 500000"
        required
      />
    </label>
  </div>
  <p v-if="hasSecrets && form.dataset.credentialNotice" class="provider-notice" role="note">
    保存新凭据需要配置权限。{{ form.dataset.credentialNotice }}
  </p>
  <p v-if="edited && settings.secret_names?.length" class="provider-notice" role="note">
    更换账号或连接目标后，请重新输入凭据。原任务仅能使用原绑定。
  </p>
  <div class="model-editor-head">
    <div>
      <span class="field-label">模型 ID 列表</span>
      <p v-if="features.test_model" class="ui-section-description">
        测试会发送简短请求，可能消耗额度。
      </p>
    </div>
    <div class="model-editor-actions">
      <UiButton v-if="features.manual_models" size="small" @click="replaceRows(configs)">
        整理
      </UiButton>
      <UiButton
        v-if="features.verify_account"
        size="small"
        :loading="probe?.action === 'verify'"
        @click="startProbe('verify')"
      >
        验证账号
      </UiButton>
      <UiButton
        v-if="features.fetch_models"
        size="small"
        :loading="probe?.action === 'fetch'"
        data-fetch-models
        @click="startProbe('fetch')"
      >
        拉取模型
      </UiButton>
    </div>
  </div>
  <p v-if="message" class="ui-model-result" :class="{ 'is-error': error }" role="status">
    {{ message }}
  </p>
  <input type="hidden" name="model_configs" data-model-configs :value="JSON.stringify(configs)" />
  <div class="model-editor-summary" data-model-summary>共 {{ configs.length }} 个模型</div>
  <div class="model-editor-table-wrap">
    <table class="model-editor-table">
      <thead>
        <tr>
          <th>模型 ID</th>
          <th v-if="features.reasoning_effort" class="model-effort">思考强度</th>
          <th v-if="features.disable_thinking" class="model-thinking">强制关闭思考</th>
          <th class="right model-actions" :class="{ 'with-warmup': features.warmup_model }">
            操作
          </th>
        </tr>
      </thead>
      <tbody data-model-rows>
        <tr v-if="!rows.length">
          <td colspan="4" class="empty-state compact">请拉取模型并从目录中选择。</td>
        </tr>
        <tr v-for="row in rows" :key="row.id" data-model-row>
          <td>
            <input
              v-model="row.model_name"
              data-model-name
              aria-label="模型 ID"
              :readonly="!features.manual_models"
              maxlength="512"
              placeholder="输入模型 ID"
              @input="renamed(row)"
            />
            <small v-if="describeModel(row.capabilities)" class="model-capabilities">
              {{ describeModel(row.capabilities) }}
            </small>
            <small
              v-if="row.message"
              class="ui-model-result"
              :class="{ 'is-error': row.failed, 'is-pending': row.test }"
              role="status"
            >
              {{ row.message }}
            </small>
          </td>
          <td v-if="features.reasoning_effort">
            <select
              v-model="row.reasoning_effort"
              data-model-reasoning-effort
              aria-label="思考强度"
              :disabled="
                !invalidEffort(row) &&
                (row.force_disable_thinking || availableEfforts(row).length === 1)
              "
              @change="invalidateTest(row)"
            >
              <option v-if="invalidEffort(row)" disabled :value="row.reasoning_effort">
                {{ row.reasoning_effort }}（不支持）
              </option>
              <option v-for="effort in availableEfforts(row)" :key="effort" :value="effort">
                {{ effort || '不设置' }}
              </option>
            </select>
          </td>
          <td v-if="features.disable_thinking">
            <label class="ui-checkbox-label">
              <input
                v-model="row.force_disable_thinking"
                type="checkbox"
                data-model-thinking
                aria-label="强制关闭思考"
                :disabled="!canDisable(row) && !row.force_disable_thinking"
                @change="invalidateTest(row)"
              />
              <span>关闭思考</span>
            </label>
          </td>
          <td>
            <div class="task-actions">
              <UiButton
                v-if="features.warmup_model"
                size="small"
                :loading="!!row.test && row.action === 'warmup'"
                :disabled="!!row.test"
                @click="run(row, 'warmup')"
              >
                预热
              </UiButton>
              <UiButton
                v-if="features.test_model"
                size="small"
                :loading="!!row.test && row.action === 'test'"
                :disabled="!!row.test"
                @click="run(row, 'test')"
              >
                测试
              </UiButton>
              <UiButton size="small" variant="danger" @click="remove(row)">移除</UiButton>
            </div>
          </td>
        </tr>
      </tbody>
    </table>
  </div>
  <UiButton v-if="features.manual_models" size="small" class="ui-model-add" @click="add">
    ＋ 添加模型
  </UiButton>
  <p v-if="saveError" class="provider-save-error" role="alert">{{ saveError }}</p>
  <p v-if="saving" class="ui-section-description" role="status">正在保存…</p>
  <ModelPicker
    :items="candidates"
    :current="configs"
    :incremental="!builtin"
    @apply="apply"
    @close="candidates = []"
  />
</template>
