<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'

interface Project { id: string; name: string }
interface Task { id: string; projectId: string; name: string; status?: string }
interface Run { id: string; taskId: string; taskName: string; taskRevision: number; status: string; isSimulated: boolean; summary: string; createdAt: string }
const router = useRouter()
const projects = ref<Project[]>([])
const tasks = ref<Task[]>([])
const runs = ref<Run[]>([])
const projectId = ref('')
const taskId = ref('')
const status = ref('')
const loading = ref(false)
const simulating = ref(false)
const error = ref('')
const notice = ref('')
const simulationTaskId = ref('')
const eligibleTasks = computed(() => tasks.value.filter(task => !task.status || task.status !== 'archived'))
const filteredRuns = computed(() => runs.value.filter(run => {
  const task = tasks.value.find(item => item.id === run.taskId)
  return (!projectId.value || task?.projectId === projectId.value)
    && (!taskId.value || run.taskId === taskId.value)
    && (!status.value || run.status === status.value)
}))
function itemsOf<T>(value: unknown): T[] {
  if (Array.isArray(value)) return value as T[]
  if (value && typeof value === 'object' && 'items' in value && Array.isArray((value as { items: unknown }).items)) return (value as { items: T[] }).items
  return []
}
async function request(path: string, init?: RequestInit) {
  const response = await fetch(`/api/v1${path}`, init)
  const payload = await response.json().catch(() => ({}))
  if (!response.ok) {
    const detail = payload.detail ?? payload.error?.message
    throw new Error(typeof detail === 'string' ? detail : detail?.message ?? `请求失败（${response.status}）`)
  }
  return payload
}
async function load() {
  loading.value = true
  error.value = ''
  try {
    const [projectResult, taskResult, runResult] = await Promise.all([
      request('/projects'), request('/tasks'), request('/runs?limit=200'),
    ])
    projects.value = itemsOf<Project>(projectResult)
    tasks.value = itemsOf<Task>(taskResult)
    runs.value = itemsOf<Run>(runResult)
  } catch (cause) { error.value = cause instanceof Error ? cause.message : '读取运行记录失败' }
  finally { loading.value = false }
}
function selectProject() {
  if (taskId.value && tasks.value.find(task => task.id === taskId.value)?.projectId !== projectId.value) taskId.value = ''
}
async function simulate() {
  if (!simulationTaskId.value) return
  const task = tasks.value.find(item => item.id === simulationTaskId.value)
  if (!task || !window.confirm(`为“${task.name}”创建一条本地模拟记录？不会执行任务，也不会调用 DolphinScheduler。`)) return
  simulating.value = true
  error.value = ''
  notice.value = ''
  try {
    const run = await request(`/tasks/${encodeURIComponent(task.id)}/simulate`, { method: 'POST' }) as Run
    if (run.isSimulated !== true) throw new Error('服务端未将结果标记为本地模拟，已停止导航，请检查记录。')
    notice.value = '本地模拟记录已创建；任务未执行，DolphinScheduler 未被调用。'
    await router.push(`/runs/${encodeURIComponent(run.id)}`)
  } catch (cause) { error.value = cause instanceof Error ? cause.message : '创建本地模拟记录失败' }
  finally { simulating.value = false }
}
function projectNameForRun(run: Run) {
  const task = tasks.value.find(item => item.id === run.taskId)
  return projects.value.find(item => item.id === task?.projectId)?.name ?? task?.projectId ?? '未知项目'
}
function statusLabel(value: string) { return ({ simulated: '本地模拟', succeeded: '成功', failed: '失败', running: '运行中', queued: '排队中', pending: '等待中' } as Record<string, string>)[value] ?? value }
function dateLabel(value: string) { const date = new Date(value); return Number.isNaN(date.getTime()) ? value : new Intl.DateTimeFormat('zh-CN', { dateStyle: 'medium', timeStyle: 'short' }).format(date) }
onMounted(load)
</script>

