<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { request } from '@/api/client'
import { UiButton, UiDialog, UiSelect } from '@/components/ui'

interface Option {
  value: string
  label: string
}
interface Scope {
  check: string
  method: string
  version: string
  target: string
  count: number
  shared: string[]
  name: string
  rules: number[]
  compare: boolean
  profile: string
  task_type: string
}
interface Preview extends Scope {
  groups: Option[]
  models: Option[]
  modelsUrl: string
  options: Option[]
  selected: string
  active: string
  paths: string[]
  excluded: number
  token: string
  topics: Record<string, string>
}
interface RecordItem {
  id: number
  name: string
  created: string
  status: 'running' | 'failed' | 'completed'
}
interface Analysis extends RecordItem, Scope {
  model: string
  error: string
  topics: string[]
  report?: {
    summary: string
    risk: string
    tests: string
    changes: { path: string; before: string; after: string; reason: string; status: string }[]
  }
}
const props = defineProps<{ config: Record<string, string> }>()
const config = props.config
const endpoint = config.ruleAnalysis!
const open = ref(false)
const busy = ref(false)
const view = ref<'preview' | 'history' | 'detail'>('preview')
const selected = ref<number[]>([])
const ids = ref<number[] | null>(null)
const preview = ref<Preview>()
const history = ref<RecordItem[]>([])
const detail = ref<Analysis>()
const model = ref('')
const topics = ref<string[]>([])
const error = ref('')
const notice = ref('')
const status = { running: '分析中', failed: '失败', completed: '已完成' }
const scopeLabel = computed(() =>
  ids.value ? '已选 ' + ids.value.length + ' 条规则' : '筛选结果 · 共 ' + config.total + ' 条规则',
)
const editUrl = computed(() => {
  const row = detail.value
  if (!row) return ''
  const doc = row.task_type === 'document_check'
  const url = new URL((doc ? config.itemsUrl : config.settingsUrl)!, location.href)
  if (doc) url.searchParams.set('profile_id', row.profile)
  url.hash = 'check-item-' + row.check
  return url.href
})
let active: AbortController | undefined
let timer: number | undefined
function stop() {
  active?.abort()
  window.clearTimeout(timer)
  busy.value = false
}
async function load<T>(suffix: string, body: unknown, apply: (data: T) => void) {
  stop()
  const controller = new AbortController()
  active = controller
  busy.value = true
  error.value = ''
  notice.value = ''
  try {
    const response = await request(endpoint + suffix, {
      signal: AbortSignal.any([controller.signal, AbortSignal.timeout(30000)]),
      ...(body
        ? {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body),
          }
        : {}),
    })
    if (!response.headers.get('content-type')?.includes('application/json'))
      throw new Error('请确认管理员登录状态后重试。')
    const data = await response.json()
    if (!response.ok) throw new Error(data.error || '读取失败，请重试。')
    if (!controller.signal.aborted) apply(data)
  } catch (e) {
    if (!controller.signal.aborted)
      error.value =
        e instanceof Error && !(e instanceof TypeError) ? e.message : '请求失败，请检查网络后重试。'
  } finally {
    if (active === controller) busy.value = false
  }
}
function scope() {
  return {
    ids: ids.value,
    rule_keyword: config.keyword,
    rule_status: config.status,
    rule_task_type: config.function,
    profile_id: config.profile,
    settings: config.adminSettings === '1',
  }
}
function configure(check?: string, version?: string, compare = false) {
  view.value = 'preview'
  preview.value = undefined
  load<Preview>('', { action: 'preview', ...scope(), check, version, compare }, (data) => {
    preview.value = data
    if (!data.models.some((m) => m.value === model.value)) model.value = data.models[0]?.value || ''
    topics.value = Object.keys(data.topics || {})
  })
}
function begin(rows: number[] | null) {
  ids.value = rows
  open.value = true
  configure()
}
function records() {
  open.value = true
  view.value = 'history'
  history.value = []
  load<{ history: RecordItem[] }>('', null, (data) => {
    history.value = data.history
  })
}
function show(id: number) {
  view.value = 'detail'
  if (detail.value?.id !== id) detail.value = undefined
  load<Analysis>('?id=' + id, null, (data) => {
    detail.value = data
    if (data.status === 'running') timer = window.setTimeout(() => show(id), 2000)
  })
}
function start() {
  const p = preview.value
  if (!p || busy.value) return
  load<{ id: number }>(
    '',
    {
      ...scope(),
      action: 'start',
      check: p.check,
      version: p.selected,
      compare: p.compare,
      token: p.token,
      model: model.value,
      topics: topics.value,
    },
    (data) => show(data.id),
  )
}
function boxes() {
  return Array.from(document.querySelectorAll<HTMLInputElement>('[data-analysis-rule]'))
}
function sync(event?: Event) {
  const all = document.querySelector<HTMLInputElement>('[data-analysis-all]')
  const rows = boxes()
  if (all && event?.target === all)
    rows.forEach((el) => {
      el.checked = all.checked
    })
  selected.value = rows.filter((el) => el.checked).map((el) => Number(el.dataset.analysisRule))
  if (all) {
    all.disabled = !rows.length
    all.checked = !!rows.length && selected.value.length === rows.length
    all.indeterminate = !!selected.value.length && !all.checked
  }
}
function click(event: MouseEvent) {
  const id =
    event.target instanceof Element
      ? event.target.closest<HTMLElement>('[data-analyze-one]')?.dataset.analyzeOne
      : null
  if (id) begin([Number(id)])
}
async function copy(value: string) {
  try {
    await navigator.clipboard.writeText(value)
    notice.value = '已复制修改草稿'
  } catch {
    notice.value = '浏览器未允许复制，请选中草稿手动复制。'
  }
}
function download() {
  const d = detail.value
  if (!d?.report) return
  const r = d.report
  const lines = [
    'AI 检查项优化报告',
    d.name,
    d.created,
    d.model,
    d.method,
    d.version,
    '优化目标 ' + d.target,
    '规则编号 ' + d.rules.join('、'),
    d.topics.join('、'),
    '分析摘要',
    r.summary,
    '风险',
    r.risk,
    '回归验证',
    r.tests,
    ...r.changes.flatMap((c) => [
      c.path + ' · ' + c.status,
      c.reason,
      '原文',
      c.before,
      '建议',
      c.after,
    ]),
  ]
  const a = document.createElement('a')
  a.href = URL.createObjectURL(new Blob([lines.join('\n\n')], { type: 'text/plain;charset=utf-8' }))
  a.download = '检查项优化报告-' + d.id + '.txt'
  a.click()
  window.setTimeout(() => URL.revokeObjectURL(a.href), 1000)
}
watch(open, (value) => {
  if (!value) stop()
})
onMounted(() => {
  sync()
  document.addEventListener('change', sync)
  document.addEventListener('click', click)
})
onBeforeUnmount(() => {
  stop()
  document.removeEventListener('change', sync)
  document.removeEventListener('click', click)
})
</script>

