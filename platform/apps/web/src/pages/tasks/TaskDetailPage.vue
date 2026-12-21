<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { RouterLink, useRoute } from 'vue-router'
import { MarkerType, VueFlow } from '@xyflow/vue'
import '@xyflow/vue/dist/style.css'
import TaskDagNode from './TaskDagNode.vue'
import { layoutTaskDag } from './dag-layout'

interface UnitData extends Record<string, unknown> { label?: string; unitId?: string; version?: string; detail?: string; inputs?: string[]; outputs?: string[]; executor?: string }
interface TaskNode { id: string; type: string; position: { x: number; y: number }; data: UnitData }
interface Task { id: string; projectId: string; name: string; description: string; status: string; revision: number; isDemo: boolean; nodes: TaskNode[]; edges: Array<{ id: string; source: string; target: string; label?: string }> }
const route = useRoute()
const task = ref<Task | null>(null)
const projectName = ref('')
const loading = ref(true)
const error = ref('')
const selected = ref<TaskNode | null>(null)
const viewportWidth = ref(typeof window === 'undefined' ? 1024 : window.innerWidth)
const fitRevision = ref(0)
const graphKey = computed(() => `${viewportWidth.value > 600 ? 'wide' : 'narrow'}-${fitRevision.value}`)
function fitGraph() { fitRevision.value += 1 }
const graphNodes = computed(() => {
  const nodes = task.value?.nodes ?? []
  return layoutTaskDag(nodes, task.value?.edges ?? [], viewportWidth.value).map(node => ({
    ...node,
    selected: selected.value?.id === node.id,
    data: { ...node.data, onSelect: () => selectNode(node.id) },
  }))
})
const graphEdges = computed(() => (task.value?.edges ?? []).map(edge => ({
  ...edge,
  type: 'smoothstep',
  markerEnd: { type: MarkerType.ArrowClosed, color: '#78a394' },
  style: { stroke: '#93aa9f', strokeWidth: 2 },
})))
function updateViewportWidth() { viewportWidth.value = window.innerWidth }
function selectNode(nodeId: string) { selected.value = task.value?.nodes.find(node => node.id === nodeId) ?? null }
function statusLabel(value: string) { return ({ draft: '草稿', active: '已启用', archived: '已归档', running: '运行中' } as Record<string, string>)[value] ?? value }

async function load() {
  loading.value = true; error.value = ''
  try {
    const response = await fetch(`/api/v1/tasks/${encodeURIComponent(String(route.params.taskId))}`)
    const body = await response.json()
    if (!response.ok) throw new Error(body.detail?.message ?? body.detail ?? '无法读取任务')
    task.value = body
    const projectResponse = await fetch(`/api/v1/projects/${encodeURIComponent(body.projectId)}`)
    if (projectResponse.ok) projectName.value = (await projectResponse.json()).name
  } catch (e) { error.value = e instanceof Error ? e.message : '无法读取任务' }
  finally { loading.value = false }
}
onMounted(() => { window.addEventListener('resize', updateViewportWidth); void load() })
onBeforeUnmount(() => window.removeEventListener('resize', updateViewportWidth))
</script>

<template>
  <section class="page">
    <RouterLink class="back" to="/tasks">← 返回任务</RouterLink>
    <div v-if="loading" class="state">正在读取任务定义…</div>
    <p v-else-if="error" class="error" role="alert">{{ error }} <button @click="load">重试</button></p>
    <template v-else-if="task">
      <header><div><p class="eyebrow">任务定义</p><h1>{{ task.name }}</h1><p>{{ task.description || '暂无任务说明' }}</p><small><RouterLink :to="`/projects/${task.projectId}`">{{ projectName || task.projectId }}</RouterLink> · {{ task.id }} · 修订 {{ task.revision }}{{ task.isDemo ? ' · 示例定义' : '' }}</small></div><span class="badge">{{ statusLabel(task.status) }}</span></header>
      <div class="notice"><b>只读 DAG 视图</b><span>这里只展示处理单元及数据流向，不会启动任务或连接 DolphinScheduler。</span></div>
      <div class="workspace"><div class="graph"><VueFlow :key="graphKey" :nodes="graphNodes" :edges="graphEdges" :node-types="{ unit: TaskDagNode }" :fit-view="true" :fit-view-options="{ padding: '5%', maxZoom: 1 }" :nodes-draggable="false" :nodes-connectable="false" @node-click="(_event, node) => selected = task?.nodes.find(n => n.id === node.id) ?? null" /><button class="graph-fit" type="button" @click="fitGraph">适配画布</button></div>
        <aside><div class="aside-head"><h2>处理单元</h2><span>{{ task.nodes.length }}</span></div>
          <button v-for="(node, index) in task.nodes" :key="node.id" class="unit" :class="{active:selected?.id===node.id}" :aria-pressed="selected?.id===node.id" @click="selected=node"><span aria-hidden="true">{{ String(index + 1).padStart(2,'0') }}</span><b>{{ node.data.label || node.id }}</b><small>{{ node.data.unitId || node.type }} · {{ node.data.version || '未指定版本' }}</small></button>
          <div v-if="selected" class="inspector"><h3>{{ selected.data.label || selected.id }}</h3><p>{{ selected.data.detail || '暂无单元说明' }}</p><div><b>输入</b><span>{{ selected.data.inputs?.join('、') || '无' }}</span></div><div><b>输出</b><span>{{ selected.data.outputs?.join('、') || '无' }}</span></div><div><b>执行归属</b><span>{{ selected.data.executor || '未指定' }}</span></div></div>
        </aside>
      </div>

    </template>
  </section>
