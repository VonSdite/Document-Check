<script setup lang="ts">
import { computed, nextTick, onMounted, ref } from 'vue'
import UiButton from './UiButton.vue'
import UiIcon from './UiIcon.vue'
import { acceptsFile, fileIdentity, fileSize, mergeFiles } from './files'
const props = withDefaults(
  defineProps<{
    name: string
    label: string
    accept: string
    multiple?: boolean
    independent?: boolean
    required?: boolean
    limit?: number
    help?: string
    initialFiles?: File[]
  }>(),
  { limit: 0, help: '', initialFiles: () => [] },
)
const emit = defineEmits<{ change: [files: File[]] }>()
const input = ref<HTMLInputElement>()
const list = ref<HTMLElement>()
const files = ref<File[]>([])
const rows = computed(() =>
  files.value.map((file) => {
    const dot = file.name.lastIndexOf('.')
    return {
      file,
      stem: dot > 0 ? file.name.slice(0, dot) : file.name,
      extension: dot > 0 ? file.name.slice(dot) : '',
    }
  }),
)
const notice = ref('')
const dragging = ref(false)
const hint = computed(() => {
  if (props.independent) return '可多选，独立检查'
  if (props.accept === '.pdf') return '仅支持 PDF 文档'
  if (props.limit) return `最多 ${props.limit} 份`
  return props.multiple ? '支持多选' : '选择 1 份'
})
const formats = computed(() =>
  props.accept
    .split(',')
    .map((value) => value.trim().replace(/^\./, '').toUpperCase())
    .join('、'),
)
function assign(next: File[], message = '') {
  if (!input.value) return
  const transfer = new DataTransfer()
  next.forEach((file) => transfer.items.add(file))
  input.value.files = transfer.files
  input.value.setCustomValidity(next.length || !props.required ? '' : `请选择${props.label}。`)
  files.value = next
  notice.value = message
  emit('change', next)
}
async function remove(event: MouseEvent, index?: number) {
  assign(index === undefined ? [] : files.value.filter((_, position) => position !== index))
  if (event.detail !== 0) return
  await nextTick()
  const buttons = list.value?.querySelectorAll('button')
  const next = buttons?.[Math.min(index ?? 0, buttons.length - 1)]
  ;(next || input.value)?.focus()
}
function select(selected: File[]) {
  const supported = selected.filter((file) => acceptsFile(file, props.accept))
  const rejected = selected.length - supported.length
  const merged = mergeFiles(
    props.multiple || !supported.length ? files.value : [],
    supported,
    props.multiple ? props.limit : 1,
  )
  const messages = []
  if (rejected) messages.push(`${rejected} 个文件格式不支持，已跳过。支持 ${formats.value}。`)
  if (merged.omitted)
    messages.push(`最多选择 ${props.limit || 1} 个文件，已保留前 ${merged.files.length} 个。`)
  assign(merged.files, messages.join(' '))
}
function leave(event: DragEvent) {
  if (
    event.relatedTarget instanceof Node &&
    (event.currentTarget as Element).contains(event.relatedTarget)
  )
    return
  dragging.value = false
}
function drop(event: DragEvent) {
  dragging.value = false
  if (event.dataTransfer?.files.length) select(Array.from(event.dataTransfer.files))
}
onMounted(() => {
  if (props.initialFiles.length) select(props.initialFiles)
})
</script>
<template>
  <div
    class="form-field multi-file-field ui-file-picker"
    :class="{ 'is-dragging': dragging }"
    @dragover.prevent="dragging = true"
    @dragleave="leave"
    @drop.prevent="drop"
  >
    <div class="ui-file-control">
      <span class="field-label">
        {{ label }}
        <span v-if="help" class="help-tip" tabindex="0" :aria-label="help" :data-tip="help">?</span>
        <small v-if="!independent && files.length > 1" class="ui-file-count">
          ({{ files.length }})
        </small>
        <slot />
        <UiButton
          v-if="files.length > 1"
          size="small"
          variant="ghost"
          class="ui-file-clear"
          :aria-label="`清空${label}`"
          @click="remove($event)"
        >
          {{ independent ? '清空全部' : '清空' }}
        </UiButton>
      </span>
      <div class="ui-file-drop">
        <label class="ui-file-trigger">
          <input
            ref="input"
            class="file-input"
            :name="name"
            type="file"
            :accept="accept"
            :multiple="multiple"
            :required="required"
            :aria-label="label"
            @change="select(Array.from(($event.target as HTMLInputElement).files || []))"
          />
          <UiIcon :name="files.length && multiple ? 'plus' : 'upload'" :size="17" />
          <span class="ui-file-summary">
            <span>
              <strong>
                {{ !files.length ? '选择文件' : multiple ? '继续添加文件' : '更换文件' }}
              </strong>
              {{ files.length && !multiple ? '或拖入替换' : '或拖入此处' }}
            </span>
            <small v-if="!files.length">{{ hint }}</small>
          </span>
        </label>
      </div>
    </div>
    <div v-if="files.length" ref="list" class="ui-file-list" data-file-list>
      <div
        v-for="({ file, stem, extension }, index) in rows"
        :key="fileIdentity(file)"
        class="ui-file-row"
      >
        <UiIcon name="document" :size="18" />
        <span class="ui-file-name" :title="file.name">
          <span class="ui-file-stem">{{ stem }}</span>
          <span>{{ extension }}</span>
        </span>
        <small>{{ fileSize(file.size) }}</small>
        <UiButton
          variant="ghost"
          size="small"
          :aria-label="`移除 ${file.name}`"
          @click="remove($event, index)"
        >
          <UiIcon name="close" :size="14" />
        </UiButton>
      </div>
    </div>
    <small v-if="notice" role="status" class="ui-file-notice">{{ notice }}</small>
  </div>
</template>
