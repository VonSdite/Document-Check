<script setup lang="ts">
withDefaults(defineProps<{ name: string; size?: number }>(), { size: 20 })
const paths: Record<string, string> = {
  check: 'M5 12l4.5 4.5L19 7',
  account: 'M16 8a4 4 0 1 1-8 0 4 4 0 1 1 8 0 M4.5 20c.2-3 3.4-5 7.5-5s7.3 2 7.5 5',
  logout: 'M10 4H5a2 2 0 0 0-2 2v12a2 2 0 0 0 2 2h5 M10 12h11m-4-4 4 4-4 4',
  rules: 'M5 3h10l4 4v14H5z M14 3v5h5 M8 12h8 M8 16h5',
  plus: 'M5 12h14M12 5v14',
  chevron: 'M5 9l7 7 7-7',
  review: 'M5 4h14v16H5z M8 9h8 M8 14l2 2 5-5',
  brand: 'M14 2H5a1 1 0 0 0-1 1v18a1 1 0 0 0 1 1h14a1 1 0 0 0 1-1V8z M14 2v6h6 M8 14l3 3 5-6',
  book: 'M12 6C9 4 6 4 2 4v15c4 0 7 0 10 2 3-2 6-2 10-2V4c-4 0-7 0-10 2v15',
  help: 'M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0 M9 9a3 3 0 1 1 4.5 2.6C12 12.5 12 13 12 14 M12 17h.01',
  document: 'M14 2H6a2 2 0 0 0-2 2v16h16V8z M14 2v6h6 M8 13h8 M8 17h6',
  compare: 'M3 4h7v16H3z M14 4h7v16h-7z M6 9h1 M17 9h1 M6 13h1 M17 13h1',
  language: 'M3 5h12 M9 2v3 M6 5c0 6 5 9 8 10 M12 5c0 5-4 9-9 11 M14 21l4-10 4 10 M15 18h6',
  image: 'M3 3h18v18H3z M3 17l6-6 4 4 3-3 5 5 M14 7h.01',
  video: 'M3 5h12v14H3z M15 10l6-4v12l-6-4z',
  models: 'M12 3l9 5-9 5-9-5z M3 12l9 5 9-5 M3 16l9 5 9-5',
  overview: 'M3 21v-9h4v9z M10 21V3h4v18z M17 21V8h4v13z',
  settings: 'M4 6h16 M4 12h16 M4 18h16 M8 3v6 M16 9v6 M10 15v6',
  users:
    'M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2 M16 3a4 4 0 0 1 0 8 M22 21v-2a4 4 0 0 0-3-4 M13 7a4 4 0 1 1-8 0 4 4 0 0 1 8 0',
  shield: 'M12 2l8 4v6c0 5-8 10-8 10S4 17 4 12V6z M8 12l3 3 5-6',
  collapse:
    'M5 4h14a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2z M9 4v16 M16 9l-3 3 3 3',
  expand:
    'M5 4h14a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2z M9 4v16 M13 9l3 3-3 3',
  sun: 'M12 2v2 M12 20v2 M2 12h2 M20 12h2 M5 5l1 1 M18 18l1 1 M5 19l1-1 M18 6l1-1 M16 12a4 4 0 1 1-8 0 4 4 0 0 1 8 0',
  moon: 'M20 14A9 9 0 0 1 10 3a9 9 0 1 0 10 11',
  close: 'M6 6l12 12 M6 18L18 6',
  upload: 'M12 16V3 M7 8l5-5 5 5 M3 15v6h18v-6',
  eye: 'M2 12s4-7 10-7 10 7 10 7-4 7-10 7S2 12 2 12 M15 12a3 3 0 1 1-6 0 3 3 0 0 1 6 0',
}
</script>
<template>
  <svg
    :width="size"
    :height="size"
    viewBox="0 0 24 24"
    fill="none"
    stroke="currentColor"
    stroke-width="1.7"
    stroke-linecap="round"
    stroke-linejoin="round"
    aria-hidden="true"
    focusable="false"
  >
    <path :d="paths[name] || paths.document" />
  </svg>
</template>