<template>
  <div class="analysis-tools">
    <UiButton variant="primary" :disabled="!Number(config.total)" @click="begin(null)">
      AI 分析筛选结果
    </UiButton>
    <UiButton :disabled="!selected.length" @click="begin([...selected])">
      分析已选（{{ selected.length }}）
    </UiButton>
    <UiButton variant="ghost" @click="records">分析记录</UiButton>
  </div>
  <UiDialog
    v-model:open="open"
    placement="right"
    class="analysis-dialog"
    :title="view === 'history' ? '最近 50 条分析记录' : 'AI 检查项优化分析'"
  >
    <div class="analysis-body">
      <p v-if="error" role="alert" class="error">{{ error }}</p>
      <p v-if="busy && !(view === 'detail' && detail)" role="status">正在读取…</p>
      <template v-if="view === 'preview' && preview">
        <p class="scope">
          {{ scopeLabel }} · 按检查项分别分析
          <span v-if="preview.excluded">
            ，已排除 {{ preview.excluded }} 条缺少有效终审或检查项的规则
          </span>
        </p>
        <template v-if="preview.groups.length">
          <label>
            检查项
            <UiSelect
              name="analysis-check"
              :model-value="preview.check"
              :options="preview.groups"
              :disabled="busy"
              @update:model-value="configure($event)"
            />
          </label>
          <label>
            样本版本
            <UiSelect
              name="analysis-version"
              :model-value="preview.selected"
              :options="preview.options"
              :disabled="busy"
              @update:model-value="configure(preview.check, $event)"
            />
          </label>
          <label
            v-if="preview.selected !== preview.active && preview.selected !== 'unknown'"
            class="choice"
          >
            <input
              type="checkbox"
              :checked="preview.compare"
              :disabled="busy"
              @change="configure(preview.check, preview.selected, !preview.compare)"
            />
            对比历史版本，针对当前版本给出建议
          </label>
          <p v-if="!preview.count" class="warning">
            此版本没有有效审核依据，请切换样本版本或调整筛选条件。
          </p>
          <p v-if="preview.selected === 'unknown'" class="warning">
            原检查配置缺少版本快照，分析将参考当前配置。
          </p>
          <section class="panel-box">
            <strong>优化目标 · {{ preview.method }} {{ preview.target }}</strong>
            <p>{{ preview.count }} 份审核依据，涉及 {{ preview.rules.length }} 条规则</p>
            <details v-if="preview.paths.length">
              <summary>查看目标文件（{{ preview.paths.length }}）</summary>
              <p v-for="file in preview.paths" :key="file">{{ file }}</p>
            </details>
            <p v-if="preview.shared.length">当前引用方案 · {{ preview.shared.join('、') }}</p>
          </section>
          <label v-if="preview.models.length">
            分析模型
            <UiSelect
              v-model="model"
              name="analysis-model"
              :options="preview.models"
              :disabled="busy"
            />
          </label>
          <p v-else>
            暂无可用模型。
            <a :href="preview.modelsUrl" target="_blank" rel="noopener">前往模型管理</a>
          </p>
          <fieldset :disabled="busy">
            <legend>分析重点</legend>
            <label v-for="(text, key) in preview.topics" :key="key" class="choice">
              <input v-model="topics" type="checkbox" :value="key" />
              {{ text }}
            </label>
          </fieldset>
          <p class="muted">
            提交会将相关检查指令、参考资料、误报摘录和审核意见发送给所选模型。请确认资料可发送至该服务。分析结果仅供人工审核。
          </p>
        </template>
        <p v-else>当前范围没有可分析的误报规则，请核对终审依据和检查项。</p>
      </template>
      <template v-if="view === 'history'">
        <p v-if="!busy && !history.length && !error">暂无分析记录。</p>
        <button
          v-for="row in history"
          :key="row.id"
          type="button"
          class="panel-box record"
          @click="show(row.id)"
        >
          <strong>{{ row.name }}</strong>
          <span>{{ status[row.status] }} · {{ row.created }}</span>
        </button>
      </template>
      <template v-if="view === 'detail' && detail">
        <section class="panel-box">
          <strong>{{ detail.name }} · {{ status[detail.status] }}</strong>
          <p>{{ detail.model }} · {{ detail.created }}</p>
          <p>{{ detail.version }} → {{ detail.method }} {{ detail.target }}</p>
          <details>
            <summary>分析范围 · {{ detail.rules.length }} 条规则</summary>
            <p>规则编号 {{ detail.rules.join('、') }}</p>
            <p>{{ detail.topics.join('、') }}</p>
            <p v-if="detail.shared.length">分析时引用方案 · {{ detail.shared.join('、') }}</p>
          </details>
        </section>
        <p v-if="detail.status === 'running'" role="status">
          模型正在分析，可关闭窗口，稍后从“分析记录”查看结果。
        </p>
        <p v-if="detail.error" role="alert" class="error">{{ detail.error }}</p>
        <template v-if="detail.report">
          <section>
            <h3>分析摘要</h3>
            <p>{{ detail.report.summary }}</p>
          </section>
          <section v-if="detail.report.risk">
            <h3>风险评估</h3>
            <p>{{ detail.report.risk }}</p>
          </section>
          <section v-if="detail.report.tests">
            <h3>回归验证与正反例</h3>
            <p>{{ detail.report.tests }}</p>
          </section>
          <h3>修改建议（{{ detail.report.changes.length }}）</h3>
          <article v-for="(change, index) in detail.report.changes" :key="index" class="panel-box">
            <strong>{{ change.path }} · {{ change.status }}</strong>
            <p>{{ change.reason }}</p>
            <p v-if="change.status === '原文未核实'" class="warning">
              文件或引文与分析版本不符，请先核实。
            </p>
            <div :class="{ comparison: change.before }">
              <div v-if="change.before" class="before">
                <strong>原始内容</strong>
                <p>{{ change.before }}</p>
              </div>
              <div class="after">
                <strong>建议草稿</strong>
                <p>{{ change.after }}</p>
              </div>
            </div>
            <UiButton
              v-if="change.status !== '原文未核实'"
              size="small"
              @click="copy(change.after)"
            >
              复制草稿
            </UiButton>
          </article>
          <p class="muted">请核对当前版本及引用方案，修改后用误报样本和真实问题验证。</p>
          <a :href="editUrl" target="_blank" rel="noopener">查看当前检查项</a>
        </template>
      </template>
    </div>
    <template #footer>
      <span v-if="notice" role="status">{{ notice }}</span>
      <UiButton v-if="view !== 'history'" @click="records">分析记录</UiButton>
      <UiButton
        v-if="view === 'preview' && (error || !preview?.models.length)"
        :disabled="busy"
        @click="configure()"
      >
        刷新
      </UiButton>
      <UiButton
        v-if="view === 'preview'"
        variant="primary"
        :loading="busy"
        :disabled="!preview?.count || !model || !topics.length"
        @click="start"
      >
        开始分析
      </UiButton>
      <UiButton v-if="view === 'detail' && detail?.report" variant="primary" @click="download">
        导出报告
      </UiButton>
    </template>
  </UiDialog>
