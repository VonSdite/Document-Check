<script setup lang="ts">
import { computed, nextTick, onMounted, ref, watch } from 'vue'
import { UiButton, UiCheckPicker, UiFilePicker, UiIcon, UiSelect } from '@/components/ui'
import { fileSize } from '@/components/ui/files'
import type { TaskComposerProps } from './contract'
import { syncTaskFormValidity } from './forms'
const props = defineProps<TaskComposerProps>()
const form = ref<HTMLFormElement>()
const model = ref(props.model)
const round = ref(props.round)
const selections = ref(props.files.map((field) => field.initialFiles))
const independent = props.files.length === 1 && props.files[0]?.multiple
const selectedFiles = computed(() => selections.value.flat())
const totalSize = computed(() => selectedFiles.value.reduce((sum, file) => sum + file.size, 0))
const uploadLimit = Number(props.attributes['data-max-upload-mb'])
const tooLarge = computed(() => uploadLimit > 0 && totalSize.value >= uploadLimit * 1024 * 1024)
function updateFiles(index: number, files: File[]) {
  selections.value[index] = files
  void validate()
}
const checks = ref(
  props.profiles === undefined
    ? props.selectedChecks
    : (props.profiles.find((item) => item.id === props.profile)?.checks || []).map((item) =>
        String(item.id),
      ),
)
const profile = ref(props.profile || '')
const profileStorageKey = `document-check:last-profile:${props.action || window.location.pathname}`
const selectedProfile = computed(() => props.profiles?.find((item) => item.id === profile.value))
const profileOptions = computed(
  () => props.profiles?.map((item) => ({ value: item.id, label: item.name })) || [],
)
const checkOptions = computed(() =>
  props.profiles === undefined
    ? props.checks
    : (selectedProfile.value?.checks || []).map((item) => ({
        value: String(item.id),
        label: item.name,
        help: item.description || item.name,
      })),
)
function selectProfile(value: string) {
  profile.value = value
  checks.value = (selectedProfile.value?.checks || []).map((item) => String(item.id))
}
try {
  const saved = localStorage.getItem('document-check:last-model-id')
  if (saved && props.models.some((option) => option.value === saved)) model.value = saved
  const savedProfile = localStorage.getItem(profileStorageKey)
  if (
    !new URL(window.location.href).searchParams.has('profile_id') &&
    savedProfile &&
    props.profiles?.some((item) => item.id === savedProfile) &&
    savedProfile !== profile.value
  )
    selectProfile(savedProfile)
} catch {
  /* 浏览器存储不可用时使用服务端默认值。 */
}
function remember() {
  try {
    localStorage.setItem('document-check:last-model-id', model.value)
    if (profile.value) localStorage.setItem(profileStorageKey, profile.value)
  } catch {
    /* 保持表单可提交。 */
  }
}
async function validate() {
  await nextTick()
  if (form.value) syncTaskFormValidity(form.value)
}
watch([model, round, checks, profile], validate, { deep: true })
watch(model, remember)
watch(profile, remember)
onMounted(validate)
</script>
<template>
  <form
    ref="form"
    method="post"
    :action="action || undefined"
    enctype="multipart/form-data"
    class="panel create-panel ui-task-composer"
    autocomplete="off"
    v-bind="attributes"
    @submit="remember"
  >
    <input
      v-for="field in hidden"
      :key="field.name"
      type="hidden"
      :name="field.name"
      :value="field.value"
    />
    <div class="ui-composer-head">
      <h2 class="ui-composer-title">新建任务</h2>
      <p
        v-if="selectedFiles.length || (files.length > 1 && uploadLimit)"
        class="ui-file-total"
        :class="{ 'is-error': tooLarge }"
        aria-live="polite"
      >
        <template v-if="selectedFiles.length">
          已选 {{ selectedFiles.length }} 个文件 · {{ fileSize(totalSize) }}
          <template v-if="independent && selectedFiles.length > 1 && !tooLarge">
            · 分别生成 {{ selectedFiles.length }} 份报告
          </template>
        </template>
        <template v-else-if="uploadLimit">单次上传上限 {{ uploadLimit }} MB</template>
        <template v-if="tooLarge">，请将总大小减至 {{ uploadLimit }} MB 以下。</template>
      </p>
      <UiButton
        variant="ghost"
        size="small"
        class="guide-trigger"
        data-open-guide
        aria-haspopup="dialog"
      >
        <UiIcon name="help" :size="16" />
        如何使用？
      </UiButton>
    </div>
    <div
      class="ui-composer-fields"
      :class="{
        'ui-composer-fields--multiple': files.length > 1,
        'ui-composer-fields--rounds': rounds.length > 0,
      }"
    >
      <UiFilePicker
        v-for="(field, index) in files"
        :key="field.name"
        v-bind="field"
        :independent="independent"
        @change="updateFiles(index, $event)"
      >
        <small
          v-if="files.length === 1 && !selectedFiles.length && uploadLimit"
          class="ui-file-limit"
        >
          单次上传上限 {{ uploadLimit }} MB
        </small>
      </UiFilePicker>
      <label class="ui-composer-model">
        {{ modelLabel }}
        <UiSelect v-model="model" name="model_id" :options="models" required />
      </label>
      <label v-if="rounds.length">
        检查轮数
        <UiSelect v-model="round" name="check_rounds" :options="rounds" required />
      </label>
      <div v-if="profiles !== undefined" class="form-field task-profile-field">
        <div class="field-label">
          <label for="task-check-profile">检查方案</label>
          <span
            v-if="selectedProfile?.description"
            class="help-tip"
            tabindex="0"
            :aria-label="selectedProfile.description"
            :data-tip="selectedProfile.description"
          >
            ?
          </span>
        </div>
        <UiSelect
          id="task-check-profile"
          :model-value="profile"
          name="profile_id"
          :options="profileOptions"
          required
          @update:model-value="selectProfile"
        />
        <p v-if="!selectedProfile" class="ui-file-notice" role="status">
          暂无可用检查方案，请联系规则维护人员。
        </p>
      </div>
    </div>
    <p v-if="!model && modelsUrl" class="ui-form-alert" role="status">
      暂无可用模型，请先前往
      <a :href="modelsUrl" target="_blank" rel="noopener">模型管理</a>
      添加并启用模型。
    </p>
    <div class="ui-composer-footer">
      <UiCheckPicker
        v-model="checks"
        :options="checkOptions"
        :label="checkLabel"
        :help="checkHelp"
        :readonly="profiles !== undefined"
      />
      <div class="submit-slot">
        <UiButton type="submit" variant="primary">提交检查</UiButton>
        <span class="submit-progress" data-submit-progress hidden>
          {{ attributes['data-submitting-message'] }}
        </span>
      </div>
    </div>
  </form>
</template>
