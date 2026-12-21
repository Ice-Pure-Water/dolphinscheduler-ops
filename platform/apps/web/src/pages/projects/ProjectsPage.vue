<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'

interface Project { id: string; name: string; description: string; status: string; revision: number; taskCount?: number }
const rows = ref<Project[]>([])
const search = ref('')
const loading = ref(false)
const saving = ref(false)
const archivingId = ref('')
const error = ref('')
const notice = ref('')
const editing = ref<Project | null>(null)
const showForm = ref(false)
const form = ref({ name: '', description: '' })
const filtered = computed(() => rows.value.filter(p => `${p.name} ${p.id} ${p.description}`.toLowerCase().includes(search.value.trim().toLowerCase())))

async function load() {
  loading.value = true; error.value = ''
  try { const r = await fetch('/api/v1/projects'); const data = await r.json(); if (!r.ok) throw new Error(data.detail?.message ?? data.detail ?? '读取项目失败'); rows.value = Array.isArray(data) ? data : data.items ?? [] }
  catch (e) { error.value = e instanceof Error ? e.message : '读取项目失败' }
  finally { loading.value = false }
}
function start(project?: Project) { editing.value = project ?? null; showForm.value = true; error.value = ''; form.value = { name: project?.name ?? '', description: project?.description ?? '' } }
function closeForm() { showForm.value = false; editing.value = null; error.value = '' }
async function save() {
  if (saving.value) return
  saving.value = true; error.value = ''
  try {
    const r = await fetch(editing.value ? `/api/v1/projects/${encodeURIComponent(editing.value.id)}` : '/api/v1/projects', { method: editing.value ? 'PATCH' : 'POST', headers: { 'Content-Type': 'application/json', ...(editing.value ? { 'If-Match': String(editing.value.revision) } : {}) }, body: JSON.stringify({ ...form.value }) })
    const data = await r.json().catch(() => ({})); if (!r.ok) throw new Error(data.detail?.message ?? data.detail ?? '保存失败')
    notice.value = editing.value ? '项目已更新。' : '项目已创建。'; closeForm(); await load()
  } catch (e) { error.value = e instanceof Error ? e.message : '保存失败' }
  finally { saving.value = false }
}
async function archive(project: Project) {
  if (!window.confirm(`归档项目“${project.name}”？项目会从常用列表中移除，历史任务记录会保留。`)) return
  archivingId.value = project.id; error.value = ''; notice.value = ''
  try { const r = await fetch(`/api/v1/projects/${encodeURIComponent(project.id)}`, { method: 'DELETE', headers: { 'If-Match': String(project.revision) } }); const data = await r.json().catch(() => ({})); if (!r.ok) throw new Error(data.detail?.message ?? data.detail ?? '归档失败'); notice.value = `项目“${project.name}”已归档。`; await load() }
  catch (e) { error.value = e instanceof Error ? e.message : '归档失败' }
  finally { archivingId.value = '' }
}
onMounted(load)
</script>

