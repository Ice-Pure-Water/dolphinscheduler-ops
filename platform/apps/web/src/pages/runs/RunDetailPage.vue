<script setup lang="ts">
import { onMounted, ref, watch } from 'vue'
import { useRoute } from 'vue-router'

interface Attempt { id: string; unitId: string; status: string; detail?: string }
interface Audit { id: string; action: string; detail?: string; createdAt: string }
interface Run { id: string; taskId: string; taskName: string; taskRevision: number; status: string; isSimulated: boolean; summary?: string; createdAt: string; attempts: Attempt[]; audit: Audit[] }
const route = useRoute()
const run = ref<Run | null>(null)
const loading = ref(false)
const error = ref('')
async function load() {
  const runId = String(route.params.runId ?? '')
  if (!runId) return
  loading.value = true
  error.value = ''
  try {
    const response = await fetch(`/api/v1/runs/${encodeURIComponent(runId)}`)
    const payload = await response.json().catch(() => ({}))
    if (!response.ok) {
      const detail = payload.detail ?? payload.error?.message
      throw new Error(typeof detail === 'string' ? detail : detail?.message ?? `读取运行详情失败（${response.status}）`)
    }
    run.value = payload as Run
  } catch (cause) { error.value = cause instanceof Error ? cause.message : '读取运行详情失败' }
  finally { loading.value = false }
}
function dateLabel(value: string) { const date = new Date(value); return Number.isNaN(date.getTime()) ? value : date.toLocaleString() }
function statusLabel(value: string) { return ({ simulated: '本地模拟', succeeded: '成功', failed: '失败', running: '运行中', queued: '排队中', pending: '等待中' } as Record<string, string>)[value] ?? value }
watch(() => route.params.runId, load)
onMounted(load)
</script>

<template>
  <section class="page">
    <header class="heading"><div><RouterLink class="back" to="/runs">← 返回运行监控</RouterLink><p class="eyebrow">运行记录</p><h1>{{ run?.taskName ?? '运行详情' }}</h1><p v-if="run">运行 {{ run.id }}</p></div><button @click="load" :disabled="loading">{{ loading ? '正在刷新…' : '刷新' }}</button></header>
    <p v-if="error" class="error" role="alert">{{ error }} <button @click="load">重试</button></p>
    <div v-if="loading" class="state" role="status">正在读取运行详情…</div>
    <template v-else-if="run">
      <div v-if="run.isSimulated" class="sim-banner"><b>本地模拟记录</b><span>此记录未执行任务，也未调用 DolphinScheduler；不能作为真实运行结果。</span><code>isSimulated=true</code></div>
      <div v-else class="origin-banner"><b>运行来源</b><span>当前 API 未提供外部执行来源字段；请按记录摘要与审计信息核实。</span></div>
      <div class="summary-grid"><article><span>状态</span><strong :class="{ simulated: run.isSimulated }">{{ statusLabel(run.status) }}</strong></article><article><span>任务版本</span><strong>r{{ run.taskRevision }}</strong></article><article><span>记录时间</span><strong class="time">{{ dateLabel(run.createdAt) }}</strong></article><article><span>节点尝试</span><strong>{{ run.attempts?.length ?? 0 }}</strong></article></div>
      <section class="panel"><header class="panel-head"><div><h2>运行摘要</h2><p>{{ run.taskName }} · {{ run.taskId }}</p></div><code>{{ run.id }}</code></header><p class="summary">{{ run.summary || '暂无运行摘要' }}</p></section>
      <section class="panel"><header class="panel-head"><div><h2>节点尝试</h2><p>按本次运行记录展示节点状态与详情。</p></div></header><div v-if="run.attempts?.length" class="attempts"><article v-for="attempt in run.attempts" :key="attempt.id" class="attempt"><span class="attempt-icon" :class="attempt.status">{{ attempt.status === 'failed' ? '!' : run.isSimulated ? '≈' : '✓' }}</span><div><b>{{ attempt.unitId }}</b><p>{{ attempt.detail || '没有补充说明' }}</p></div><span class="attempt-status">{{ statusLabel(attempt.status) }}</span></article></div><div v-else class="empty-small">此运行没有节点尝试记录。</div></section>
      <section class="panel"><header class="panel-head"><div><h2>审计记录</h2><p>与该运行关联的审计事件。</p></div></header><div v-if="run.audit?.length" class="audit-list"><article v-for="event in run.audit" :key="event.id"><span class="audit-dot"></span><div><b>{{ event.action }}</b><p>{{ event.detail || '无附加详情' }}</p><small>{{ dateLabel(event.createdAt) }}</small></div></article></div><div v-else class="empty-small">没有可显示的审计记录。</div></section>
    </template>
  </section>
