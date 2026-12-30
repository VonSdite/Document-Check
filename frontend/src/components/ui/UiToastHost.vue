<script setup lang="ts">
import { onBeforeUnmount, onMounted, shallowRef, watch } from 'vue'
import { notifications, dismissToast } from './toast'
const host = shallowRef<Element>(document.body)
function syncLayer() {
  host.value =
    document.activeElement?.closest('dialog[open]') ||
    Array.from(document.querySelectorAll('dialog[open]')).at(-1) ||
    document.body
}
watch(() => notifications.length, syncLayer)
onMounted(() => {
  document.addEventListener('close', syncLayer, true)
  document.addEventListener('focusin', syncLayer)
})
onBeforeUnmount(() => {
  document.removeEventListener('close', syncLayer, true)
  document.removeEventListener('focusin', syncLayer)
})
</script>
<template>
  <Teleport :to="host">
    <div class="flash-stack" aria-live="polite" aria-atomic="true">
      <button
        v-for="item in notifications"
        :key="item.id"
        type="button"
        class="flash"
        :class="item.category"
        @click="dismissToast(item.id)"
      >
        {{ item.message }}
      </button>
    </div>
  </Teleport>
</template>
