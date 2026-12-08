<script setup lang="ts">
import { computed } from 'vue'

const configuredUrl = import.meta.env.VITE_DS_WEB_URL?.trim() ?? ''
const dsUrl = computed(() => {
  if (!configuredUrl) return ''
  try {
    const url = new URL(configuredUrl)
    return ['http:', 'https:'].includes(url.protocol) && !url.username && !url.password ? url.toString() : ''
  } catch { return '' }
})
</script>

<template>
  <section class="native-page">
    <p class="eyebrow">原生控制台</p><h1>DolphinScheduler</h1>
    <p class="intro">任务定义、DAG、调度、实例状态和日志均在 DolphinScheduler 原生 Web 中查看和管理。本平台不复制这些页面。</p>
    <div v-if="dsUrl" class="launch-card"><div><b>DS Web 地址已配置</b><p>将使用 DolphinScheduler 自身的登录态和权限。</p></div><a :href="dsUrl" target="_blank" rel="noopener noreferrer">打开原生控制台 ↗</a></div>
    <div v-else class="setup-card" role="status"><b>尚未配置 DS Web 地址</b><p>在 Web 构建环境设置 <code>VITE_DS_WEB_URL</code>，例如 DS 部署的 Web 入口。该变量不包含 API Token。</p></div>
  </section>
</template>

<style scoped>
.native-page{max-width:960px;margin:0 auto;color:#1b302d}.eyebrow{margin:0 0 7px;color:#63766f;font-size:12px;font-weight:650}.native-page h1{margin:0;font-size:28px}.intro{max-width:72ch;margin:10px 0 22px;color:#788681;font-size:14px;line-height:1.6}.launch-card,.setup-card{padding:20px;display:flex;align-items:center;justify-content:space-between;gap:18px;border:1px solid #dce6e1;border-radius:11px;background:#fff}.launch-card b,.setup-card b{font-size:15px}.launch-card p,.setup-card p{margin:6px 0 0;color:#788681;font-size:13px;line-height:1.5}.launch-card a{min-height:40px;padding:0 14px;display:flex;align-items:center;border-radius:7px;background:#167765;color:#fff;font-size:13px;font-weight:650;text-decoration:none;white-space:nowrap}.setup-card{align-items:flex-start;flex-direction:column;background:#faf8f0}.setup-card code{padding:2px 5px;border-radius:4px;background:#f0ede2;font-size:12px}@media(max-width:600px){.launch-card{align-items:flex-start;flex-direction:column}.native-page h1{font-size:24px}}
</style>
