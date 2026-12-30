<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'

interface Provider {
  id: string
  name: string
  installed: boolean
  version: string | null
  status: 'installed_unverified' | 'not_installed'
  authentication: 'not_checked'
  canChat: boolean
  protocol: string
}

interface AgentJob {
  id: string
  kind: string
  status: string
  stage: string
  projectCode: string | null
  workflowCode: string | null
  dsInstanceId: string | null
  cancelRequested: boolean
  createdAt: string
}

interface ApprovalItem {
  jobId: string
  jobKind: string
  projectCode: string | null
  workflowCode: string | null
  approvalId: string
  changeSetId: string
  changeDigest: string
  baselineDigest: string
  requestedBy: string | null
  expiresAt: string
}

interface ChatMessage { role: 'user' | 'assistant'; content: string }

const providers = ref<Provider[]>([])
const selectedId = ref('')
const loading = ref(false)
const error = ref('')
const dsLoading = ref(false)
const dsError = ref('')
const dsStatus = ref<{ status: string; version: string | null; message: string | null; policy?: { dsAclAuthoritative: boolean; resourcePathMode: 'prefix_allowlist' | 'ds_acl_global'; resourceDeleteGlobalScanConfirmed: boolean }; tools: { name: string; access: string }[] } | null>(null)
const jobs = ref<AgentJob[]>([])
const jobsLoading = ref(false)
const jobsError = ref('')
const approvalKey = ref('')
const approverId = ref('')
const approvals = ref<ApprovalItem[]>([])
const approvalError = ref('')
const approvalBusy = ref(false)
const reconcileEvidence = ref<Record<string, string>>({})
const messages = ref<ChatMessage[]>([])
const draft = ref('')
const sending = ref(false)
const chatError = ref('')
const selected = computed(() => providers.value.find(provider => provider.id === selectedId.value) ?? null)

function statusText(provider: Provider) {
  return provider.installed ? '已安装 · 未验证登录' : '未安装'
}

function toolAccessText(access: string) {
  if (access === 'preview_only') return '仅预览'
  if (access === 'write_ds_acl') return '写入 · DS ACL 授权'
  if (access === 'write_ds_acl_resource_path_bounded') return '资源写入 · DS ACL + 路径范围'
  return '只读'
}

async function loadProviders() {
  loading.value = true
  error.value = ''
  try {
    const response = await fetch('/api/v1/agents/providers')
    if (!response.ok) throw new Error(`API 返回 ${response.status}`)
    const payload = await response.json()
    providers.value = Array.isArray(payload.items) ? payload.items : []
    if (!selectedId.value || !providers.value.some(provider => provider.id === selectedId.value)) {
      selectedId.value = providers.value.find(provider => provider.installed)?.id ?? providers.value[0]?.id ?? ''
    }
  } catch (cause) {
    error.value = cause instanceof Error ? cause.message : '读取 Agent CLI 状态失败'
  } finally {
    loading.value = false
  }
}

async function loadDsStatus() {
  dsLoading.value = true
  dsError.value = ''
  try {
    const response = await fetch('/api/v1/ds/workbench-status')
    if (!response.ok) throw new Error(`API 返回 ${response.status}`)
    dsStatus.value = await response.json()
  } catch (cause) {
    dsError.value = cause instanceof Error ? cause.message : '读取 DS API 状态失败'
  } finally {
    dsLoading.value = false
  }
}

async function loadJobs() {
  jobsLoading.value = true
  jobsError.value = ''
  try {
    const response = await fetch('/api/v1/ds/jobs?limit=20')
    if (!response.ok) throw new Error(`API 返回 ${response.status}`)
    const payload = await response.json()
    jobs.value = Array.isArray(payload.items) ? payload.items : []
  } catch (cause) {
    jobsError.value = cause instanceof Error ? cause.message : '读取 Agent 作业失败'
  } finally {
    jobsLoading.value = false
  }
}

