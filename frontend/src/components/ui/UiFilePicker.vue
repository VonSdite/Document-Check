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
const files = ref<File[]>([])
const notice = ref('')
const dragging = ref(false)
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
  <div
    class="form-field multi-file-field ui-file-picker"
    :class="{ 'is-dragging': dragging }"
    @dragover.prevent="dragging = true"
    @dragleave="dragging = false"
    @drop.prevent="drop"
  >
    <span class="field-label">
      {{ label }}
      <span v-if="help" class="help-tip" tabindex="0" :aria-label="help" :data-tip="help">?</span>
    </span>
    <div v-if="files.length" class="ui-file-list" data-file-list>
      <div v-for="(file, index) in files" :key="fileIdentity(file)" class="ui-file-row">
        <UiIcon name="document" :size="18" />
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
    <div class="ui-file-drop" :class="{ 'has-files': files.length }">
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
        <UiIcon v-if="files.length" :name="multiple ? 'plus' : 'upload'" :size="16" />
        <svg v-else class="ui-upload-glyph" viewBox="0 0 40 40" aria-hidden="true" fill="none">
          <rect
            x="6"
            y="6"
            width="23"
            height="29"
            rx="4"
            transform="rotate(-12 17 20)"
            fill="currentColor"
            opacity=".15"
          />
          <path
            d="M16 4h9l9 9v19a4 4 0 0 1-4 4H16a4 4 0 0 1-4-4V8a4 4 0 0 1 4-4Z"
            fill="var(--surface)"
            stroke="currentColor"
            stroke-width="1.6"
          />
          <path
            d="M25 5v5a3 3 0 0 0 3 3h5M23 29V18m-4 4 4-4 4 4"
            stroke="currentColor"
            stroke-width="1.8"
            stroke-linecap="round"
            stroke-linejoin="round"
          />
        </svg>
        <span v-if="files.length">{{ multiple ? '继续添加文件' : '更换文件' }}</span>
        <span v-else class="ui-file-summary">
          <span>
            <strong>选择文件</strong>
            或拖入此处
          </span>
          <small>
            {{
              independent && multiple
                ? '可多选，每份文档独立检查'
                : accept === '.pdf'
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
        v-if="files.length > 1"
        size="small"
        variant="ghost"
        :aria-label="`清空${label}`"
        @click="assign([])"
      >
        清空全部
      </UiButton>
    </div>
    <small v-if="notice" role="status" class="ui-file-notice">{{ notice }}</small>
  </div>
</template>