<template>
  <section class="page">
    <header class="heading"><div><p class="eyebrow">运行记录</p><h1>运行监控</h1><p>查看任务运行状态和来源。本页当前只展示本地模拟记录。</p></div><button @click="load" :disabled="loading">{{ loading ? '正在刷新…' : '刷新记录' }}</button></header>
    <section class="simulation surface" aria-labelledby="simulation-title"><div><h2 id="simulation-title">创建本地模拟记录</h2><p>只写入标记为 <code>isSimulated=true</code> 的本地记录；不会执行任务，也不会调用 DolphinScheduler。</p></div><label>选择任务<select v-model="simulationTaskId" name="simulation-task"><option value="">选择可模拟的任务</option><option v-for="task in eligibleTasks" :key="task.id" :value="task.id">{{ task.name }} · {{ task.id }}</option></select></label><button class="primary" :disabled="simulating || !simulationTaskId" @click="simulate">{{ simulating ? '正在创建…' : '创建模拟记录' }}</button></section>
    <div class="filters"><label>项目<select v-model="projectId" name="run-project-filter" @change="selectProject"><option value="">所有项目</option><option v-for="project in projects" :key="project.id" :value="project.id">{{ project.name }}</option></select></label><label>任务<select v-model="taskId" name="run-task-filter"><option value="">所有任务</option><option v-for="task in tasks.filter(t => !projectId || t.projectId === projectId)" :key="task.id" :value="task.id">{{ task.name }}</option></select></label><label>状态<select v-model="status" name="run-status-filter"><option value="">所有状态</option><option value="simulated">本地模拟</option><option value="succeeded">成功</option><option value="failed">失败</option><option value="running">运行中</option></select></label><span aria-live="polite">{{ filteredRuns.length }} 条记录</span></div>
    <p v-if="error" class="error" role="alert">{{ error }} <button @click="load">重试</button></p><p v-if="notice" class="notice" role="status">{{ notice }}</p>
    <div v-if="loading" class="state" role="status">正在读取运行记录…</div>
    <div v-else-if="filteredRuns.length" class="run-list surface"><article v-for="run in filteredRuns" :key="run.id" class="run-row"><span class="state-mark" :class="run.status" aria-hidden="true">{{ run.isSimulated ? '≈' : run.status === 'failed' ? '!' : run.status === 'succeeded' ? '✓' : '•' }}</span><div class="run-main"><div class="title-line"><b>{{ run.taskName }}</b><span v-if="run.isSimulated" class="sim-badge">本地模拟</span><span v-else class="status-badge" :class="run.status">{{ statusLabel(run.status) }}</span></div><p>{{ run.summary || '暂无摘要' }}</p><small>{{ projectNameForRun(run) }} · 任务版本 {{ run.taskRevision }} · {{ dateLabel(run.createdAt) }}</small></div><RouterLink class="details" :to="`/runs/${encodeURIComponent(run.id)}`">查看详情</RouterLink></article></div>
    <div v-else-if="!error" class="empty"><b>{{ runs.length ? '没有符合条件的记录' : '还没有运行记录' }}</b><span>{{ runs.length ? '调整项目、任务或状态筛选。' : '选择任务创建一条明确标记的本地模拟记录。' }}</span><button v-if="runs.length" @click="projectId='';taskId='';status=''">清除筛选</button></div>
  </section>
</template>

