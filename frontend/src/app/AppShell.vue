<script setup lang="ts">
import { onBeforeUnmount, ref, watchEffect } from 'vue'
import { UiButton, UiIcon } from '@/components/ui'
import type { UserProfile } from '@/api/client'
import type { NavigationProps } from './navigation'
import AppNavigation from './AppNavigation.vue'
import { theme, toggleTheme } from './theme'
const props = defineProps<NavigationProps>()
const collapsed = ref(false)
const identity = ref(props.identity)
const avatar = ref(props.avatar)
const version = ref(props.version)
try {
  collapsed.value = localStorage.getItem('document-check:sidebar-collapsed') === '1'
} catch {
  /* 使用默认布局。 */
}
function collapse() {
  collapsed.value = !collapsed.value
  try {
    localStorage.setItem('document-check:sidebar-collapsed', collapsed.value ? '1' : '0')
  } catch {
    /* 使用当前布局。 */
  }
}
function profile(event: Event) {
  const data = (event as CustomEvent<UserProfile>).detail
  if (data.subject !== props.subject || BigInt(data.version) < BigInt(version.value)) return
  identity.value = data.label
  avatar.value = data.avatar
  version.value = data.version
}
window.addEventListener('document-check:profile', profile)
watchEffect(() => {
  document.documentElement.dataset.sidebar = collapsed.value ? 'collapsed' : 'expanded'
})
onBeforeUnmount(() => {
  window.removeEventListener('document-check:profile', profile)
})
</script>
<template>
  <a href="#main-content" class="app-skip-link">跳转到内容</a>
  <aside class="app-sidebar">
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
        @click="collapse"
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
  </aside>
</template>
