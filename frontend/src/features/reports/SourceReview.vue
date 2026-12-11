<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { request } from '@/api/client'
import { UiButton, UiDialog } from '@/components/ui'

interface SourceMatch {
  line: number
  pages: number[]
  before: string
  highlight: string
  after: string
  highlight_truncated: boolean
  page_previews: { page: number; url: string }[]
}
interface SourceResult {
  status: string
  message: string
  filename: string
  excerpt: string
  location: string
  file_type: string
  original_available: boolean
  download_url: string
  more_matches?: boolean
  matches: SourceMatch[]
}

const props = defineProps<{ endpoint: string }>()
const open = ref(false)
const loading = ref(false)
const error = ref('')
const result = ref<SourceResult | null>(null)
const selected = ref<number | null>(null)
const current = computed(() =>
  selected.value === null ? null : result.value?.matches[selected.value],
)
const pageUrl = ref('')
const pageNumber = ref(0)
const pageLoading = ref(false)
const pageError = ref('')
let controller: AbortController | null = null
let pageController: AbortController | null = null
let lastButton: HTMLElement | null = null

function clearPage() {
  pageController?.abort()
  pageController = null
  if (pageUrl.value) URL.revokeObjectURL(pageUrl.value)
  pageUrl.value = ''
  pageNumber.value = 0
  pageError.value = ''
  pageLoading.value = false
}

async function loadSource(button: HTMLElement) {
  controller?.abort()
  clearPage()
  const active = new AbortController()
  controller = active
  lastButton = button
  result.value = null
  selected.value = null
  error.value = ''
  loading.value = true
  open.value = true
  try {
    const url = new URL(props.endpoint, window.location.href)
    url.searchParams.set('result_code', button.dataset.sourceResultCode || '')
    url.searchParams.set('item_id', button.dataset.sourceItemId || '')
    const response = await request(url, {
      signal: AbortSignal.any([active.signal, AbortSignal.timeout(30_000)]),
    })
    if (!response.headers.get('content-type')?.includes('application/json'))
      throw new Error('无法读取原文，请刷新页面后重试。')
    const data = await response.json()
    if (!response.ok) throw new Error(data.error || '无法读取原文，请稍后重试。')
    if (active.signal.aborted || controller !== active) return
    result.value = data as SourceResult
    if (data.status === 'matched' && data.matches.length === 1) selected.value = 0
  } catch (cause) {
    if (!active.signal.aborted && controller === active)
      error.value =
        cause instanceof Error && !(cause instanceof TypeError) && cause.name !== 'TimeoutError'
          ? cause.message
          : '原文读取失败或超时，请稍后重试。'
  } finally {
    if (controller === active) loading.value = false
  }
}

async function showPage(page: { page: number; url: string }) {
  clearPage()
  const active = new AbortController()
  pageController = active
  pageNumber.value = page.page
  pageLoading.value = true
  try {
    const response = await request(page.url, {
      signal: AbortSignal.any([active.signal, AbortSignal.timeout(30_000)]),
    })
    if (!response.ok || !response.headers.get('content-type')?.includes('image/png')) {
      const data = response.headers.get('content-type')?.includes('application/json')
        ? await response.json()
        : {}
      throw new Error(data.error || 'PDF 原页暂时无法查看，请下载原文件核实。')
    }
    const blob = await response.blob()
    if (active.signal.aborted || pageController !== active) return
    pageUrl.value = URL.createObjectURL(blob)
  } catch (cause) {
    if (!active.signal.aborted && pageController === active)
      pageError.value =
        cause instanceof Error && !(cause instanceof TypeError) && cause.name !== 'TimeoutError'
          ? cause.message
          : 'PDF 原页读取失败或超时，请重新点击查看。'
  } finally {
    if (pageController === active) pageLoading.value = false
  }
}

function clicked(event: MouseEvent) {
  const button =
    event.target instanceof Element
      ? event.target.closest<HTMLElement>('[data-source-review]')
      : null
  if (button?.closest('[data-task-detail]')) {
    event.preventDefault()
    void loadSource(button)
  }
}

watch(selected, clearPage)
watch(open, (value) => {
  if (!value) {
    controller?.abort()
    controller = null
    loading.value = false
    result.value = null
    clearPage()
  }
})
onMounted(() => document.addEventListener('click', clicked))
onBeforeUnmount(() => {
  controller?.abort()
  clearPage()
  document.removeEventListener('click', clicked)
})
</script>