<style scoped>
.page{width:100%;max-width:1440px;margin:0 auto;color:#1b302d}.heading{display:flex;align-items:flex-end;justify-content:space-between;gap:20px;margin-bottom:22px}.eyebrow{margin:0 0 7px;color:#63766f;font-size:12px;font-weight:650}.heading h1{margin:0;font-size:28px;line-height:1.2}.heading p{margin:8px 0 0;color:#788681;font-size:14px;line-height:1.55}.page button{min-height:40px;padding:0 13px;border:1px solid #d4dfdb;border-radius:8px;background:#fff;color:#243630;font-size:13px;font-weight:550}.page button:hover{background:#f3f7f5}.page button:disabled{opacity:.55;cursor:not-allowed}.page button.primary{border-color:#167765;background:#167765;color:#fff;font-weight:650}.page button.primary:hover{background:#116453}.surface{border:1px solid #e2e8e2;border-radius:12px;background:#fff}.simulation{margin-bottom:22px;padding:17px 18px;display:flex;align-items:flex-end;gap:14px}.simulation>div{flex:1;min-width:230px}.simulation h2{margin:0;font-size:16px}.simulation p{max-width:70ch;margin:6px 0 0;color:#788681;font-size:13px;line-height:1.5}.simulation code{color:#3f6255;font-size:12px}.simulation label,.filters label{display:grid;gap:5px;color:#354740;font-size:12px;font-weight:600}.simulation select,.filters select{min-height:42px;min-width:180px;padding:0 11px;border:1px solid #cbd8d4;border-radius:8px;background:#fff;color:#1b302d;font-size:14px}.filters{margin:0 0 14px;display:flex;align-items:flex-end;gap:12px}.filters span{margin-left:auto;padding-bottom:10px;color:#788681;font-size:13px}.run-list{overflow:hidden}.run-row{min-width:0;padding:16px 18px;display:flex;align-items:center;gap:13px;border-bottom:1px solid #e9ede8}.run-row:last-child{border-bottom:0}.run-row:hover{background:#fbfcfc}.state-mark{width:36px;height:36px;flex:none;display:grid;place-items:center;border-radius:9px;background:#edf3ee;color:#52745e;font-size:18px}.state-mark.failed{background:#fff0ed;color:#a53e35}.state-mark.simulated{background:#f7f0e2;color:#8a5b00}.run-main{min-width:0;flex:1}.title-line{display:flex;align-items:center;flex-wrap:wrap;gap:8px}.title-line b{color:#1b302d;font-size:15px}.sim-badge,.status-badge{padding:4px 8px;border-radius:999px;background:#f7f0e2;color:#805b18;font-size:12px}.status-badge{background:#eef3f1;color:#485e54}.status-badge.failed{background:#fff0ee;color:#a12d28}.status-badge.succeeded{background:#edf7f1;color:#276749}.run-main p{margin:5px 0;color:#455a52;font-size:13px;line-height:1.45}.run-main small{color:#788681;font-size:12px;line-height:1.45}.details{min-height:40px;padding:0 10px;display:flex;align-items:center;border-radius:7px;color:#167765;font-size:13px;font-weight:600;text-decoration:none;white-space:nowrap}.details:hover{background:#eef6f2;text-decoration:underline}.empty,.state{min-height:180px;padding:36px 20px;display:grid;align-content:center;justify-items:center;gap:10px;border:1px dashed #cbd8d4;border-radius:12px;background:rgb(255 255 255 / 65%);color:#788681;font-size:14px;text-align:center}.empty b{color:#1b302d;font-size:16px}.empty span{max-width:52ch;line-height:1.55}.error,.notice{padding:12px 14px;border-radius:9px;font-size:13px;line-height:1.5}.error{border:1px solid #f0c8c4;background:#fff6f5;color:#922a23}.notice{border:1px solid #c8e1d4;background:#f3faf6;color:#245c40}
@media(max-width:900px){.simulation{align-items:stretch;flex-wrap:wrap}.simulation>div{flex-basis:100%}.simulation label{flex:1}.simulation select{width:100%}.filters{flex-wrap:wrap}.filters label{flex:1;min-width:145px}.filters select{width:100%;min-width:0}}
@media(max-width:600px){.heading{align-items:flex-start}.heading h1{font-size:25px}.simulation{padding:14px}.simulation label{flex-basis:100%}.simulation button{width:100%}.filters{gap:9px}.filters label{min-width:calc(50% - 6px)}.filters span{width:100%;margin:0;padding:0;text-align:right}.run-row{align-items:flex-start;flex-wrap:wrap;padding:14px 12px}.run-main{flex-basis:calc(100% - 50px)}.details{margin-left:47px}.state-mark{width:34px;height:34px}}
</style>
