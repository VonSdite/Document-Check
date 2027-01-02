<script setup lang="ts">
import { onBeforeUnmount, ref, watch } from 'vue'
import { showToast } from './toast'
import UiIcon from './UiIcon.vue'
defineOptions({ inheritAttrs: false })
const props = defineProps<{
  value: string
  attributes: Record<string, string>
  loadSaved?: (signal: AbortSignal) => Promise<string>
}>()
const value = ref(props.value)
const visible = ref(false)
const revealed = ref<string>()
let pending: AbortController | undefined

function hide() {
  pending?.abort()
  pending = undefined
  revealed.value = undefined
  visible.value = false
}

async function toggle() {
  if (visible.value || pending) return hide()
  if (!props.loadSaved || value.value) {
    visible.value = true
    return
  }
  const controller = new AbortController()
  pending = controller
  try {
    const secret = await props.loadSaved(
      AbortSignal.any([controller.signal, AbortSignal.timeout(15000)]),
    )
    if (controller.signal.aborted) return
    revealed.value = secret
    visible.value = true
  } catch {
    if (!controller.signal.aborted) showToast('无法查看凭据，请刷新页面后重试。', 'error')
  } finally {
    if (pending === controller) pending = undefined
  }
}

watch(() => props.loadSaved, hide)
watch(value, () => {
  if (pending || (props.loadSaved && !value.value)) hide()
})
onBeforeUnmount(hide)
</script>
<template>
  <div class="password-field" :class="{ 'is-visible': visible }">
    <input
      v-show="revealed === undefined"
      v-bind="attributes"
      v-model="value"
      :aria-label="revealed === undefined ? attributes['aria-label'] : undefined"
      :class="{ 'has-saved-secret': loadSaved && !value && !visible }"
      :type="visible && revealed === undefined ? 'text' : 'password'"
    />
    <input
      v-if="revealed !== undefined"
      type="text"
      readonly
      autocomplete="off"
      :aria-label="attributes['aria-label']"
      :value="revealed"
    />
    <button
      class="password-toggle"
      type="button"
      :aria-label="visible ? '隐藏密码' : '显示密码'"
      :aria-pressed="visible"
      @click="toggle"
    >
      <UiIcon name="eye" />
    </button>
  </div>
</template>
