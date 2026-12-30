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
const addLabel = computed(() => {
  if (!props.multiple) return '更换文件'
  if (props.independent) return '继续添加文件'
  return files.value.length > 1 ? '添加' : '添加文件'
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
    :class="{ 'is-dragging': dragging, 'is-batch': independent && files.length > 1 }"
    @dragover.prevent="dragging = true"
    @dragleave="dragging = false"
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
      </span>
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
          <UiIcon v-else name="upload" :size="17" />
          <span v-if="files.length">{{ addLabel }}</span>
          <span v-else class="ui-file-summary">
            <span>
              <strong>选择文件</strong>
              或拖入此处
            </span>
            <small>
              {{
                independent && multiple
                  ? '可多选，独立检查'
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
          {{ independent ? '清空全部' : '清空' }}
        </UiButton>
      </div>
    </div>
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
    <small v-if="notice" role="status" class="ui-file-notice">{{ notice }}</small>
  </div>
</template>
