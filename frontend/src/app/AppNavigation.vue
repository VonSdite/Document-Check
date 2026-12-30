<script setup lang="ts">
import { UiIcon } from '@/components/ui'
import type { NavigationItem } from './navigation'
defineProps<{ items: NavigationItem[]; collapsed?: boolean }>()
</script>
<template>
  <nav class="app-nav" aria-label="主导航">
    <template v-for="(item, index) in items" :key="item.href">
      <span
        v-if="!collapsed && (index === 0 || item.icon === 'models')"
        class="app-navigation-label"
      >
        {{ item.icon === 'models' ? '管理' : '工作区' }}
      </span>
      <a
        :href="item.href"
        class="app-nav-link"
        :class="{ active: item.active, 'app-guide-link': item.icon === 'book' }"
        :title="item.title || item.label"
        :aria-label="item.label"
        :aria-current="item.active ? 'page' : undefined"
      >
        <UiIcon :name="item.icon" :size="19" />
        <span v-if="!collapsed">{{ item.title || item.label }}</span>
      </a>
    </template>
  </nav>
</template>