</template>

<style scoped>
.page{max-width:1440px;margin:0 auto;color:#1b302d}.heading{display:flex;align-items:flex-end;justify-content:space-between;gap:20px;margin-bottom:22px}.heading h1{margin:0;font-size:28px;line-height:1.2}.heading p{margin:8px 0 0;color:#788681;font-size:13px}.eyebrow{margin:0 0 7px;color:#63766f;font-size:12px;font-weight:650}.back{display:inline-flex;min-height:38px;align-items:center;color:#167765;font-size:13px;text-decoration:none}.back:hover{text-decoration:underline}.page button{min-height:40px;padding:0 12px;border:1px solid #e2e8e2;border-radius:8px;background:white;color:#284039;font-size:13px}.page button:hover{background:#f3f7f5}.page button:disabled{opacity:.55}.sim-banner,.origin-banner{margin-bottom:14px;padding:13px 15px;display:flex;align-items:center;gap:12px;border:1px solid #ecdfc2;border-radius:9px;background:#fbf6e9;color:#71571e;font-size:13px;line-height:1.5}.origin-banner{border-color:#e2e8e2;background:#f3f7f5;color:#52655b}.sim-banner b,.origin-banner b{white-space:nowrap}.sim-banner span,.origin-banner span{flex:1}.sim-banner code{padding:4px 7px;border-radius:5px;background:#f3e9d2;font-size:12px;white-space:nowrap}.summary-grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px;margin-bottom:14px}.summary-grid article,.panel{min-width:0;border:1px solid #e2e8e2;border-radius:11px;background:#fff}.summary-grid article{padding:15px}.summary-grid article span{display:block;color:#788681;font-size:12px}.summary-grid strong{display:block;margin-top:7px;color:#1b302d;font-size:16px;line-height:1.4;overflow-wrap:anywhere}.summary-grid strong.simulated{color:#805b18}.summary-grid strong.time{font-size:13px}.panel{overflow:hidden;margin-bottom:14px}.panel-head{padding:14px 16px;display:flex;align-items:center;justify-content:space-between;gap:12px;border-bottom:1px solid #e9ede8}.panel-head h2{margin:0;font-size:16px}.panel-head p{margin:5px 0 0;color:#788681;font-size:12px}.panel-head code{max-width:45%;color:#526b60;font-size:12px;overflow-wrap:anywhere}.summary{margin:0;padding:14px 16px;color:#354740;font-size:14px;line-height:1.65;overflow-wrap:anywhere}.attempts,.audit-list{padding:0 16px}.attempt{min-width:0;padding:13px 0;display:flex;align-items:center;gap:11px;border-bottom:1px solid #e9ede8}.attempt:last-child{border:0}.attempt-icon{width:32px;height:32px;flex:none;display:grid;place-items:center;border-radius:8px;color:#276749;background:#edf4ef;font-size:14px}.attempt-icon.failed{color:#a53e35;background:#fff0ed}.attempt b,.audit-list b{font-size:14px;overflow-wrap:anywhere}.attempt p,.audit-list p{margin:4px 0 0;color:#788681;font-size:13px;line-height:1.5;overflow-wrap:anywhere}.attempt>div{flex:1;min-width:0}.attempt-status{color:#52655b;font-size:12px;white-space:nowrap}.empty-small{padding:18px 0;color:#788681;font-size:13px}.audit-list article{padding:13px 0;display:flex;gap:11px;border-bottom:1px solid #e9ede8}.audit-list article:last-child{border:0}.audit-dot{width:8px;height:8px;flex:none;margin:6px 0 0 2px;border-radius:50%;background:#4b9570}.audit-list small{display:block;margin-top:6px;color:#788681;font-size:12px}.state{min-height:180px;padding:35px;display:grid;place-items:center;color:#788681;border:1px dashed #cbd8d4;border-radius:11px;background:#fff;font-size:14px}.error{padding:12px 14px;border:1px solid #f0c8c4;border-radius:8px;background:#fff6f5;color:#922a23;font-size:13px;line-height:1.5}
@media(max-width:800px){.summary-grid{grid-template-columns:repeat(2,minmax(0,1fr))}.sim-banner,.origin-banner{align-items:flex-start;flex-direction:column}}
@media(max-width:520px){.heading{align-items:flex-start}.heading h1{font-size:24px}.summary-grid{gap:8px}.summary-grid article{padding:12px}.summary-grid strong.time{font-size:12px}.panel-head{align-items:flex-start;flex-direction:column}.panel-head code{max-width:100%}.attempt{align-items:flex-start;flex-wrap:wrap}.attempt-status{margin-left:43px}}
</style>
