<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { request } from '@/api/client'
import { UiButton, UiDialog } from '@/components/ui'

interface Evidence {
  label: string
  url: string
  pdf: string
  others: string
}

const open = ref(false)
const choices = ref<Evidence[]>([])
const index = ref(0)
const current = computed(() => choices.value[index.value])
const candidates = ref(false)
const conclusion = ref('')
const original = ref(false)
const zoom = ref(100)
const preview = ref('')
const error = ref('')
const source = computed(() => {
  if (!open.value || !current.value) return ''
  return original.value ? current.value.pdf : current.value.url
})

function select(next: number) {
  index.value = next
  original.value = !current.value?.url
}

function show(event: MouseEvent) {
  if (!(event.target instanceof Element)) return
  const button = event.target.closest<HTMLElement>('[data-image-evidence]')
  if (!button?.dataset.imageEvidence) return
  choices.value = JSON.parse(button.dataset.imageEvidence)
  candidates.value = button.dataset.imageCandidates === '1'
  conclusion.value =
    button.closest('.report-field')?.querySelector('.report-cell-text')?.textContent?.trim() || ''
  select(0)
  open.value = true
}

watch(source, async (url, _, onCleanup) => {
  zoom.value = 100
  preview.value = ''
  error.value = ''
  if (!url) return
  const controller = new AbortController()
  const timer = window.setTimeout(() => controller.abort(), 30000)
  let blobUrl = ''
  onCleanup(() => {
    controller.abort()
    clearTimeout(timer)
    if (blobUrl) URL.revokeObjectURL(blobUrl)
  })
  try {
    const response = await request(url, { signal: controller.signal })
    if (!response.ok || !response.headers.get('Content-Type')?.startsWith('image/'))
      throw new Error()
    const blob = await response.blob()
    if (source.value !== url || controller.signal.aborted) return
    blobUrl = URL.createObjectURL(blob)
    preview.value = blobUrl
  } catch {
    if (source.value === url) error.value = '加载失败，请确认文件仍可访问，或切换图片和原页查看。'
  } finally {
    clearTimeout(timer)
  }
})
onMounted(() => document.addEventListener('click', show))
onBeforeUnmount(() => document.removeEventListener('click', show))
</script>

<template>
  <UiDialog v-model:open="open" title="图片核实" placement="right" class="image-review">
    <section v-if="current" class="image-review-body">
      <div v-if="conclusion" class="image-conclusion">{{ conclusion }}</div>
      <p v-if="candidates" class="image-hint">定位信息有限，请逐图核实候选图片。</p>
      <div v-if="choices.length > 1" class="image-actions">
        <UiButton size="small" :disabled="index === 0" @click="select(index - 1)">上一张</UiButton>
        <span>{{ index + 1 }} / {{ choices.length }}</span>
        <UiButton size="small" :disabled="index + 1 === choices.length" @click="select(index + 1)">
          下一张
        </UiButton>
      </div>
      <strong>{{ current.label }}</strong>
      <small v-if="current.others">相同图片还出现在第 {{ current.others }} 页</small>
      <div class="image-actions">
        <UiButton
          size="small"
          :variant="original ? 'secondary' : 'primary'"
          :disabled="!current.url"
          :aria-pressed="!original"
          @click="original = false"
        >
          检查图片
        </UiButton>
        <UiButton
          size="small"
          :variant="original ? 'primary' : 'secondary'"
          :disabled="!current.pdf"
          :aria-pressed="original"
          @click="original = true"
        >
          PDF 原页
        </UiButton>
        <UiButton size="small" :disabled="zoom <= 50" @click="zoom -= 25">缩小</UiButton>
        <UiButton size="small" aria-label="重置缩放" @click="zoom = 100">{{ zoom }}%</UiButton>
        <UiButton size="small" :disabled="zoom >= 400" @click="zoom += 25">放大</UiButton>
      </div>
      <p v-if="error" role="alert">{{ error }}</p>
      <div v-else-if="preview" class="image-viewport" tabindex="0" aria-label="图片预览">
        <img
          :key="preview"
          :src="preview"
          :alt="current.label"
          :style="{ width: zoom + '%' }"
          @error="error = '浏览器无法显示此图片，请尝试查看 PDF 原页。'"
        />
      </div>
      <p v-else role="status">正在加载图片…</p>
    </section>
  </UiDialog>
</template>

<style scoped>
.image-review.ui-dialog--right {
  width: min(92vw, 68rem);
  max-width: 100vw;
}
.image-review-body {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: var(--space-3);
  overflow-wrap: anywhere;
}
.image-hint {
  color: var(--warning);
}
.image-conclusion {
  background: var(--surface-soft);
  border-radius: var(--radius-control);
  padding: var(--space-3);
  max-height: 15vh;
  overflow: auto;
  white-space: pre-line;
}
.image-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--space-2);
}
.image-viewport {
  max-height: 62vh;
  overflow: auto;
  border: 1px solid var(--border);
}
.image-viewport img {
  display: block;
  max-width: none;
  height: auto;
  margin: auto;
}
:global(.image-coverage) {
  margin-top: var(--space-3);
  padding: var(--space-3);
  background: var(--surface-soft);
  border-radius: var(--radius-control);
  overflow-wrap: anywhere;
}
:global(.image-coverage summary) {
  cursor: pointer;
  padding: var(--space-2);
}
:global(.image-coverage p) {
  margin: var(--space-2);
  color: var(--muted);
}
</style>