</template>

<style scoped>
.analysis-tools {
  display: flex;
  gap: var(--space-2);
  flex-wrap: wrap;
  margin: var(--space-3) 0;
}
.analysis-dialog.ui-dialog {
  width: min(780px, 100vw);
}
.analysis-body,
.panel-box,
fieldset,
.analysis-body label {
  display: grid;
  gap: var(--space-3);
  min-width: 0;
  overflow-wrap: anywhere;
}
.analysis-body {
  gap: var(--space-4);
  line-height: 1.65;
}
.analysis-body p,
.analysis-body h3 {
  white-space: pre-wrap;
  margin: 0;
}
.analysis-body h3 {
  font-size: var(--text-section);
  margin-bottom: var(--space-1);
}
.panel-box,
fieldset,
.scope,
.warning,
.error,
.before,
.after {
  border-radius: var(--radius-control);
  padding: var(--space-3);
}
.panel-box,
fieldset {
  border: 1px solid var(--border);
  background: var(--surface-soft);
}
.scope {
  background: var(--selected);
}
.record {
  color: var(--text);
  text-align: left;
  height: auto;
  cursor: pointer;
}
.record:hover {
  border-color: var(--link);
}
.record span {
  color: var(--muted);
}
.analysis-body .choice {
  display: flex;
  align-items: center;
  gap: var(--space-2);
}
.analysis-body input[type='checkbox'] {
  width: auto;
  flex: none;
}
.analysis-body summary {
  cursor: pointer;
  color: var(--link);
}
.comparison {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: var(--space-2);
}
.before {
  background: var(--input);
}
.after {
  background: var(--success-surface);
}
.after strong {
  color: var(--success);
}
.warning {
  background: var(--warning-surface);
  color: var(--warning);
}
.error {
  background: var(--danger-surface);
  color: var(--danger);
}
@media (max-width: 600px) {
  .comparison {
    grid-template-columns: 1fr;
  }
}
</style>
