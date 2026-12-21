<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { RouterLink, RouterView, useRoute } from 'vue-router'
import AppIcon from './components/AppIcon.vue'

const route = useRoute()
const navOpen = ref(false)
const navToggle = ref<HTMLButtonElement | null>(null)
function handleEscape(event: KeyboardEvent) {
  if (event.key === 'Escape' && navOpen.value) { navOpen.value = false; nextTick(() => navToggle.value?.focus()) }
}
function toggleNavigation() {
  navOpen.value = !navOpen.value
  if (navOpen.value) nextTick(() => document.querySelector<HTMLAnchorElement>('.sidebar nav a')?.focus())
}
function closeNavigation() {
  navOpen.value = false
  nextTick(() => navToggle.value?.focus())
}
const navigation = [
  { label: 'AI 操作台', to: '/', icon: 'grid' },
  { label: 'DolphinScheduler 原生界面', to: '/dolphinscheduler', icon: 'workflow' },
]
const pageTitle = computed(() => navigation.find(item => item.to !== '/' && route.path.startsWith(item.to))?.label ?? 'AI 操作台')
watch(() => route.fullPath, async () => {
  const wasOpen = navOpen.value
  navOpen.value = false
  if (wasOpen) { await nextTick(); document.querySelector<HTMLElement>('#main-content')?.focus() }
})
onMounted(() => document.addEventListener('keydown', handleEscape))
onBeforeUnmount(() => document.removeEventListener('keydown', handleEscape))
</script>

<template>
  <a class="skip-link" href="#main-content">跳到主要内容</a>
  <div class="app-shell">
    <button v-if="navOpen" class="nav-backdrop" type="button" aria-label="关闭导航" @click="closeNavigation"></button>
    <aside id="primary-navigation" class="sidebar" :class="{ 'is-open': navOpen }" aria-label="工作空间导航">
      <RouterLink class="brand" to="/" aria-label="织流工作台">
        <span class="brand-mark" aria-hidden="true">织</span>
        <span class="brand-name">织流<small>数据开发工作台</small></span>
      </RouterLink>

      <div class="workspace-switch">
        <span class="workspace-mark" aria-hidden="true">W</span>
        <span><small>工作空间</small><b>数据开发中心</b></span>
        <AppIcon name="chevron" size="16" aria-hidden="true" />
      </div>

      <nav aria-label="主导航">
        <p class="nav-group-label">工作空间</p>
        <RouterLink
          v-for="item in navigation"
          :key="item.to"
          :to="item.to"
          class="nav-link"
          :class="{ active: route.path === item.to || (item.to !== '/' && route.path.startsWith(item.to)) }"
          :aria-current="route.path === item.to || (item.to !== '/' && route.path.startsWith(item.to)) ? 'page' : undefined"
        >
          <AppIcon :name="item.icon" size="18" aria-hidden="true" />
          <span>{{ item.label }}</span>
        </RouterLink>
      </nav>

      <div class="sidebar-bottom">
        <div class="environment-card">
          <span class="environment-dot" aria-hidden="true"></span>
          <span><b>Agent 服务</b><small>任务页面由 DolphinScheduler 提供</small></span>
        </div>
        <div class="user"><span class="avatar" aria-hidden="true">林</span><span><b>本机开发</b><small>本地工作空间</small></span></div>
      </div>
    </aside>

    <div class="main-area">
      <header class="topbar">
        <button ref="navToggle" class="mobile-nav-toggle" type="button" :aria-label="navOpen ? '关闭主导航' : '打开主导航'" :aria-expanded="navOpen" aria-controls="primary-navigation" @click="toggleNavigation">
          <AppIcon :name="navOpen ? 'close' : 'menu'" size="20" aria-hidden="true" />
        </button>
        <div class="breadcrumbs"><span>Agent 平台</span><AppIcon name="chevron" size="14" aria-hidden="true" /><b>{{ pageTitle }}</b></div>
        <div class="top-actions"><span class="environment-pill"><i aria-hidden="true"></i>DS API 代理</span><span class="top-avatar" aria-label="Agent">AI</span></div>
      </header>
      <main id="main-content" class="page-content" tabindex="-1"><RouterView /></main>
    </div>
  </div>
</template>