async function loadApprovals() {
  approvalBusy.value = true
  approvalError.value = ''
  try {
    const response = await fetch('/api/v1/ds/approvals/pending?limit=50', {
      headers: { 'x-ds-approval-key': approvalKey.value, 'x-ds-approver-id': approverId.value },
    })
    const payload = await response.json()
    if (!response.ok) throw new Error(payload.detail?.message ?? `API 返回 ${response.status}`)
    approvals.value = payload.items ?? []
  } catch (cause) {
    approvalError.value = cause instanceof Error ? cause.message : '审批列表读取失败'
  } finally {
    approvalBusy.value = false
  }
}

async function decideApproval(item: ApprovalItem, decision: 'approved' | 'rejected') {
  approvalBusy.value = true
  approvalError.value = ''
  try {
    const response = await fetch(`/api/v1/ds/jobs/${encodeURIComponent(item.jobId)}/approvals/${encodeURIComponent(item.approvalId)}/decision`, {
      method: 'POST', headers: { 'Content-Type': 'application/json', 'x-ds-approval-key': approvalKey.value },
      body: JSON.stringify({ decision, approver_id: approverId.value }),
    })
    const payload = await response.json()
    if (!response.ok) throw new Error(payload.detail?.message ?? `API 返回 ${response.status}`)
    await loadApprovals()
    await loadJobs()
  } catch (cause) {
    approvalError.value = cause instanceof Error ? cause.message : '审批决策失败'
  } finally {
    approvalBusy.value = false
  }
}

async function reconcileJob(job: AgentJob, outcome: 'succeeded' | 'failed') {
  const evidence = (reconcileEvidence.value[job.id] ?? '').trim()
  if (evidence.length < 8) { approvalError.value = '请填写至少 8 个字符的 DS 核对证据'; return }
  approvalBusy.value = true
  approvalError.value = ''
  try {
    const response = await fetch(`/api/v1/ds/jobs/${encodeURIComponent(job.id)}/reconcile`, {
      method: 'POST', headers: { 'Content-Type': 'application/json', 'x-ds-approval-key': approvalKey.value },
      body: JSON.stringify({ outcome, project_code: job.projectCode, remote_object_id: job.dsInstanceId ?? job.workflowCode, evidence, operator_id: approverId.value }),
    })
    const payload = await response.json()
    if (!response.ok) throw new Error(payload.detail?.message ?? `API 返回 ${response.status}`)
    await loadJobs()
  } catch (cause) {
    approvalError.value = cause instanceof Error ? cause.message : '人工核对结清失败'
  } finally {
    approvalBusy.value = false
  }
}

function jobStatusText(status: string) {
  return ({ queued: '排队中', planning: '处理中', approval_required: '等待审批', executing: '执行中', succeeded: '已完成', failed: '失败', reconcile_required: '待核对', cancelled: '已取消' } as Record<string, string>)[status] ?? `未知状态：${status}`
}

async function sendMessage() {
  const content = draft.value.trim()
  if (!content || !selected.value?.canChat || sending.value) return
  messages.value.push({ role: 'user', content })
  draft.value = ''
  chatError.value = ''
  sending.value = true
  try {
    const response = await fetch('/api/v1/agents/chat', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ provider_id: selectedId.value, messages: messages.value.slice(-40) }),
    })
    const payload = await response.json()
    if (!response.ok) throw new Error(payload.detail?.message ?? `API 返回 ${response.status}`)
    messages.value.push({ role: 'assistant', content: payload.response })
  } catch (cause) {
    chatError.value = cause instanceof Error ? cause.message : 'Agent CLI 请求失败'
  } finally {
    sending.value = false
  }
}

function dsStatusText(status: string) {
  return ({ openapi_reachable: 'OpenAPI 可读', not_configured: '未配置', error: '连接失败' } as Record<string, string>)[status] ?? '状态未知'
}

