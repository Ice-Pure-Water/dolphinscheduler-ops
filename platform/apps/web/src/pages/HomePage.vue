<script setup lang="ts">
import { RouterLink } from 'vue-router'
import AgentChatPanel from '../components/AgentChatPanel.vue'

const dsWebUrl = import.meta.env.VITE_DS_WEB_URL?.trim() ?? ''
const validDsWebUrl = (() => {
  if (!dsWebUrl) return ''
  try {
    const url = new URL(dsWebUrl)
    return ['http:', 'https:'].includes(url.protocol) && !url.username && !url.password ? url.toString() : ''
  } catch { return '' }
})()
</script>

<template>
  <section class="agent-home">
    <header class="welcome">
      <div><p class="eyebrow">DolphinScheduler Agent</p><h1>AI 任务操作台</h1><p>通过受控 API 与 MCP 理解和操作 DolphinScheduler。工作流、DAG、调度和运行监控由 DS 原生界面负责。</p></div>
      <a v-if="validDsWebUrl" class="ds-launch" :href="validDsWebUrl" target="_blank" rel="noopener noreferrer">打开 DolphinScheduler <span aria-hidden="true">↗</span></a>
      <RouterLink v-else class="ds-launch disabled" to="/dolphinscheduler">配置 DS 原生界面地址</RouterLink>
    </header>
    <section class="boundary-note" aria-label="系统分工"><b>系统边界</b><span>本平台负责 Agent 工具、操作策略与审计；DolphinScheduler 负责任务定义、DAG、调度、运行与日志页面。</span></section>
    <AgentChatPanel />
  </section>
</template>

<style scoped>
.agent-home{max-width:1280px;margin:0 auto}.welcome{display:flex;align-items:flex-end;justify-content:space-between;gap:24px;margin-bottom:18px}.eyebrow{margin:0 0 7px;color:#63766f;font-size:12px;font-weight:650}.welcome h1{margin:0;color:#1b302d;font-size:clamp(26px,2vw,32px);line-height:1.2;letter-spacing:-.03em}.welcome p:last-child{max-width:72ch;margin:9px 0 0;color:#788681;font-size:14px;line-height:1.6}.ds-launch{min-height:42px;padding:0 16px;display:inline-flex;align-items:center;gap:8px;border-radius:8px;background:#167765;color:white;font-size:14px;font-weight:650;text-decoration:none;white-space:nowrap}.ds-launch:hover{background:#116453}.ds-launch.disabled{background:#e9efec;color:#52635d}.boundary-note{margin-bottom:18px;padding:12px 15px;display:flex;gap:10px;border:1px solid #e4e8df;border-radius:9px;background:#faf8f0;color:#645937;font-size:13px;line-height:1.5}.boundary-note b{white-space:nowrap}@media(max-width:680px){.welcome{align-items:flex-start;flex-direction:column}.boundary-note{align-items:flex-start;flex-direction:column}}
</style>