<template>
  <section class="page project-page">
    <header class="page-heading"><div><h1>项目</h1><p>每个项目分别管理任务与连接；平台模块目录由所有项目共享。</p></div><button class="primary" @click="start()">新建项目</button></header>
    <div class="list-tools"><label class="search"><span aria-hidden="true">⌕</span><input v-model="search" type="search" name="project-search" placeholder="搜索项目名称、标识或说明…" aria-label="搜索项目"></label><span class="result-count">{{ filtered.length }} 个项目</span></div>
    <p v-if="error" class="error" role="alert">{{ error }} <button class="text-button" @click="load">重试</button></p>
    <p v-if="notice" class="notice" role="status" aria-live="polite">{{ notice }}</p>
    <div v-if="loading" class="state" role="status">正在读取项目…</div>
    <div v-else-if="filtered.length" class="project-list">
      <article v-for="project in filtered" :key="project.id" class="project-row">
        <div class="project-mark" aria-hidden="true">P</div>
        <div class="project-info"><div class="project-title"><h2>{{ project.name }}</h2><span class="status" :class="project.status">{{ project.status === 'archived' ? '已归档' : '正常' }}</span></div><p>{{ project.description || '暂无说明' }}</p><div class="project-meta"><code>{{ project.id }}</code><span>{{ project.taskCount ?? 0 }} 个任务</span><span>修订 {{ project.revision }}</span></div></div>
        <div class="row-actions"><button @click="start(project)">编辑</button><button class="danger" :disabled="archivingId === project.id || project.status === 'archived'" @click="archive(project)">{{ archivingId === project.id ? '正在归档…' : '归档' }}</button></div>
      </article>
    </div>
    <div v-else-if="!error" class="empty"><strong>{{ search ? '没有匹配的项目' : '还没有项目' }}</strong><span>{{ search ? '检查关键词，或清空搜索条件。' : '创建项目后，可在项目内组织任务与连接。平台模块目录仍可供所有项目共享。' }}</span><button v-if="!search" class="primary" @click="start()">新建项目</button></div>

    <div v-if="showForm" class="overlay" @click.self="closeForm" @keydown.esc="closeForm"><form class="dialog" role="dialog" aria-modal="true" :aria-labelledby="'project-form-title'" @submit.prevent="save"><div class="dialog-heading"><div><h2 id="project-form-title">{{ editing ? '编辑项目' : '新建项目' }}</h2><p>项目拥有自己的任务和连接配置。</p></div><button type="button" class="close-button" aria-label="关闭" @click="closeForm">×</button></div>
      <label>项目名称<input v-model.trim="form.name" name="project-name" required maxlength="120" autocomplete="organization" placeholder="例如：JP 官方数据"></label>
      <label>说明<textarea v-model.trim="form.description" name="project-description" rows="3" maxlength="500" placeholder="说明项目的目标或范围…"></textarea></label>
      <p v-if="error" class="error" role="alert">{{ error }}</p><footer><button type="button" :disabled="saving" @click="closeForm">取消</button><button class="primary" :disabled="saving">{{ saving ? '正在保存…' : editing ? '保存修改' : '创建项目' }}</button></footer>
    </form></div>
  </section>
</template>