</template>

<style scoped>
.page{max-width:1600px;margin:0 auto;color:#1b302d}.back{display:inline-flex;min-height:38px;align-items:center;margin-bottom:12px;text-decoration:none;color:#167765;font-size:13px}.back:hover{text-decoration:underline}.page header{display:flex;align-items:flex-start;justify-content:space-between;gap:18px;margin-bottom:16px}.eyebrow{margin:0 0 7px;color:#63766f;font-size:12px;font-weight:650}.page h1{margin:0;font-size:28px;line-height:1.2}.page header p{margin:8px 0;color:#788681;font-size:14px;line-height:1.5}.page header small,.page header small a{color:#788681;font-size:12px;overflow-wrap:anywhere}.badge{padding:5px 10px;border-radius:999px;background:#eaf3ec;color:#276749;font-size:12px;white-space:nowrap}.notice{margin-bottom:14px;padding:12px 14px;display:flex;gap:9px;border:1px solid #e5ddc5;border-radius:8px;background:#faf7ef;color:#6d5b35;font-size:13px;line-height:1.5}.notice b{white-space:nowrap}.workspace{display:grid;grid-template-columns:minmax(0,1fr) 330px;gap:14px;align-items:start}.graph{height:min(70vh,760px);min-height:460px;overflow:hidden;border:1px solid #e2e8e2;border-radius:11px;background-color:#fafcfb;background-image:radial-gradient(#dce5e1 1px,transparent 1px);background-size:18px 18px}.vue-flow{background:transparent}:deep(.vue-flow__node){width:180px;padding:0;border:0;border-radius:0;background:transparent;box-shadow:none}.vue-flow__edge-path{stroke:#93aa9f;stroke-width:2}.workspace aside{max-height:min(70vh,760px);overflow:auto;padding:16px;border:1px solid #e2e8e2;border-radius:11px;background:#fff}.aside-head{display:flex;align-items:center;justify-content:space-between;gap:12px;margin-bottom:11px}.aside-head h2{margin:0;font-size:17px}.aside-head span{color:#788681;font-size:13px}.unit{width:100%;min-height:58px;margin:6px 0;padding:10px;display:grid;grid-template-columns:32px minmax(0,1fr);gap:3px 9px;border:1px solid #e5ece9;border-radius:8px;background:#fff;text-align:left;cursor:pointer}.unit:hover{background:#f8f9f6}.unit.active{border-color:#7ca99a;background:#f1f7f4;box-shadow:inset 3px 0 #167765}.unit>span{grid-row:span 2;align-self:center;color:#677b72;font-size:12px;font-variant-numeric:tabular-nums}.unit b{font-size:14px;line-height:1.35;overflow-wrap:anywhere}.unit small{color:#788681;font-size:12px;overflow-wrap:anywhere}.inspector{margin-top:15px;padding-top:15px;border-top:1px solid #e5ece9}.inspector h3{margin:0 0 8px;font-size:16px;overflow-wrap:anywhere}.inspector p{margin:0 0 10px;color:#455a52;font-size:13px;line-height:1.55}.inspector div{padding:9px 0;display:grid;grid-template-columns:90px minmax(0,1fr);gap:12px;border-top:1px solid #edf1ef;font-size:13px;line-height:1.45}.inspector div b{color:#788681}.inspector div span{overflow-wrap:anywhere}.state{min-height:180px;display:grid;place-items:center;border:1px dashed #cbd8d4;border-radius:11px;background:#fff;color:#788681;font-size:14px}.error{padding:12px 14px;border:1px solid #f0c8c4;border-radius:8px;background:#fff6f5;color:#922a23;font-size:13px}
@media(max-width:1000px){.workspace{grid-template-columns:minmax(0,1fr) 290px}.graph{min-height:420px}}
@media(max-width:760px){.workspace{grid-template-columns:1fr}.graph{height:52vh;min-height:340px}.workspace aside{max-height:none}.unit{min-height:60px}}
@media(max-width:480px){.page header{flex-direction:column}.page h1{font-size:24px}.notice{align-items:flex-start;flex-direction:column}.graph{height:45vh;min-height:300px}.workspace aside{padding:13px}}
/* Give the task DAG the full content width; keep its unit inspector below it. */
.workspace{grid-template-columns:minmax(0,1fr)}
.graph{height:min(52vh,520px);min-height:400px}
.workspace aside{max-height:none;overflow:visible;display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:8px}
.aside-head,.inspector{grid-column:1/-1}
.unit{margin:0}
@media(max-width:760px){.workspace aside{grid-template-columns:repeat(2,minmax(0,1fr))}.graph{height:52vh;min-height:420px}}
@media(max-width:480px){.workspace aside{grid-template-columns:1fr}.graph{height:max(45vh,620px);min-height:620px}}
.graph{position:relative}
.graph-fit{position:absolute;z-index:5;top:12px;right:12px;min-height:36px;padding:0 12px;border:1px solid #dce5e1;border-radius:7px;background:#fff;color:#1b302d;font-size:12px;box-shadow:0 2px 7px rgb(24 53 43 / 7%)}
.graph-fit:hover{border-color:#8caa9e;background:#f5f8f6}
</style>
