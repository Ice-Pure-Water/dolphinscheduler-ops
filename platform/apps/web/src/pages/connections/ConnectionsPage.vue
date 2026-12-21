<script setup lang="ts">
import { computed, nextTick, onMounted, ref, watch } from 'vue'

type ConfigField = { name: string; label: string; type: 'string' | 'number' | 'url'; required: boolean; placeholder?: string }
type ConnectorModule = { id: string; name: string; kind: string; connectionKind: string; configFields?: ConfigField[]; secretFields?: string[]; authMode?: string; authModes?: string[] }
type Connection = { id: string; projectId: string; name: string; moduleId?: string | null; connectionType?: string; typeId?: string; environment: string; settings?: Record<string, string | number>; authMode?: string; hasSecretRef: boolean; status: string; revision: number }
type Project = { id: string; name: string }
const rows = ref<Connection[]>([]), modules = ref<ConnectorModule[]>([]), projects = ref<Project[]>([])
const loading = ref(true), saving = ref(false), error = ref(''), formError = ref(''), notice = ref(''), query = ref(''), projectFilter = ref('')
const editing = ref<Connection | null>(null), showForm = ref(false), formDialog = ref<HTMLDialogElement | null>(null), returnFocus = ref<HTMLElement | null>(null)
const form = ref({ name: '', moduleId: '', environment: 'dev', projectId: '', settings: {} as Record<string, string | number>, authMode: '', secretRef: '', clearSecretRef: false })

const connectorModules = computed(() => modules.value.filter(module => module.kind === 'connector'))
const selectedModule = computed(() => connectorModules.value.find(module => module.id === form.value.moduleId))
const safeFields = computed(() => (selectedModule.value?.configFields ?? []).filter(field => {
  const name = field.name.toLowerCase()
  return !(selectedModule.value?.secretFields ?? []).some(secret => secret.toLowerCase() === name) && !/(password|passwd|token|secret|api.?key|credential|private.?key)/i.test(name)
}))
const isDolphinScheduler = computed(() => selectedModule.value?.connectionKind === 'dolphinscheduler')
const hasSecretFields = computed(() => (selectedModule.value?.secretFields?.length ?? 0) > 0 && (!isDolphinScheduler.value || form.value.authMode === 'api_key'))
const requiresSecretRef = computed(() => isDolphinScheduler.value ? form.value.authMode === 'api_key' : selectedModule.value?.authMode === 'api_key')
const editingHasSecretRef = computed(() => Boolean(editing.value?.hasSecretRef))
const filtered = computed(() => rows.value.filter(row => (!projectFilter.value || row.projectId === projectFilter.value) && `${row.name} ${moduleFor(row)?.name ?? row.moduleId ?? row.connectionType ?? row.typeId ?? ''} ${row.environment}`.toLowerCase().includes(query.value.toLowerCase())))
const projectCount = computed(() => projects.value.length)