<style scoped>
.page{width:100%;max-width:1440px;margin:0 auto;padding:32px clamp(20px,3vw,48px);color:#1b302d}.page-heading{display:flex;align-items:flex-start;justify-content:space-between;gap:24px;margin-bottom:26px}.page h1{font-size:28px;line-height:1.2;letter-spacing:-.4px;margin:0}.page-heading p{margin:8px 0 0;color:#788681;font-size:14px;line-height:1.55}.primary{min-height:42px;padding:0 16px;border:1px solid #167765;border-radius:7px;background:#167765;color:#fff;font-size:14px;font-weight:650}.primary:hover{background:#125748}.list-tools{display:flex;align-items:center;gap:16px;margin-bottom:14px}.search{height:42px;max-width:520px;flex:1;display:flex;align-items:center;gap:10px;border:1px solid #d5dfdc;border-radius:7px;background:#fff;padding:0 12px;color:#62746e}.search span{font-size:20px}.search input{width:100%;border:0;outline:none;background:transparent;color:#1b302d;font:inherit;font-size:14px}.result-count{font-size:13px;color:#788681}.project-list{border:1px solid #e2e8e2;border-radius:9px;background:#fff;overflow:hidden}.project-row{display:flex;align-items:center;gap:16px;padding:18px 20px;border-bottom:1px solid #e8eeec}.project-row:last-child{border-bottom:0}.project-row:hover{background:#fafcfb}.project-mark{width:40px;height:40px;flex:none;display:grid;place-items:center;border-radius:9px;background:#e4f1eb;color:#167765;font-weight:700}.project-info{flex:1;min-width:0}.project-title{display:flex;align-items:center;gap:10px}.project-info h2{font-size:16px;line-height:1.35;margin:0;overflow-wrap:anywhere}.project-info p{font-size:14px;line-height:1.45;color:#788681;margin:5px 0 8px}.project-meta{display:flex;flex-wrap:wrap;gap:14px;color:#667771;font-size:12px}.project-meta code{font:12px ui-monospace,SFMono-Regular,Menlo,monospace;overflow-wrap:anywhere}.status{border-radius:999px;padding:3px 9px;background:#e8f3ed;color:#276749;font-size:12px;white-space:nowrap}.status.archived{background:#f0f2f1;color:#5e6b66}.row-actions{display:flex;gap:8px;flex:none}.row-actions button,.dialog footer button{min-height:38px;padding:0 12px;border:1px solid #d5dfdc;border-radius:6px;background:#fff;color:#243630;font:inherit;font-size:13px}.row-actions button:hover,.dialog footer button:hover{background:#f0f3ef}.row-actions .danger{color:#a12d28}.row-actions button:disabled{opacity:.55;cursor:not-allowed}.state,.empty{padding:56px 24px;text-align:center;color:#788681}.empty{display:grid;justify-items:center;gap:10px;border:1px solid #e2e8e2;border-radius:9px;background:#fff}.empty strong{font-size:17px;color:#1b302d}.empty span{max-width:520px;font-size:14px;line-height:1.6}.error,.notice{padding:12px 14px;border-radius:7px;font-size:14px;line-height:1.45}.error{color:#912d28;background:#fff0ee;border:1px solid #f2d2cf}.notice{color:#245e47;background:#eef7f1;border:1px solid #d5eadc}.text-button{border:0;background:transparent;color:#167765;text-decoration:underline}.overlay{position:fixed;z-index:100;inset:0;display:grid;place-items:center;padding:20px;background:#14262099;overscroll-behavior:contain}.dialog{width:min(520px,100%);max-height:min(90vh,800px);overflow:auto;padding:24px;border:1px solid #e2e8e2;border-radius:10px;background:#fff;box-shadow:0 20px 64px #0b201a38}.dialog-heading{display:flex;align-items:flex-start;justify-content:space-between;gap:16px;margin-bottom:22px}.dialog h2{margin:0;font-size:20px}.dialog-heading p{margin:6px 0 0;color:#788681;font-size:13px}.close-button{width:36px;height:36px;border:0;border-radius:6px;background:transparent;color:#52625d;font-size:24px}.dialog label{display:grid;gap:7px;margin:16px 0;color:#293b35;font-size:14px;font-weight:600}.dialog input,.dialog textarea{width:100%;min-height:42px;padding:9px 11px;border:1px solid #cbd7d3;border-radius:6px;background:#fff;color:#1b302d;font:inherit;font-size:14px;font-weight:400}.dialog textarea{resize:vertical}.dialog footer{display:flex;justify-content:flex-end;gap:9px;margin-top:22px}.page :focus-visible{outline:3px solid #268c77;outline-offset:2px}@media(max-width:700px){.page{padding:24px 16px}.page-heading{align-items:flex-start;gap:12px}.page h1{font-size:24px}.page-heading p{font-size:13px}.page-heading .primary{min-height:40px;padding:0 11px;white-space:nowrap}.project-row{align-items:flex-start;gap:11px;padding:15px 13px}.project-mark{width:34px;height:34px}.project-info h2{font-size:15px}.project-info p{font-size:13px}.project-title{flex-wrap:wrap;gap:6px}.project-meta{gap:6px 11px}.row-actions{width:100%;padding-left:45px}.row-actions button{min-height:40px;flex:1}.list-tools{gap:10px}.result-count{white-space:nowrap}}@media(max-width:380px){.page{padding:20px 12px}.page-heading{flex-direction:column}.page-heading .primary{align-self:flex-end}.project-row{gap:9px;padding:13px 10px}.row-actions{padding-left:42px}}
</style>
