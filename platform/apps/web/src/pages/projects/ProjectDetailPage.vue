<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { RouterLink, useRoute } from 'vue-router'

interface Project { id: string; name: string; description: string; status: string; revision: number; isDemo: boolean; taskCount: number }
interface Task { id: string; name: string; status: string; description: string; nodes: unknown[] }
interface Connection { id: string; name: string; connectionType: string; environment: string; hasSecretRef: boolean; status: string }
interface ProjectModule { id: string; name: string; kind?: string; enabled?: boolean }
const route = useRoute()
const project = ref<Project | null>(null)
const tasks = ref<Task[]>([])
const connections = ref<Connection[]>([])
const modules = ref<ProjectModule[]>([])
const loading = ref(true)
const error = ref('')

async function load() {
  loading.value = true; error.value = ''
  try {
    const id = encodeURIComponent(String(route.params.projectId))
    const [p, t, c, m] = await Promise.all([
      fetch(`/api/v1/projects/${id}`), fetch(`/api/v1/projects/${id}/tasks`), fetch(`/api/v1/connections?projectId=${id}`), fetch(`/api/v1/projects/${id}/modules`),
    ])
    const responses = await Promise.all([p.json(), t.json(), c.json(), m.json()])
    for (const [index, response] of [p, t, c, m].entries()) if (!response.ok) throw new Error(responses[index]?.detail?.message ?? responses[index]?.detail ?? '无法读取项目详情')
    project.value = responses[0]; tasks.value = responses[1]; connections.value = responses[2]; modules.value = responses[3].filter((module: ProjectModule) => module.enabled)
  } catch (e) { error.value = e instanceof Error ? e.message : '无法读取项目详情' }
  finally { loading.value = false }
}
onMounted(load)
</script>

<template>
  <section class="page">
    <RouterLink class="back" to="/projects">← 返回项目</RouterLink>
    <div v-if="loading" class="state">正在读取项目…</div>
    <p v-else-if="error" class="error" role="alert">{{ error }} <button @click="load">重试</button></p>
    <template v-else-if="project">
      <header><div><p class="eyebrow">项目空间</p><h1>{{ project.name }}</h1><p>{{ project.description || '暂无项目说明' }}</p><small>{{ project.id }} · 修订 {{ project.revision }}{{ project.isDemo ? ' · 本地示例项目' : '' }}</small></div><span class="badge">{{ project.status === 'archived' ? '已归档' : '正常' }}</span></header>
      <p class="scope-note">任务和连接实例属于此项目；模块定义由平台共享，本项目只记录启用关系。<RouterLink to="/modules">管理项目模块</RouterLink></p>
      <div class="metrics"><article><b>{{ tasks.length }}</b><span>任务</span></article><article><b>{{ connections.length }}</b><span>连接实例</span></article><article><b>{{ modules.length }}</b><span>已启用平台模块</span></article><article><b>{{ project.isDemo ? '示例' : '本地' }}</b><span>数据来源</span></article></div>
      <section class="panel"><div class="section-title"><h2>项目任务</h2><RouterLink :to="{ path: '/tasks', query: { projectId: project.id } }">查看任务列表 →</RouterLink></div>
        <div v-if="tasks.length" class="items"><RouterLink v-for="task in tasks" :key="task.id" :to="`/tasks/${task.id}`" class="item"><b>{{ task.name }}</b><span>{{ task.status }} · {{ task.nodes?.length ?? 0 }} 个处理单元</span></RouterLink></div><p v-else class="muted">项目还没有任务，可从任务页面创建。</p>
      </section>
      <section class="panel"><div class="section-title"><h2>项目连接</h2><RouterLink :to="{ path: '/connections', query: { projectId: project.id } }">管理连接 →</RouterLink></div>
        <div v-if="connections.length" class="items"><div v-for="connection in connections" :key="connection.id" class="item"><b>{{ connection.name }}</b><span>{{ connection.connectionType }} · {{ connection.environment }} · {{ connection.hasSecretRef ? '已配置密钥引用' : '无密钥引用' }}</span></div></div><p v-else class="muted">项目还没有连接定义。</p>
      </section>
      <section class="panel"><div class="section-title"><div><h2>已启用的平台模块</h2><p>模块定义共享于平台各项目。</p></div><RouterLink :to="{ path: '/modules', query: { projectId: project.id } }">管理启用关系</RouterLink></div>
        <div v-if="modules.length" class="module-items"><article v-for="module in modules" :key="module.id"><b>{{ module.name }}</b><span>{{ module.id }} · {{ module.kind || '通用模块' }}</span></article></div><p v-else class="muted">此项目尚未启用平台模块。</p>
      </section>
    </template>
  </section>