async function request(path: string, init?: RequestInit) {
  const response = await fetch(`/api/v1${path}`, { headers: { 'Content-Type': 'application/json', ...(init?.headers ?? {}) }, ...init })
  if (!response.ok) {
    const payload = await response.json().catch(() => ({}))
    const detail = payload.detail?.message ?? payload.detail ?? payload.error?.message
    throw new Error(typeof detail === 'string' ? detail : `请求失败（${response.status}）`)
  }
  return response.status === 204 ? null : response.json()
}
function moduleFor(row: Connection) {
  if (row.moduleId) return connectorModules.value.find(module => module.id === row.moduleId)
  const legacyKind = (row.connectionType ?? row.typeId ?? '').toLowerCase()
  return connectorModules.value.find(module => module.connectionKind.toLowerCase() === legacyKind || module.id.toLowerCase() === legacyKind)
}
function moduleName(row: Connection) { return moduleFor(row)?.name ?? row.moduleId ?? row.connectionType ?? row.typeId ?? '未知连接器' }
function environmentLabel(value: string) { return ({ dev: '开发', test: '测试', prod: '生产' } as Record<string, string>)[value] ?? value }
function statusLabel(value: string) { return value === 'draft' ? '草稿' : value === 'active' ? '启用' : value }
async function load() {
  loading.value = true; error.value = ''
  try {
    const [connections, moduleRows, projectRows] = await Promise.all([request('/connections'), request('/modules'), request('/projects')])
    rows.value = connections; modules.value = moduleRows; projects.value = projectRows
  } catch (cause) { error.value = cause instanceof Error ? cause.message : '读取连接失败' }
  finally { loading.value = false }
}
async function openForm(row: Connection | undefined) {
  returnFocus.value = document.activeElement instanceof HTMLElement ? document.activeElement : null
  editing.value = row ?? null
  const module = row ? moduleFor(row) : connectorModules.value[0]
  form.value = row
    ? { name: row.name, moduleId: module?.id ?? '', environment: row.environment, projectId: row.projectId, settings: { ...(row.settings ?? {}) }, authMode: row.authMode ?? module?.authMode ?? '', secretRef: '', clearSecretRef: false }
    : { name: '', moduleId: module?.id ?? '', environment: 'dev', projectId: projects.value[0]?.id ?? '', settings: {}, authMode: module?.authMode ?? '', secretRef: '', clearSecretRef: false }
  formError.value = ''; error.value = ''; notice.value = ''; showForm.value = true
  await nextTick()
  if (formDialog.value && typeof formDialog.value.showModal === 'function') formDialog.value.showModal()
  else formDialog.value?.setAttribute('open', '')
  formDialog.value?.querySelector<HTMLInputElement>('[name="connection-name"]')?.focus()
}
function closeForm() {
  if (formDialog.value?.open && typeof formDialog.value.close === 'function') formDialog.value.close()
  else formDialog.value?.removeAttribute('open')
  showForm.value = false; formError.value = ''; editing.value = null
  nextTick(() => returnFocus.value?.focus())
}
function selectModule(moduleId: string) {
  const module = connectorModules.value.find(item => item.id === moduleId)
  form.value.moduleId = moduleId; form.value.settings = {}; form.value.authMode = module?.authMode ?? ''; form.value.secretRef = ''; form.value.clearSecretRef = false; formError.value = ''
}
function selectAuthMode(authMode: string) {
  form.value.authMode = authMode
  if (authMode === 'oauth_session' && editingHasSecretRef.value) form.value.clearSecretRef = true
  if (authMode === 'api_key' && !editingHasSecretRef.value) form.value.clearSecretRef = false
}
function checkConfig() {
  const fieldsComplete = safeFields.value.filter(field => field.required).every(field => String(form.value.settings[field.name] ?? '').trim())
  const complete = form.value.projectId && form.value.name.trim() && selectedModule.value && fieldsComplete
  formError.value = ''
  notice.value = complete ? '必填字段已填写；没有进行网络连通性检查。' : ''
  if (!complete) formError.value = '请补齐项目、连接名称和模块要求的配置字段。此检查不会联网。'
}
async function save() {
  if (saving.value) return
  formError.value = ''; notice.value = ''
  try {
    if (!selectedModule.value) throw new Error('请选择连接器模块。')
    const enteredSecretRef = form.value.secretRef.trim()
    if (enteredSecretRef && !/^(vault|secret):\/\/\S+$/i.test(enteredSecretRef)) throw new Error('密钥引用必须使用 vault:// 或 secret:// URI；请勿填写凭据明文。')
    if (requiresSecretRef.value && !enteredSecretRef && !(editingHasSecretRef.value && !form.value.clearSecretRef)) throw new Error('请提供 API Key 密钥引用 URI。')
    if (isDolphinScheduler.value && form.value.authMode === 'oauth_session' && editingHasSecretRef.value && !form.value.clearSecretRef) throw new Error('切换到 OAuth 模式前请清空旧 API Key 引用。')
    const settings = Object.fromEntries(safeFields.value.filter(field => form.value.settings[field.name] !== '' && form.value.settings[field.name] !== undefined).map(field => [field.name, field.type === 'number' ? Number(form.value.settings[field.name]) : form.value.settings[field.name]]))
    const body = { projectId: form.value.projectId, name: form.value.name, moduleId: selectedModule.value.id, environment: form.value.environment, settings, ...(isDolphinScheduler.value ? { authMode: form.value.authMode } : {}), ...(form.value.clearSecretRef ? { clearSecretRef: true } : enteredSecretRef ? { secretRef: enteredSecretRef } : {}), ...(editing.value ? { revision: editing.value.revision } : {}) }
    saving.value = true
    await request(editing.value ? `/connections/${encodeURIComponent(editing.value.id)}` : '/connections', { method: editing.value ? 'PATCH' : 'POST', body: JSON.stringify(body) })
    const action = editing.value ? '连接已更新。' : '连接已创建。'
    closeForm(); notice.value = action; await load()
  } catch (cause) { formError.value = cause instanceof Error ? cause.message : '保存连接失败。' }
  finally { saving.value = false }
}
async function archive(row: Connection) {
  if (!window.confirm(`归档“${row.name}”？归档后，历史运行记录仍会保留。`)) return
  error.value = ''; notice.value = ''
  try { await request(`/connections/${encodeURIComponent(row.id)}`, { method: 'DELETE', headers: { 'If-Match': String(row.revision) }, body: JSON.stringify({ revision: row.revision }) }); notice.value = `连接“${row.name}”已归档。`; await load() }
  catch (cause) { error.value = cause instanceof Error ? cause.message : '归档连接失败。' }
}
function fieldInputType(field: ConfigField) { return field.type === 'url' ? 'url' : field.type === 'number' ? 'number' : 'text' }
function authModeLabel(authMode?: string) { return authMode === 'oauth_session' ? 'DS OAuth 会话' : authMode === 'api_key' ? 'API Key' : authMode ?? '模块认证' }
function createNew() { void openForm(undefined) }
watch(showForm, async visible => { if (!visible && formDialog.value?.open) formDialog.value.close() })
onMounted(load)
</script>