onMounted(() => { void loadProviders(); void loadDsStatus(); void loadJobs() })
</script>

<template>
  <section class="agent-chat-panel" aria-labelledby="agent-chat-title">
    <header class="agent-chat-heading">
      <div>
        <p class="agent-eyebrow">AI 协作</p>
        <h2 id="agent-chat-title">Agent 对话</h2>
        <p>选择本机 CLI 进行对话。当前对话不连接终端或 DS MCP；DS 查询由独立 MCP 客户端承担，生命周期操作由 DolphinScheduler 原生界面承接。</p>
      </div>
      <button type="button" class="refresh-providers" :disabled="loading" @click="loadProviders">
        {{ loading ? '检查中…' : '刷新 CLI 状态' }}
      </button>
    </header>

    <p v-if="error" class="agent-error" role="alert">无法读取 Agent 状态：{{ error }}</p>

    <section class="ds-tool-status" aria-label="DolphinScheduler API 和 MCP 工具状态">
      <div class="ds-status-heading">
        <div><b>DS API 与 MCP 工具目录</b><span class="ds-connection" :class="dsStatus?.status ?? 'unknown'">{{ dsLoading ? '检查中…' : dsStatus ? dsStatusText(dsStatus.status) : '未检查' }}<template v-if="dsStatus?.version"> · {{ dsStatus.version }}</template></span></div>
        <button type="button" :disabled="dsLoading" @click="loadDsStatus">刷新连接</button>
      </div>
      <p v-if="dsError" class="ds-status-error" role="alert">{{ dsError }}</p>
      <p v-else-if="dsStatus?.message" class="ds-status-message">{{ dsStatus.message }}</p>
      <p v-if="dsStatus?.policy" class="ds-policy-state">工作流授权：{{ dsStatus.policy.dsAclAuthoritative ? 'DS Token 用户 ACL' : '未确认' }} · 资源路径：{{ dsStatus.policy.resourcePathMode === 'prefix_allowlist' ? '按前缀限制' : 'DS ACL 全局范围' }}<span v-if="!dsStatus.policy.resourceDeleteGlobalScanConfirmed"> · 资源删除全局引用扫描未确认</span></p>
      <ul v-if="dsStatus?.tools?.length" class="ds-tool-list">
        <li v-for="tool in dsStatus.tools" :key="tool.name"><code>{{ tool.name }}</code><span>{{ toolAccessText(tool.access) }}</span></li>
      </ul>
      <a class="audit-link" href="/api/v1/ds/audit" target="_blank" rel="noopener noreferrer">查看 MCP 工具调用审计 ↗</a>
    </section>

    <section class="agent-jobs" aria-label="Agent 作业状态">
      <div class="jobs-heading"><div><b>Agent 作业</b><span>这里只显示 Agent 自身处理进度，不复制 DS 实例状态</span></div><button type="button" :disabled="jobsLoading" @click="loadJobs">{{ jobsLoading ? '刷新中…' : '刷新作业' }}</button></div>
      <p v-if="jobsError" class="ds-status-error" role="alert">{{ jobsError }}</p>
      <p v-else-if="!jobs.length" class="jobs-empty">{{ jobsLoading ? '读取中…' : '暂无 Agent 作业' }}</p>
      <ul v-else class="job-list">
        <li v-for="job in jobs" :key="job.id">
          <span class="job-status" :class="job.status">{{ jobStatusText(job.status) }}</span>
          <span class="job-target">{{ job.projectCode && job.workflowCode ? `项目 ${job.projectCode} · 工作流 ${job.workflowCode}` : job.kind }}</span>
          <code>{{ job.stage }}</code>
          <time :datetime="job.createdAt">{{ new Date(job.createdAt).toLocaleString() }}</time>
          <span v-if="job.cancelRequested" class="job-cancel">取消待处理</span>
        </li>
      </ul>
      <details class="operator-panel">
        <summary>审批与人工核对</summary>
        <p>operator key 仅用于本次页面会话，不会保存。先从 DS 回读确认远端状态，再结清 reconcile 作业。</p>
        <div class="operator-credentials">
          <label>审批人 ID<input v-model="approverId" autocomplete="off"></label>
          <label>Operator key<input v-model="approvalKey" type="password" autocomplete="off"></label>
          <button type="button" :disabled="approvalBusy || !approvalKey || !approverId" @click="loadApprovals">{{ approvalBusy ? '处理中…' : '读取待审批' }}</button>
        </div>
        <p v-if="approvalError" class="ds-status-error" role="alert">{{ approvalError }}</p>
        <ul v-if="approvals.length" class="approval-list">
          <li v-for="approval in approvals" :key="approval.approvalId">
            <span>作业 {{ approval.jobKind }} · {{ approval.projectCode ?? '项目未知' }} / {{ approval.workflowCode ?? '工作流未知' }}</span>
            <code>{{ approval.changeDigest.slice(0, 12) }}</code>
            <button type="button" :disabled="approvalBusy" @click="decideApproval(approval, 'approved')">批准</button>
            <button type="button" :disabled="approvalBusy" @click="decideApproval(approval, 'rejected')">拒绝</button>
          </li>
        </ul>
        <p v-else class="jobs-empty">{{ approvalBusy ? '读取中…' : '暂无已读取的待审批项' }}</p>
        <div v-for="job in jobs.filter(item => item.status === 'reconcile_required')" :key="`reconcile-${job.id}`" class="reconcile-row">
          <label>作业 {{ job.id.slice(0, 8) }} · DS 对象 {{ job.dsInstanceId ?? job.workflowCode ?? '未绑定' }} 核对证据<textarea v-model="reconcileEvidence[job.id]" rows="2" maxlength="2000"></textarea></label>
          <button type="button" :disabled="approvalBusy || !approvalKey || !approverId" @click="reconcileJob(job, 'succeeded')">核实成功</button>
          <button type="button" :disabled="approvalBusy || !approvalKey || !approverId" @click="reconcileJob(job, 'failed')">核实失败</button>
        </div>
      </details>
    </section>

    <div class="agent-chat-body">
      <aside class="agent-picker" aria-label="Agent CLI 选择">
        <label for="agent-provider">选择 Agent CLI</label>
        <select id="agent-provider" v-model="selectedId" :disabled="loading || !providers.length">
          <option v-for="provider in providers" :key="provider.id" :value="provider.id">{{ provider.name }}</option>
        </select>
        <div v-if="selected" class="provider-status" :class="{ installed: selected.installed }" aria-live="polite">
          <span class="provider-dot" aria-hidden="true"></span>
          <span>{{ statusText(selected) }}</span>
        </div>
        <dl v-if="selected" class="provider-details">
          <div><dt>版本</dt><dd>{{ selected.version || '未检测到' }}</dd></div>
          <div><dt>认证</dt><dd>未检查</dd></div>
          <div><dt>协议</dt><dd>{{ selected.protocol }}</dd></div>
        </dl>
        <p v-if="selected && selected.installed && !selected.canChat" class="provider-hint">{{ selected.name }} 已安装；该 CLI 的安全聊天适配器尚未就绪。</p>
        <p v-else-if="selected && !selected.installed" class="provider-hint">安装 {{ selected.name }} 后可重新检查。</p>
      </aside>

      <div class="agent-conversation">
        <div v-if="!messages.length" class="conversation-state" role="status" aria-live="polite">
          <span class="conversation-mark" aria-hidden="true">✳</span>
          <strong>{{ selected?.installed ? `${selected.name} 已检测到` : '选择一个已安装的 Agent' }}</strong>
          <p>{{ selected?.canChat ? '使用本机 CLI 配置的登录或 API Key。对话不写入平台数据库；本阶段不会执行终端工具或调用 DS 工具。' : selected?.installed ? '此 CLI 已检测到，但安全隔离适配器尚未通过验证，暂不可对话。' : '安装并完成安全适配的 Agent CLI 后，可通过本机认证开始对话。' }}</p>
        </div>
        <div v-else class="conversation-transcript" aria-live="polite" aria-relevant="additions text">
          <article v-for="(message, index) in messages" :key="index" class="chat-message" :class="message.role">
            <span>{{ message.role === 'user' ? '你' : selected?.name ?? 'Agent' }}</span>
            <p>{{ message.content }}</p>
          </article>
          <p v-if="sending" class="chat-thinking" role="status">{{ selected?.name }} 正在回复…</p>
        </div>
        <p v-if="chatError" class="chat-error" role="alert">{{ chatError }}</p>
        <form class="agent-composer" @submit.prevent="sendMessage">
          <label class="sr-only" for="agent-message">发送给 Agent 的消息</label>
          <textarea id="agent-message" v-model="draft" :disabled="!selected?.canChat || sending" rows="2" placeholder="输入消息，Ctrl/⌘ + Enter 发送…" @keydown.ctrl.enter.prevent="sendMessage" @keydown.meta.enter.prevent="sendMessage"></textarea>
          <button type="submit" :disabled="!selected?.canChat || sending || !draft.trim()" aria-label="发送消息">{{ sending ? '等待…' : '发送' }}</button>
        </form>
      </div>
    </div>
  </section>