<template>
  <UiDialog v-model:open="open" title="核实原文" placement="right" class="source-review-dialog">
    <div class="source-review" :aria-busy="loading">
      <p v-if="loading" role="status">正在定位原文…</p>
      <div v-else-if="error" role="alert" class="source-review-error">
        <p>{{ error }}</p>
        <UiButton v-if="lastButton" size="small" @click="loadSource(lastButton)">重新加载</UiButton>
      </div>
      <template v-else-if="result">
        <div class="source-review-meta">
          <strong>{{ result.filename }}</strong>
          <p v-if="result.location" class="muted">报告位置：{{ result.location }}</p>
          <a v-if="result.download_url" :href="result.download_url">下载原文件</a>
          <p v-else class="muted">原文件已清理或缺失。</p>
        </div>
        <p class="source-review-message" role="status">{{ result.message }}</p>
        <details v-if="result.excerpt" class="source-review-quote">
          <summary>报告中的原文摘录</summary>
          <p>{{ result.excerpt }}</p>
        </details>
        <div
          v-if="result.matches.length && result.status !== 'matched'"
          class="source-review-candidates"
        >
          <p>选择需要核实的位置：</p>
          <UiButton
            v-for="(match, index) in result.matches"
            :key="index"
            class="source-review-candidate"
            :aria-pressed="selected === index"
            @click="selected = index"
          >
            <span>
              {{ index + 1 }} ·
              {{
                match.pages.length
                  ? `第 ${match.pages.join('、')} 页`
                  : `抽取文本第 ${match.line} 行`
              }}
            </span>
            <span>{{ match.before.slice(-55) }}{{ match.highlight.slice(0, 85) }}</span>
          </UiButton>
          <p v-if="result.more_matches" class="muted">
            匹配位置较多，当前展示前 {{ result.matches.length }} 处，请下载原文件核实完整范围。
          </p>
        </div>
        <section v-if="current" class="source-review-context" aria-label="抽取文本上下文">
          <h3>抽取文本</h3>
          <p class="muted">
            {{
              current.pages.length
                ? `PDF 第 ${current.pages.join('、')} 页`
                : `抽取文本第 ${current.line} 行`
            }}
            · 保留文字与上下文，版式以原文件为准。
          </p>
          <div class="source-review-text">
            <span>{{ current.before }}</span>
            <mark>{{ current.highlight }}</mark>
            <span v-if="current.highlight_truncated" class="muted">…（长摘录已折叠）…</span>
            <span>{{ current.after }}</span>
          </div>
          <div v-if="current.page_previews.length" class="source-review-page-actions">
            <UiButton
              v-for="page in current.page_previews"
              :key="page.page"
              size="small"
              @click="showPage(page)"
            >
              查看 PDF 第 {{ page.page }} 页
            </UiButton>
          </div>
          <p v-else-if="result.file_type === 'pdf' && !current.pages.length" class="muted">
            该片段没有可核实的 PDF 页码，可下载原文件查看。
          </p>
        </section>
        <section v-if="pageNumber" class="source-review-page" aria-label="PDF 原页">
          <h3>PDF 原页 · 第 {{ pageNumber }} 页</h3>
          <p v-if="pageLoading" role="status">正在加载原页…</p>
          <p v-else-if="pageError" role="alert" class="source-review-error">{{ pageError }}</p>
          <template v-else-if="pageUrl">
            <a :href="pageUrl" target="_blank" rel="noopener">打开大图</a>
            <img :src="pageUrl" :alt="`PDF 原页，第 ${pageNumber} 页`" />
          </template>
        </section>
      </template>
    </div>
  </UiDialog>
</template>

<style scoped>
.source-review {
  display: grid;
  gap: var(--space-4);
  min-width: 0;
}
.source-review p {
  margin: 0;
}
.source-review h3 {
  margin: 0;
  font-size: var(--text-section);
}
.source-review-meta,
.source-review-context,
.source-review-page,
.source-review-candidates {
  display: grid;
  gap: var(--space-3);
  min-width: 0;
}
.source-review-meta,
.source-review-quote {
  overflow-wrap: anywhere;
}
.source-review-message {
  padding: var(--space-3);
  background: var(--selected);
  border-radius: var(--radius-control);
}
.source-review-quote p,
.source-review-text {
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  line-height: 1.8;
}
.source-review-text {
  padding: var(--space-4);
  background: var(--surface-soft);
  border: 1px solid var(--border);
  border-radius: var(--radius-control);
}
.source-review-text mark {
  background: var(--warning-surface);
  color: var(--warning);
  box-shadow: 0 1px 0 var(--warning);
}
.source-review-candidate {
  display: grid;
  justify-items: start;
  text-align: left;
  white-space: normal;
  height: auto;
  overflow-wrap: anywhere;
}
.source-review-candidate[aria-pressed='true'] {
  background: var(--selected);
  border-color: var(--link);
}
.source-review-candidate span:last-child {
  color: var(--muted);
  font-size: var(--text-sm);
}
.source-review-error {
  color: var(--danger);
}
.source-review-page-actions {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-2);
}
.source-review-page img {
  width: 100%;
  height: auto;
  border: 1px solid var(--border);
}
</style>