<template>
  <section class="connections-page">
    <header class="page-heading">
      <div><p class="eyebrow">项目资源</p><h1>连接管理</h1><p class="intro">连接实例属于项目，并引用平台连接器模块的配置规则。</p></div>
      <button class="primary" :disabled="!projectCount" @click="createNew">新建连接</button>
    </header>
    <div class="connection-summary"><b>{{ rows.length }}</b><span>个连接实例</span><i aria-hidden="true"></i><span>覆盖 {{ projectCount }} 个项目</span></div>
    <div class="toolbar">
      <label class="search-field"><span aria-hidden="true">⌕</span><input v-model="query" type="search" name="connection-search" aria-label="搜索连接" placeholder="搜索名称、模块或环境…"></label>
      <label class="filter-field"><span>项目</span><select v-model="projectFilter" name="connection-project-filter"><option value="">全部项目</option><option v-for="project in projects" :key="project.id" :value="project.id">{{ project.name }}</option></select></label>
      <span class="result-count" aria-live="polite">{{ filtered.length }} 个结果</span>
    </div>
    <p v-if="error" class="error" role="alert">{{ error }} <button class="text-button" @click="load">重试</button></p>
    <p v-if="notice" class="notice" role="status" aria-live="polite">{{ notice }}</p>
    <div v-if="loading" class="loading-state" role="status">正在读取连接实例…</div>
    <div v-else-if="filtered.length" class="connection-list">
      <article v-for="row in filtered" :key="row.id" class="connection-row">
        <span class="connector-mark" aria-hidden="true">{{ moduleName(row).slice(0, 1) }}</span>
        <div class="connection-main"><div class="connection-title"><h2>{{ row.name }}</h2><span class="status-tag">{{ statusLabel(row.status) }}</span></div>
          <p class="connection-meta"><span>{{ moduleName(row) }}</span><span>{{ projects.find(project => project.id === row.projectId)?.name ?? row.projectId }}</span><span>{{ environmentLabel(row.environment) }}</span><span v-if="row.moduleId === 'dolphinscheduler.connector'">{{ authModeLabel(row.authMode) }}</span></p>
          <p class="config-summary">{{ Object.entries(row.settings ?? {}).map(([key, value]) => `${key}: ${value}`).join('　·　') || '没有非敏感配置字段' }}</p>
          <span class="secret-state" :class="{ bound: row.hasSecretRef }"><i aria-hidden="true"></i>{{ row.hasSecretRef ? '密钥引用已绑定' : '未绑定密钥引用' }}</span>
        </div>
        <div class="row-actions"><button @click="openForm(row)">编辑</button><button class="danger" @click="archive(row)">归档</button></div>
      </article>
    </div>
    <div v-else-if="!loading && !error" class="empty"><b>{{ rows.length ? '没有匹配的连接' : '还没有连接实例' }}</b><span>{{ rows.length ? '调整搜索词或项目筛选条件。' : '选择平台连接器，为项目登记一个配置实例。' }}</span><button v-if="!rows.length && projectCount" class="primary" @click="createNew">新建连接</button></div>
    <div v-if="!projectCount && !loading" class="empty"><b>先创建项目</b><span>连接实例按项目归属；创建项目后即可登记连接。</span></div>

    <dialog v-if="showForm" ref="formDialog" class="form-dialog" aria-labelledby="connection-form-title" @cancel.prevent="closeForm" @click="($event.target === $event.currentTarget ? closeForm() : undefined)">
      <form @submit.prevent="save">
        <header class="dialog-heading"><div><p class="eyebrow">项目资源</p><h2 id="connection-form-title">{{ editing ? '编辑连接实例' : '新建连接实例' }}</h2><p>连接由项目持有；模块规则来自平台共享目录。</p></div><button class="icon-button" type="button" aria-label="关闭连接表单" @click="closeForm">×</button></header>
        <div class="form-grid">
          <label>所属项目<select v-model="form.projectId" name="projectId" required><option value="" disabled>选择项目</option><option v-for="project in projects" :key="project.id" :value="project.id">{{ project.name }}</option></select></label>
          <label>连接器模块<select :value="form.moduleId" name="moduleId" required :disabled="!form.projectId" @change="selectModule(($event.target as HTMLSelectElement).value)"><option value="" disabled>选择平台模块</option><option v-for="module in connectorModules" :key="module.id" :value="module.id">{{ module.name }}</option></select></label>
          <label>连接名称<input v-model.trim="form.name" name="connection-name" required maxlength="120" placeholder="例如：分析 Hive 集群"></label>
          <label>环境<select v-model="form.environment" name="environment"><option value="dev">开发</option><option value="test">测试</option><option value="prod">生产</option></select></label>
        </div>
        <section v-if="selectedModule" class="module-config"><div class="auth-mode"><template v-if="isDolphinScheduler"><label>认证方式<select :value="form.authMode" name="authMode" @change="selectAuthMode(($event.target as HTMLSelectElement).value)"><option value="api_key">API Key（DS Access Token）</option><option value="oauth_session">OAuth（DS 内置登录会话）</option></select></label><small v-if="form.authMode === 'oauth_session'">OAuth 使用 DolphinScheduler 自带登录流程；此处仅记录模式，会话授权和 API 验证尚未接通。</small><small v-else>使用 DS 签发的 Access Token，通过外部密钥引用保存；不会在平台保存明文。</small></template><template v-else><span>模块认证方式</span><b>{{ selectedModule.authMode ?? '由模块管理' }}</b><small>由平台模块固定。</small></template></div><div class="config-fields"><label v-for="field in safeFields" :key="field.name">{{ field.label }}<span v-if="field.required" class="required-mark">必填</span><input v-model="form.settings[field.name]" :name="`config-${field.name}`" :type="fieldInputType(field)" :placeholder="field.placeholder ?? field.label" :required="field.required" autocomplete="off"></label></div></section>
        <section v-if="hasSecretFields" class="secret-section"><p v-if="editingHasSecretRef && !form.clearSecretRef" class="secret-bound">此连接已绑定密钥引用。API 不会返回引用内容。</p><label>{{ isDolphinScheduler ? 'DS Access Token 密钥引用' : '凭据密钥引用' }}<input v-model.trim="form.secretRef" name="secretRef" type="text" :disabled="form.clearSecretRef" :required="requiresSecretRef && !editingHasSecretRef" placeholder="vault://team/resource 或 secret://team/resource" autocomplete="off"><small>仅接受 vault:// 或 secret:// URI。请勿粘贴凭据明文。</small></label><label v-if="editingHasSecretRef" class="clear-ref"><input v-model="form.clearSecretRef" type="checkbox" name="clearSecretRef">清空现有密钥引用</label></section>
        <p class="safety-note">检查配置只验证字段是否齐全，不会连接数据库、DolphinScheduler 或密钥服务。</p>
        <p v-if="formError" class="error form-error" role="alert">{{ formError }}</p>
        <p v-if="notice" class="notice" role="status" aria-live="polite">{{ notice }}</p>
        <footer class="dialog-actions"><button type="button" :disabled="saving" @click="checkConfig">检查配置</button><button type="button" :disabled="saving" @click="closeForm">取消</button><button class="primary" :disabled="saving">{{ saving ? '正在保存…' : editing ? '保存修改' : '保存连接' }}</button></footer>
      </form>
    </dialog>
  </section>
