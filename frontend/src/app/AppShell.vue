<script setup lang="ts">
import { onBeforeUnmount, ref } from 'vue'
import { UiButton, UiIcon } from '@/components/ui'
import type { UserProfile } from '@/api/client'
import type { NavigationProps } from './navigation'
import AppNavigation from './AppNavigation.vue'
import { theme, toggleTheme } from './theme'
import { useSidebar } from './sidebar'
const props = defineProps<NavigationProps>()
const { collapsed, width, maximum, iconWidth, toggle, reset, begin, move, end, keydown } =
  useSidebar()
const identity = ref(props.identity)
const avatar = ref(props.avatar)
const version = ref(props.version)
function profile(event: Event) {
  const data = (event as CustomEvent<UserProfile>).detail
  if (data.subject !== props.subject || BigInt(data.version) < BigInt(version.value)) return
  identity.value = data.label
  avatar.value = data.avatar
  version.value = data.version
}
window.addEventListener('document-check:profile', profile)
onBeforeUnmount(() => {
  window.removeEventListener('document-check:profile', profile)
})
</script>
<template>
  <a href="#main-content" class="app-skip-link">跳转到内容</a>
  <aside id="workspace-navigation" class="app-sidebar">
    <div class="app-sidebar-header">
      <a v-if="!collapsed" :href="home" class="app-brand">
        <span class="app-brand-mark"><UiIcon name="brand" :size="22" /></span>
        <span>
          <strong>文档智能门禁</strong>
          <small>{{ appVersion }}</small>
        </span>
      </a>
      <UiButton
        variant="ghost"
        :aria-label="collapsed ? '展开侧栏' : '收起侧栏'"
        :title="collapsed ? '展开侧栏' : '收起侧栏'"
        :aria-expanded="!collapsed"
        @click="toggle"
      >
        <UiIcon :name="collapsed ? 'expand' : 'collapse'" />
      </UiButton>
    </div>
    <AppNavigation :items="items" :collapsed="collapsed" />
    <footer class="app-sidebar-footer">
      <div class="app-account" :title="collapsed ? identity : undefined">
        <img
          v-if="avatar"
          class="nav-avatar"
          :src="avatar"
          alt=""
          referrerpolicy="no-referrer"
          @error="avatar = ''"
        />
        <span v-else class="app-avatar"><UiIcon name="account" :size="19" /></span>
        <div v-show="!collapsed" class="app-identity">
          <span
            class="nav-identity"
            :title="identity"
            :data-subject="subject"
            :data-profile-version="version"
          >
            {{ identity }}
          </span>
          <small>{{ role || '用户工作区' }}</small>
        </div>
      </div>
      <div class="app-sidebar-tools">
        <UiButton
          variant="ghost"
          aria-label="切换主题"
          :title="theme === 'dark' ? '切换为浅色模式' : '切换为深色模式'"
          @click="toggleTheme"
        >
          <UiIcon :name="theme === 'dark' ? 'sun' : 'moon'" :size="18" />
        </UiButton>
        <form v-if="logout" class="logout-form" method="post" :action="logout">
          <UiButton variant="ghost" type="submit" aria-label="退出" title="退出管理账号">
            <UiIcon name="logout" :size="18" />
          </UiButton>
        </form>
      </div>
    </footer>
    <div
      class="sidebar-resizer"
      role="separator"
      aria-label="调整侧栏宽度"
      aria-orientation="vertical"
      aria-controls="workspace-navigation"
      :aria-valuemin="iconWidth"
      :aria-valuemax="maximum"
      :aria-valuenow="width"
      :aria-valuetext="collapsed ? '已收起' : `${width} 像素`"
      title="拖动调整宽度，向左拖可收起，双击恢复默认宽度"
      tabindex="0"
      @pointerdown="begin"
      @pointermove="move"
      @pointerup="end"
      @pointercancel="end"
      @lostpointercapture="end"
      @keydown="keydown"
      @dblclick="reset"
    ></div>
  </aside>
</template>
