<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'

interface ModuleItem { id: string; name: string; version: string; kind?: string; connectionKind?: string | null; configFields?: Array<string | { name: string; type?: string; required?: boolean }>; secretFields?: Array<string | { name: string }>; authMode?: string | null; capabilities?: string[]; unitCount?: number; dependencies?: string[]; enabled?: boolean }
interface Project { id: string; name: string }
const projects = ref<Project[]>([]), modules = ref<ModuleItem[]>([]), enabledIds = ref<string[]>([])
const projectId = ref(''), query = ref(''), kind = ref(''), loading = ref(true), projectLoading = ref(false), saving = ref(false)
const catalogError = ref(''), projectError = ref(''), notice = ref('')
const selectedProject = computed(() => projects.value.find(project => project.id === projectId.value))
const kinds = computed(() => [...new Set(modules.value.map(module => module.kind || 'other'))])
const filtered = computed(() => modules.value.filter(module => (!kind.value || module.kind === kind.value) && `${module.name} ${module.id} ${module.capabilities?.join(' ')}`.toLowerCase().includes(query.value.toLowerCase())))
const kindName = (value?: string) => ({ connector: '连接器', execution: '执行', observability: '观测', transform: '转换', utility: '工具' } as Record<string, string>)[value || ''] || '通用'
const authName = (value?: string | null) => ({ api_key: 'API Key', password: '用户名 / 密码', basic: '用户名 / 密码', api_key_or_basic: 'API Key 或用户名 / 密码' } as Record<string, string>)[value || ''] || '未声明'
async function request(path: string, init?: RequestInit) {
  const response = await fetch(`/api/v1${path}`, init)
  const payload = await response.json().catch(() => ({}))
  if (!response.ok) throw new Error(payload.detail?.message ?? payload.detail ?? `请求失败（${response.status}）`)
  return payload
}
async function loadProject() {
  if (!projectId.value) { enabledIds.value = []; return }
  const data = await request(`/projects/${encodeURIComponent(projectId.value)}/modules`)
  enabledIds.value = (Array.isArray(data) ? data : []).filter((module: ModuleItem) => module.enabled).map((module: ModuleItem) => module.id)
}
async function load() {
  loading.value = true; catalogError.value = ''; projectError.value = ''; notice.value = ''
  const [projectResult, moduleResult] = await Promise.allSettled([request('/projects'), request('/modules')])
  if (moduleResult.status === 'fulfilled') modules.value = Array.isArray(moduleResult.value) ? moduleResult.value : []
  else catalogError.value = moduleResult.reason instanceof Error ? moduleResult.reason.message : '读取平台模块失败'
  if (projectResult.status === 'fulfilled') {
    projects.value = Array.isArray(projectResult.value) ? projectResult.value : []
    if (!projects.value.some(project => project.id === projectId.value)) projectId.value = projects.value[0]?.id ?? ''
    if (!projects.value.length) enabledIds.value = []
    else {
      try { await loadProject() }
      catch (cause) { projectError.value = cause instanceof Error ? cause.message : '读取项目启用关系失败' }
    }
  } else projectError.value = projectResult.reason instanceof Error ? projectResult.reason.message : '读取项目列表失败'
  loading.value = false
}
async function changeProject() {
  projectLoading.value = true; projectError.value = ''; notice.value = ''; enabledIds.value = []
  try { await loadProject() }
  catch (cause) { projectError.value = cause instanceof Error ? cause.message : '读取项目启用关系失败' }
  finally { projectLoading.value = false }
}
async function save() {
  if (!projectId.value || saving.value) return
  saving.value = true; projectError.value = ''; notice.value = ''
  const projectName = selectedProject.value?.name ?? '所选项目'
  try {
    const data = await request(`/projects/${encodeURIComponent(projectId.value)}/modules`, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ moduleIds: enabledIds.value }) })
    if (Array.isArray(data)) enabledIds.value = data.filter((module: ModuleItem) => module.enabled).map((module: ModuleItem) => module.id)
    notice.value = `已保存“${projectName}”的模块启用配置。`
  } catch (cause) { projectError.value = cause instanceof Error ? cause.message : '保存项目启用配置失败' }
  finally { saving.value = false }
}
onMounted(load)
</script>
<template><section class="module-page">
<header class="page-head"><div><p class="eyebrow">平台资源</p><h1>模块目录</h1><p>平台统一维护可组合模块；项目按需启用，共享同一份模块定义。</p></div><span class="scope-tag">平台级共享资源</span></header>
<section class="catalog-section"><div class="section-head"><div><h2>平台模块</h2><p>{{modules.length}} 个共享模块，供各项目选择使用</p></div></div>
<div class="filters"><label>搜索模块<input v-model="query" type="search" name="module-search" placeholder="名称、标识或能力…"></label><label>模块类型<select v-model="kind" name="module-kind-filter"><option value="">全部类型</option><option v-for="k in kinds" :key="k" :value="k">{{kindName(k)}}</option></select></label></div>
<p v-if="catalogError" role="alert" class="message error">{{catalogError}} <button @click="load">重试</button></p><p v-if="notice" role="status" class="message success" aria-live="polite">{{notice}}</p><p v-if="loading" role="status" class="empty">正在读取平台模块…</p>
<div v-else-if="filtered.length" class="catalog"> <article v-for="m in filtered" :key="m.id" class="module"><header><div><h3>{{m.name}}</h3><code>{{m.id}} · v{{m.version}}</code></div><span class="kind">{{kindName(m.kind)}}</span></header><p class="meta">{{m.unitCount||0}} 个单元 <span>·</span> {{m.capabilities?.length||0}} 项能力 <span v-if="m.connectionKind">· {{m.connectionKind}}</span></p><dl><div><dt>认证</dt><dd>{{authName(m.authMode)}}</dd></div><div><dt>配置字段</dt><dd>{{(m.configFields||[]).map(f=>typeof f==='string'?f:f.name).join('、')||'无'}}</dd></div><div><dt>密钥字段</dt><dd>{{(m.secretFields||[]).map(f=>typeof f==='string'?f:f.name).join('、')||'无'}}</dd></div><div><dt>能力</dt><dd>{{m.capabilities?.join('、')||'未登记'}}</dd></div><div><dt>依赖</dt><dd>{{m.dependencies?.join('、')||'无'}}</dd></div></dl></article></div><p v-else-if="!loading" class="empty">{{modules.length?'没有符合条件的模块':'平台目录中还没有模块'}}</p></section>
<section class="project-section"><div class="section-head"><div><h2>项目启用配置</h2><p>只记录项目是否使用平台模块，不会复制或拥有模块定义。</p></div><button class="primary" :disabled="!projectId||loading||projectLoading||saving||!modules.length" @click="save">{{saving?'正在保存…':'保存启用配置'}}</button></div><label class="project-picker">配置项目<select v-model="projectId" name="project-picker" :disabled="loading||projectLoading||saving" @change="changeProject"><option value="">选择项目</option><option v-for="p in projects" :key="p.id" :value="p.id">{{p.name}}</option></select></label><p v-if="projectError" role="alert" class="message error">{{projectError}} <button @click="changeProject">重试</button></p><p v-if="!loading&&!projects.length&&!projectError" class="empty">目前没有项目。平台模块仍可供浏览；创建项目后可设置启用关系。</p><p v-else-if="projectLoading" class="empty" role="status">正在读取项目模块启用关系…</p><ul v-else-if="projects.length&&!projectError" class="enable-list"><li v-for="m in modules" :key="m.id"><label><input v-model="enabledIds" type="checkbox" :value="m.id" :aria-label="`为${m.name}启用`" :disabled="!projectId||loading||projectLoading||saving"><span><b>{{m.name}}</b><small>{{m.id}} · {{kindName(m.kind)}}</small></span></label><span>{{enabledIds.includes(m.id)?'已启用':'未启用'}}</span></li></ul></section>
</section></template>
<style scoped>
.module-page{max-width:1440px;margin:auto;padding:32px clamp(20px,3vw,48px);color:#1b302d}.page-head,.section-head{display:flex;justify-content:space-between;align-items:flex-start;gap:20px}.page-head{margin-bottom:28px}.eyebrow{font-size:12px;letter-spacing:.08em;color:#63766f;margin:0 0 7px}.page-head h1{font-size:28px;margin:0}.page-head p,.section-head p{font-size:14px;line-height:1.55;color:#788681;margin:7px 0 0}.scope-tag,.kind{font-size:12px;border:1px solid #e2e8e2;border-radius:999px;padding:7px 11px;color:#245b4e;background:#eef5f2;white-space:nowrap}.catalog-section,.project-section{margin-bottom:32px}.section-head{align-items:center;margin-bottom:16px}.section-head h2{font-size:20px;margin:0}.filters{display:flex;gap:12px;margin-bottom:16px}.filters label,.project-picker{display:grid;gap:6px;font-size:13px;font-weight:600}.filters input,.filters select,.project-picker select{height:42px;min-width:220px;border:1px solid #cfdad6;border-radius:7px;background:white;padding:0 12px;font:inherit}.catalog{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,360px),1fr));gap:14px}.module{background:white;border:1px solid #e2e8e2;border-radius:10px;padding:18px}.module header{display:flex;justify-content:space-between;align-items:flex-start;gap:12px}.module h3{font-size:17px;margin:0 0 6px}.module code{font-size:12px;color:#788681;overflow-wrap:anywhere}.meta{font-size:13px;color:#788681;margin:14px 0}.module dl{margin:0}.module dl div{display:grid;grid-template-columns:100px 1fr;gap:10px;padding:9px 0;border-top:1px solid #edf1ef;font-size:13px;line-height:1.5}.module dt{color:#788681}.module dd{margin:0;overflow-wrap:anywhere}.project-section{border-top:1px solid #e2e8e2;padding-top:24px}.primary,button{min-height:42px;padding:0 14px;border-radius:7px;border:1px solid #cfdad6;background:white;color:#20332d;font:inherit;cursor:pointer}.primary{background:#167765;border-color:#167765;color:white;font-weight:700}.primary:disabled{opacity:.55;cursor:not-allowed}.project-picker{max-width:420px;margin:16px 0}.enable-list{list-style:none;padding:0;margin:0;background:white;border:1px solid #e2e8e2;border-radius:9px}.enable-list li{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:12px 16px;border-bottom:1px solid #edf1ef;font-size:13px}.enable-list li:last-child{border:0}.enable-list label{display:flex;align-items:center;gap:12px;cursor:pointer}.enable-list input{width:18px;height:18px;accent-color:#167765}.enable-list b,.enable-list small{display:block}.enable-list small{font-size:12px;color:#788681;margin-top:3px}.message,.empty{font-size:14px;padding:16px;border-radius:8px;background:#fff}.error{color:#9c2b22}.success{color:#276749}.empty{color:#788681}@media(max-width:640px){.module-page{padding:22px 16px}.page-head{flex-direction:column}.filters{display:grid;grid-template-columns:1fr}.filters input,.filters select{min-width:0;width:100%}.section-head{align-items:flex-start;flex-direction:column}.section-head .primary{width:100%}.module{padding:15px}.module dl div{grid-template-columns:82px 1fr}.enable-list li{padding:12px}.project-picker select{min-width:0;width:100%}}
</style>