</template>

<style scoped>
.connections-page{max-width:1440px;margin:0 auto;color:#1b302d}.page-heading{display:flex;align-items:flex-start;justify-content:space-between;gap:24px}.page-heading h1{font-size:28px;line-height:1.2;margin:0}.page-heading p{margin:8px 0 0;color:#788681;font-size:14px;line-height:1.55}.eyebrow{margin:0 0 7px;color:#63766f;font-size:12px;letter-spacing:.06em;font-weight:650}.primary{min-height:42px;padding:0 16px;border:1px solid #167765;border-radius:8px;background:#167765;color:white;font-size:14px;font-weight:650}.primary:hover{background:#116453}.primary:disabled{opacity:.55}.connection-summary{margin:26px 0 18px;display:flex;align-items:center;gap:9px;color:#788681;font-size:13px}.connection-summary b{color:#1b302d;font-size:18px;font-variant-numeric:tabular-nums}.connection-summary i{width:4px;height:4px;margin:0 4px;border-radius:50%;background:#9aa8a2}.toolbar{display:flex;align-items:flex-end;gap:12px;margin-bottom:16px}.search-field{height:42px;max-width:560px;flex:1;display:flex;align-items:center;gap:10px;padding:0 12px;border:1px solid #cbd8d4;border-radius:8px;background:#fff;color:#62746e}.search-field span{font-size:20px}.search-field input{width:100%;border:0;background:transparent;font-size:14px;outline:none}.filter-field{display:grid;gap:5px;color:#354740;font-size:12px;font-weight:600}.filter-field select{height:42px;min-width:190px;padding:0 12px;border:1px solid #cbd8d4;border-radius:8px;background:#fff;font-size:14px}.result-count{margin-left:auto;padding-bottom:10px;color:#788681;font-size:13px;white-space:nowrap}.connection-list{overflow:hidden;border:1px solid #e2e8e2;border-radius:12px;background:#fff}.connection-row{min-width:0;padding:18px;display:flex;align-items:flex-start;gap:14px;border-bottom:1px solid #e9ede8}.connection-row:last-child{border-bottom:0}.connection-row:hover{background:#fbfcfc}.connector-mark{width:40px;height:40px;flex:none;display:grid;place-items:center;border-radius:10px;background:#e4f1eb;color:#167765;font-size:16px;font-weight:700}.connection-main{flex:1;min-width:0}.connection-title{display:flex;align-items:center;gap:10px}.connection-title h2{min-width:0;margin:0;font-size:16px;line-height:1.35;overflow-wrap:anywhere}.status-tag{padding:3px 8px;border-radius:999px;background:#eef3f1;color:#4e625a;font-size:12px;white-space:nowrap}.connection-meta{margin:6px 0;display:flex;flex-wrap:wrap;gap:6px 14px;color:#52635d;font-size:13px}.connection-meta span+span::before{content:'·';margin-right:14px;color:#9aa7a1}.config-summary{max-width:100%;margin:8px 0;color:#788681;font-size:13px;line-height:1.5;overflow-wrap:anywhere}.secret-state{display:inline-flex;align-items:center;gap:7px;color:#815b20;font-size:12px}.secret-state i{width:7px;height:7px;border-radius:50%;background:#c28a2f}.secret-state.bound{color:#276749}.secret-state.bound i{background:#3a8962}.row-actions{flex:none;display:flex;gap:8px}.row-actions button{min-height:38px;padding:0 12px;border:1px solid #e2e8e2;border-radius:7px;background:white;color:#243630;font-size:13px}.row-actions button:hover{background:#f0f3ef}.row-actions .danger{color:#a12d28}.empty,.loading-state{min-height:180px;padding:36px 20px;display:grid;align-content:center;justify-items:center;gap:9px;border:1px dashed #cbd8d4;border-radius:12px;background:rgb(255 255 255 / 65%);text-align:center;color:#788681;font-size:14px}.empty b{color:#1b302d;font-size:17px}.empty span{max-width:52ch;line-height:1.55}.form-dialog{width:min(680px,calc(100vw - 32px));max-width:none;max-height:min(90dvh,840px);padding:0;overflow:auto;border:1px solid #d6e0dc;border-radius:14px;background:#fff;color:#1b302d;box-shadow:0 18px 56px rgb(11 32 26 / 28%);overscroll-behavior:contain}.form-dialog::backdrop{background:rgb(9 25 21 / 56%);backdrop-filter:blur(2px)}.form-dialog form{padding:26px}.dialog-heading{display:flex;align-items:flex-start;justify-content:space-between;gap:18px;margin-bottom:20px}.dialog-heading h2{margin:0;font-size:21px}.dialog-heading p:not(.eyebrow){margin:7px 0 0;color:#788681;font-size:13px;line-height:1.5}.icon-button{width:40px;height:40px;flex:none;border:0;border-radius:8px;background:transparent;color:#52625d;font-size:25px}.icon-button:hover{background:#f1f5f3}.form-grid,.config-fields{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:16px}.form-dialog label{min-width:0;display:grid;gap:7px;color:#293b35;font-size:13px;font-weight:600}.form-dialog input:not([type=checkbox]),.form-dialog select{width:100%;min-height:42px;padding:0 11px;border:1px solid #cbd7d3;border-radius:7px;background:white;color:#1b302d;font-size:14px;font-weight:400}.form-dialog input:disabled{background:#f2f5f4}.module-config{margin-top:20px;padding-top:18px;border-top:1px solid #e6edeb}.auth-mode{margin-bottom:16px;padding:11px 13px;display:grid;grid-template-columns:auto 1fr;align-items:center;gap:3px 10px;border-radius:8px;background:#f3f7f5}.auth-mode span{color:#788681;font-size:12px}.auth-mode b{font-size:13px}.auth-mode small{grid-column:1/-1;color:#788681;font-size:12px}.required-mark{margin-left:5px;color:#a3332c;font-size:11px;font-weight:500}.secret-section{margin-top:18px;padding-top:18px;border-top:1px solid #e6edeb}.secret-section>label{max-width:100%}.secret-section small{color:#788681;font-size:12px;font-weight:400;line-height:1.5}.secret-bound{padding:10px 12px;border-radius:7px;background:#eff7f2;color:#276749;font-size:13px}.clear-ref{display:flex!important;grid-template-columns:auto 1fr;align-items:center;justify-content:flex-start;gap:8px!important;margin-top:12px!important}.clear-ref input{width:18px;height:18px;accent-color:#167765}.safety-note{margin:18px 0 0;padding:10px 12px;border-left:3px solid #c19b52;background:#faf7ef;color:#6f5c35;font-size:12px;line-height:1.5}.form-error{margin:12px 0 0}.dialog-actions{position:sticky;bottom:-26px;margin:20px -26px -26px;padding:14px 26px;display:flex;justify-content:flex-end;gap:9px;border-top:1px solid #e6edeb;background:rgb(255 255 255 / 96%)}.dialog-actions button{min-height:40px;padding:0 13px;border:1px solid #d2ddd8;border-radius:7px;background:#fff;color:#263a33;font-size:13px}.dialog-actions button.primary{border-color:#167765;background:#167765;color:#fff}.text-button{min-height:34px!important;padding:0 9px!important;border:0!important;background:transparent!important;color:#167765!important;text-decoration:underline;font-size:13px!important}
@media(max-width:760px){.toolbar{align-items:stretch;flex-wrap:wrap}.search-field{max-width:none;flex-basis:100%}.filter-field{flex:1}.filter-field select{min-width:0;width:100%}.result-count{align-self:center;padding-bottom:0}.connection-row{flex-wrap:wrap;padding:15px 13px;gap:10px}.connection-main{flex-basis:calc(100% - 52px)}.row-actions{width:100%;padding-left:50px}.row-actions button{min-height:42px;flex:1}.form-grid,.config-fields{grid-template-columns:1fr}.form-dialog form{padding:20px}.dialog-actions{bottom:-20px;margin:18px -20px -20px;padding:12px 20px}.page-heading{align-items:flex-start}.page-heading .primary{white-space:nowrap}}
@media(max-width:390px){.page-heading{flex-direction:column}.connection-summary{margin-top:20px}.row-actions{padding-left:0}.form-dialog{width:calc(100vw - 20px)}.form-dialog form{padding:16px}.dialog-actions{bottom:-16px;margin:16px -16px -16px;padding:10px 16px;gap:6px}.dialog-actions button{padding:0 9px}}
</style>
