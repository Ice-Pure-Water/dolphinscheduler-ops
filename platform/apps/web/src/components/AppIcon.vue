<script setup lang="ts">
withDefaults(defineProps<{ name: string; size?: number | string }>(), { size: 18 })
</script>

<template>
  <svg :width="size" :height="size" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" focusable="false">
    <template v-if="name === 'grid'"><rect x="3.5" y="3.5" width="7" height="7" rx="1.5"/><rect x="13.5" y="3.5" width="7" height="7" rx="1.5"/><rect x="3.5" y="13.5" width="7" height="7" rx="1.5"/><rect x="13.5" y="13.5" width="7" height="7" rx="1.5"/></template>
    <template v-else-if="name === 'folder'"><path d="M3.5 6.5h6l2 2h9v9a2 2 0 0 1-2 2h-13a2 2 0 0 1-2-2z"/><path d="M3.5 9h17"/></template>
    <template v-else-if="name === 'workflow'"><rect x="3.5" y="3.5" width="6" height="5" rx="1.5"/><rect x="14.5" y="15.5" width="6" height="5" rx="1.5"/><circle cx="17.5" cy="6" r="2.5"/><path d="M9.5 6h5.5M6.5 8.5v7h8"/></template>
    <template v-else-if="name === 'link'"><path d="M10 13.5 14 9.5"/><path d="M8.2 15.8 6 18a3 3 0 0 1-4.2-4.2l4-4A3 3 0 0 1 10 9.5"/><path d="m15.8 8.2 2.2-2.2a3 3 0 1 1 4.2 4.2l-4 4A3 3 0 0 1 14 14.5"/></template>
    <template v-else-if="name === 'blocks'"><rect x="3.5" y="3.5" width="7" height="7" rx="1.5"/><rect x="13.5" y="3.5" width="7" height="7" rx="1.5"/><rect x="3.5" y="13.5" width="7" height="7" rx="1.5"/><path d="M17 13.5v7M13.5 17h7"/></template>
    <template v-else-if="name === 'activity'"><path d="M3 12h4l2.5-7 5 14 2.5-7h4"/></template>
    <template v-else-if="name === 'chevron'"><path d="m9 18 6-6-6-6"/></template>
    <template v-else-if="name === 'close'"><path d="m6 6 12 12M18 6 6 18"/></template>
    <template v-else-if="name === 'menu'"><path d="M4 6h16M4 12h16M4 18h16"/></template>
  </svg>
</template>