</template>

<style scoped>
.page{max-width:1440px;margin:0 auto;color:#1b302d}.back{display:inline-flex;min-height:38px;align-items:center;margin-bottom:12px;color:#167765;text-decoration:none;font-size:13px}.back:hover{text-decoration:underline}.page header{display:flex;align-items:flex-start;justify-content:space-between;gap:20px;margin-bottom:15px}.eyebrow{margin:0 0 7px;color:#63766f;font-size:12px;font-weight:650}.page h1{margin:0;font-size:28px}.page header p{margin:8px 0;color:#788681;font-size:14px;line-height:1.5}.page header small{color:#788681;font-size:12px;overflow-wrap:anywhere}.badge{padding:5px 10px;border-radius:999px;background:#eaf3ec;color:#276749;font-size:12px}.scope-note{padding:12px 14px;border-left:3px solid #7ea99a;border-radius:5px;background:#eff6f3;color:#39594e;font-size:13px;line-height:1.5}.scope-note a{margin-left:8px;color:#167765;font-weight:600}.metrics{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px;margin:18px 0 22px}.metrics article,.panel{min-width:0;border:1px solid #e2e8e2;border-radius:11px;background:#fff}.metrics article{padding:16px}.metrics b,.metrics span{display:block}.metrics b{color:#1b302d;font-size:24px;font-variant-numeric:tabular-nums}.metrics span{margin-top:5px;color:#788681;font-size:13px}.panel{margin-top:14px;padding:17px}.section-title{display:flex;align-items:center;justify-content:space-between;gap:16px}.section-title h2{margin:0;font-size:17px}.section-title p{margin:5px 0 0;color:#788681;font-size:13px}.section-title a{color:#167765;font-size:13px;font-weight:600;text-decoration:none;white-space:nowrap}.section-title a:hover{text-decoration:underline}.items,.module-items{display:grid;gap:8px;margin-top:13px}.item,.module-items article{min-width:0;min-height:54px;padding:11px 13px;display:flex;align-items:center;justify-content:space-between;gap:16px;border:1px solid #e7eeeb;border-radius:8px;color:#30443c;text-decoration:none}.item:hover{border-color:#b8cec5;background:#fbfdfc}.item b,.module-items b{font-size:14px}.item span,.module-items span{color:#788681;font-size:12px;overflow-wrap:anywhere;text-align:right}.muted{color:#788681;font-size:13px;line-height:1.5}.state{text-align:center;padding:45px;color:#788681;font-size:14px}.error{padding:12px 14px;border:1px solid #f0c8c4;border-radius:8px;background:#fff6f5;color:#922a23;font-size:13px}.page button{min-height:38px;padding:0 12px;border:1px solid #e2e8e2;border-radius:7px;background:#fff;color:#243630;font-size:13px}.module-items article{background:#f8faf9}
@media(max-width:760px){.metrics{grid-template-columns:repeat(2,minmax(0,1fr))}.panel{padding:14px}}
@media(max-width:480px){.page header{align-items:flex-start}.page h1{font-size:24px}.metrics{gap:8px}.metrics article{padding:13px}.metrics span{font-size:12px}.section-title{align-items:flex-start}.section-title a{white-space:normal;text-align:right}.item,.module-items article{align-items:flex-start;flex-direction:column;gap:5px}.item span,.module-items span{text-align:left}}
</style>
