<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import UiButton from './UiButton.vue'
import UiIcon from './UiIcon.vue'
import { acceptsFile, fileIdentity, fileSize, mergeFiles } from './files'
const props = withDefaults(
  defineProps<{
    name: string
    label: string
    accept: string
    multiple?: boolean
    required?: boolean
    limit?: number
    help?: string
    initialFiles?: File[]
  }>(),
  { limit: 0, help: '', initialFiles: () => [] },
)
const emit = defineEmits<{ change: [files: File[]] }>()
const input = ref<HTMLInputElement>()
const files = ref<File[]>([])
const notice = ref('')
const dragging = ref(false)
const formats = computed(() =>
  props.accept
    .split(',')
    .map((value) => value.trim().replace(/^\./, '').toUpperCase())
    .join('、'),
)
const summary = computed(() =>
  files.value.length
    ? `${files.value.length} 个文件 · ${fileSize(files.value.reduce((size, file) => size + file.size, 0))}`
    : '选择或拖入文件',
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
function drop(event: DragEvent) {
  dragging.value = false
  if (event.dataTransfer) select(Array.from(event.dataTransfer.files))
}
onMounted(() => {
  if (props.initialFiles.length) select(props.initialFiles)
})
</script>
<template>
  <div class="form-field multi-file-field ui-file-picker">
    <span class="field-label">
      {{ label }}
      <span v-if="help" class="help-tip" tabindex="0" :data-tip="help">?</span>
    </span>
    <div
      class="ui-file-drop"
      :class="{ 'is-dragging': dragging, 'has-files': files.length }"
      @dragover.prevent="dragging = true"
      @dragleave="dragging = false"
      @drop.prevent="drop"
    >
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
        <UiIcon :name="files.length ? 'document' : 'upload'" />
        <span class="ui-file-summary">
          <strong>{{ summary }}</strong>
          <small v-if="!files.length">
            {{
              accept === '.pdf'
                ? '仅支持 PDF 文档'
                : limit
                  ? `最多 ${limit} 份`
                  : multiple
                    ? '支持多选'
                    : '选择 1 份'
            }}
          </small>
        </span>
      </label>
      <UiButton
        v-if="files.length"
        size="small"
        variant="ghost"
        :aria-label="`清除${label}`"
        @click="assign([])"
      >
        <UiIcon name="close" :size="16" />
      </UiButton>
    </div>
    <div v-if="files.length" class="ui-file-list" data-file-list>
      <div v-for="(file, index) in files" :key="fileIdentity(file)" class="ui-file-row">
        <span :title="file.name">{{ file.name }}</span>
        <small>{{ fileSize(file.size) }}</small>
        <UiButton
          variant="ghost"
          size="small"
          :aria-label="`移除 ${file.name}`"
          @click="assign(files.filter((_, position) => position !== index))"
        >
          <UiIcon name="close" :size="14" />
        </UiButton>
      </div>
    </div>
    <small v-if="notice" role="status" class="ui-file-notice">{{ notice }}</small>
  </div>
</template>
