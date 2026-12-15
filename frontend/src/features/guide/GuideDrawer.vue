<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { request } from '@/api/client'
import { UiButton, UiDialog } from '@/components/ui'

const props = defineProps<{ url: string }>()
const open = ref(false)
const status = ref<'loading' | 'ready' | 'error'>('loading')
const content = ref<HTMLElement>()
let controller: AbortController | undefined

async function load() {
  controller?.abort()
  const active = new AbortController()
  controller = active
  status.value = 'loading'
  try {
    const url = new URL(props.url, window.location.href)
    url.searchParams.set('fragment', '1')
    const response = await request(url, {
      signal: AbortSignal.any([active.signal, AbortSignal.timeout(30_000)]),
    })
    if (!response.ok || response.redirected) throw new Error()
    const html = await response.text()
    if (active.signal.aborted || controller !== active) return
    const article = new DOMParser()
      .parseFromString(html, 'text/html')
      .querySelector('[data-guide-article]')
    if (!article || !content.value) throw new Error()
    content.value.replaceChildren(article)
    status.value = 'ready'
  } catch {
    if (!active.signal.aborted && controller === active) status.value = 'error'
  }
}

function show(event: MouseEvent) {
  if (event.target instanceof Element && event.target.closest('[data-open-guide]'))
    open.value = true
}
watch(open, (value) => {
  if (!value) controller?.abort()
  else if (status.value !== 'ready') void load()
})
onMounted(() => document.addEventListener('click', show))
onBeforeUnmount(() => {
  controller?.abort()
  document.removeEventListener('click', show)
})
</script>

<template>
  <UiDialog v-model:open="open" placement="right" title="使用指南" class="guide-drawer">
    <p v-if="status === 'loading'" role="status">正在加载操作说明…</p>
    <div v-else-if="status === 'error'" role="alert">
      <p>操作说明加载失败，请重试或打开完整指南。</p>
      <UiButton size="small" @click="load">重新加载</UiButton>
    </div>
    <div ref="content" />
    <template #footer="{ close }">
      <a class="guide-link" :href="url" target="_blank" rel="noopener">在新窗口查看完整指南 ↗</a>
      <UiButton size="small" @click="close">返回操作</UiButton>
    </template>
  </UiDialog>
</template>