</template>

<style scoped>
.agent-chat-panel { margin: 0 0 24px; overflow: hidden; border: 1px solid #dce5e1; border-radius: 11px; background: #fff; }
.agent-chat-heading { padding: 17px 20px; display: flex; align-items: center; justify-content: space-between; gap: 16px; border-bottom: 1px solid #e9efec; }
.agent-eyebrow { margin: 0 0 5px; color: #64766f; font-size: 11px; font-weight: 650; letter-spacing: .05em; }
.agent-chat-heading h2 { margin: 0; color: #1b302d; font-size: 18px; }
.agent-chat-heading p:last-child { margin: 5px 0 0; color: #71817b; font-size: 13px; }
.refresh-providers { min-height: 38px; padding: 0 12px; border: 1px solid #d6e0dc; border-radius: 7px; background: #fff; color: #2d433b; font-size: 13px; }
.refresh-providers:hover { background: #f5f8f6; }
.refresh-providers:disabled { opacity: .65; cursor: wait; }
.agent-error { margin: 12px 18px 0; padding: 10px 12px; border-radius: 7px; background: #fff4f2; color: #942f28; font-size: 13px; }
.ds-tool-status { margin: 12px 18px 0; padding: 12px 14px; border: 1px solid #e2eae5; border-radius: 8px; background: #f8faf8; }
.ds-status-heading { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
.ds-status-heading>div { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; color: #33483e; font-size: 12px; }
.ds-status-heading button { min-height: 30px; padding: 0 10px; border: 1px solid #d7e1dc; border-radius: 6px; background: #fff; color: #42574d; font-size: 11px; }
.ds-connection { color: #6d7e76; }.ds-connection.connected { color: #167765; }.ds-connection.error { color: #a6473e; }
.ds-status-message,.ds-status-error { margin: 8px 0; color: #71817b; font-size: 12px; }.ds-status-error { color: #a6473e; }
.ds-policy-state { margin: 8px 0 0; color: #677970; font-size: 11px; }
.ds-tool-list { margin: 10px 0 6px; padding: 0; display: grid; grid-template-columns: repeat(auto-fit,minmax(240px,1fr)); gap: 6px 14px; list-style: none; }
.ds-tool-list li { min-width: 0; display: flex; align-items: center; justify-content: space-between; gap: 8px; color: #567067; font-size: 10px; }
.ds-tool-list code { overflow: hidden; color: #53645d; text-overflow: ellipsis; white-space: nowrap; }
.ds-tool-list li span { flex: none; color: #17816d; }.audit-link { display: inline-block; margin-top: 6px; color: #167765; font-size: 11px; text-decoration: none; }.audit-link:hover { text-decoration: underline; }
.agent-jobs { margin: 12px 18px 0; padding: 12px 14px; border: 1px solid #e2eae5; border-radius: 8px; }
.jobs-heading { display: flex; align-items: center; justify-content: space-between; gap: 12px; }.jobs-heading>div { display: flex; align-items: baseline; gap: 10px; flex-wrap: wrap; color: #34483f; font-size: 12px; }.jobs-heading>div span { color: #71817b; font-size: 11px; }
.jobs-heading button { min-height: 30px; padding: 0 10px; border: 1px solid #d7e1dc; border-radius: 6px; background: #fff; color: #42574d; font-size: 11px; }
.jobs-empty { margin: 10px 0 0; color: #798982; font-size: 12px; }.job-list { margin: 10px 0 0; padding: 0; list-style: none; }.job-list li { display: grid; grid-template-columns: 100px minmax(120px,1fr) minmax(100px,.7fr) 170px auto; align-items: center; gap: 10px; padding: 8px 0; border-top: 1px solid #edf1ee; font-size: 11px; }.job-status { color: #586c61; }.job-status.failed,.job-status.reconcile_required { color: #a6473e; }.job-status.approval_required { color: #94702d; }.job-target { overflow: hidden; color: #4d6057; text-overflow: ellipsis; white-space: nowrap; }.job-list code,.job-list time { color: #798982; font-size: 10px; }.job-cancel { color: #94702d; }
.agent-chat-body { min-height: 272px; display: grid; grid-template-columns: 225px minmax(0, 1fr); }
.agent-picker { padding: 19px 18px; border-right: 1px solid #e9efec; background: #fbfcfb; }
.agent-picker>label { display: block; margin-bottom: 7px; color: #53645e; font-size: 12px; font-weight: 650; }
.agent-picker select { width: 100%; min-height: 40px; padding: 0 10px; border: 1px solid #cfdad6; border-radius: 7px; background: white; color: #20352e; font: inherit; font-size: 13px; }
.provider-status { margin-top: 13px; display: flex; align-items: center; gap: 7px; color: #7f6550; font-size: 12px; }
.provider-status.installed { color: #526a60; }
.provider-dot { width: 7px; height: 7px; flex: none; border-radius: 50%; background: #c99536; }
.provider-status.installed .provider-dot { background: #7c9c88; }
.provider-details { margin: 16px 0 0; border-top: 1px solid #e8eeeb; }
.provider-details div { padding-top: 9px; display: grid; grid-template-columns: 42px minmax(0, 1fr); gap: 8px; font-size: 11px; }
.provider-details dt { color: #7b8984; }
.provider-details dd { margin: 0; overflow-wrap: anywhere; color: #465a52; font-family: 'DM Mono', ui-monospace, monospace; }
.provider-hint { margin: 12px 0 0; color: #71817b; font-size: 12px; line-height: 1.45; }
.agent-conversation { min-width: 0; padding: 16px 18px; display: flex; flex-direction: column; }
.conversation-state { min-height: 182px; flex: 1; display: flex; flex-direction: column; align-items: center; justify-content: center; text-align: center; }
.conversation-mark { width: 32px; height: 32px; margin-bottom: 9px; display: grid; place-items: center; border-radius: 9px; background: #e7f2ed; color: #167765; font-size: 16px; }
.conversation-state strong { color: #273b34; font-size: 14px; }
.conversation-state p { max-width: 58ch; margin: 6px 0 0; color: #7a8882; font-size: 12px; line-height: 1.5; }
.conversation-transcript { min-height: 182px; max-height: 420px; flex: 1; overflow-y: auto; padding: 2px 2px 12px; display: flex; flex-direction: column; gap: 12px; }
.chat-message { max-width: min(84%, 760px); padding: 10px 13px; border: 1px solid #e5ece8; border-radius: 10px; background: #fafcfb; }
.chat-message.user { align-self: flex-end; border-color: #d3e8de; background: #edf6f1; }
.chat-message>span { color: #658076; font-size: 10px; font-weight: 650; }
.chat-message p { margin: 5px 0 0; color: #30443c; font-size: 13px; line-height: 1.55; white-space: pre-wrap; overflow-wrap: anywhere; }
.chat-thinking { margin: 0; color: #71817b; font-size: 12px; }.chat-error { margin: 8px 0; color: #a6473e; font-size: 12px; }
.agent-composer { display: flex; align-items: flex-end; gap: 10px; padding: 8px; border: 1px solid #e1e9e5; border-radius: 9px; background: #fafcfb; }
.agent-composer textarea { min-width: 0; flex: 1; resize: vertical; padding: 7px; border: 0; outline: none; background: transparent; color: #53645d; font: inherit; font-size: 13px; }
.agent-composer button { min-height: 34px; padding: 0 12px; border: 0; border-radius: 6px; background: #167765; color: #fff; font-size: 12px; font-weight: 650; }
.agent-composer button:disabled { opacity: .45; cursor: not-allowed; }
.sr-only { position: absolute; width: 1px; height: 1px; padding: 0; overflow: hidden; clip: rect(0,0,0,0); white-space: nowrap; border: 0; }
.operator-panel { margin-top: 10px; padding: 10px; border: 1px solid #e5ece8; border-radius: 8px; color: #53645d; font-size: 11px; }.operator-panel summary { cursor: pointer; color: #30443c; font-weight: 650; }.operator-panel p { line-height: 1.5; }.operator-credentials,.approval-list li,.reconcile-row { display: flex; align-items: end; flex-wrap: wrap; gap: 8px; }.operator-credentials label,.reconcile-row label { display: grid; gap: 4px; color: #65776e; }.operator-credentials input,.reconcile-row textarea { min-width: 130px; padding: 6px; border: 1px solid #dbe5df; border-radius: 5px; font: inherit; }.operator-panel button { padding: 6px 9px; border: 1px solid #d7e4dc; border-radius: 5px; background: #f7faf8; color: #36564a; font: inherit; cursor: pointer; }.operator-panel button:disabled { opacity: .5; cursor: not-allowed; }.approval-list { margin: 8px 0; padding: 0; list-style: none; }.approval-list li { padding: 8px 0; border-top: 1px solid #edf1ee; }.approval-list li span { flex: 1; }.approval-list code { color: #78877f; }.reconcile-row { margin-top: 8px; padding-top: 8px; border-top: 1px solid #edf1ee; }.reconcile-row label { flex: 1; min-width: 180px; }.reconcile-row textarea { resize: vertical; }
:focus-visible { outline: 3px solid #31957f; outline-offset: 2px; }
@media(max-width:820px) { .job-list li { grid-template-columns: 100px minmax(120px,1fr) auto; }.job-list code,.job-list time,.job-cancel { grid-column: 2 / -1; } }
@media(max-width:640px) { .agent-chat-heading { align-items: flex-start; padding: 15px; } .agent-chat-heading p:last-child { max-width: 32ch; } .refresh-providers { flex: none; min-height: 36px; padding: 0 9px; font-size: 12px; } .agent-chat-body { grid-template-columns: 1fr; } .agent-picker { padding: 14px 15px; border-right: 0; border-bottom: 1px solid #e9efec; } .provider-details { display: flex; gap: 18px; } .provider-details div { gap: 5px; } .provider-hint { margin-bottom: 0; } .agent-conversation { min-height: 238px; padding: 13px; } .conversation-state { min-height: 150px; } .ds-tool-status,.agent-jobs { margin: 10px 12px 12px; padding: 10px; } .jobs-heading { align-items: flex-start; } }
</style>
