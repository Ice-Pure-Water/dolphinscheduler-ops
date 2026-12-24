import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, describe, expect, it, vi } from 'vitest'
import AgentChatPanel from './AgentChatPanel.vue'

const providers = [
  { id: 'pi', name: 'Pi CLI', installed: true, version: 'pi 1.8.0', status: 'installed_unverified', authentication: 'not_checked', canChat: true, protocol: 'rpc-jsonl' },
  { id: 'codex', name: 'Codex CLI', installed: true, version: 'codex-cli 0.174.0', status: 'installed_unverified', authentication: 'not_checked', canChat: false, protocol: 'app-server-json-rpc' },
  { id: 'claude', name: 'Claude CLI', installed: false, version: null, status: 'not_installed', authentication: 'not_checked', canChat: false, protocol: 'headless-stream-json' },
]

afterEach(() => vi.unstubAllGlobals())

describe('AgentChatPanel', () => {
  it('shows detected CLI state without enabling a non-existent chat adapter', async () => {
    const fetchMock = vi.fn().mockImplementation(async (url: string) => ({ ok: true, json: async () => url === '/api/v1/agents/providers' ? ({ items: providers }) : url === '/api/v1/ds/jobs?limit=20' ? ({ items: [] }) : ({ status: 'not_configured', version: null, message: 'DS API 未配置', tools: [{ name: 'dolphinscheduler_get_workflow_summary', access: 'read_only' }] }) }))
    vi.stubGlobal('fetch', fetchMock)
    const wrapper = mount(AgentChatPanel)
    await flushPromises()

    expect(fetchMock).toHaveBeenCalledWith('/api/v1/agents/providers')
    expect(fetchMock).toHaveBeenCalledWith('/api/v1/ds/workbench-status')
    expect(wrapper.text()).toContain('Pi CLI 已检测到')
    expect(wrapper.text()).toContain('dolphinscheduler_get_workflow_summary')
    expect(wrapper.text()).toContain('查看 MCP 工具调用审计')
    expect(wrapper.text()).toContain('已安装 · 未验证登录')
    expect(wrapper.get('textarea').attributes('disabled')).toBeUndefined()

    await wrapper.get('select').setValue('claude')
    expect(wrapper.text()).toContain('未安装')
    await wrapper.get('select').setValue('codex')
    expect(wrapper.text()).toContain('Codex CLI 已检测到')
    expect(wrapper.get('textarea').attributes('disabled')).toBeDefined()
  })

  it('sends conversation turns to the selected local CLI and renders the response', async () => {
    const fetchMock = vi.fn().mockImplementation(async (url: string) => {
      if (url === '/api/v1/agents/providers') return { ok: true, json: async () => ({ items: providers }) }
      if (url === '/api/v1/ds/jobs?limit=20') return { ok: true, json: async () => ({ items: [] }) }
      if (url === '/api/v1/agents/chat') return { ok: true, json: async () => ({ provider_id: 'pi', response: '你好，我已收到。' }) }
      return { ok: true, json: async () => ({ status: 'not_configured', version: null, message: 'DS API 未配置', tools: [] }) }
    })
    vi.stubGlobal('fetch', fetchMock)
    const wrapper = mount(AgentChatPanel)
    await flushPromises()
    await wrapper.get('textarea').setValue('DS 工作流现在是什么状态？')
    await wrapper.get('form.agent-composer').trigger('submit')
    await flushPromises()

    const chatCall = fetchMock.mock.calls.find(([url]) => url === '/api/v1/agents/chat')
    expect(chatCall?.[1]).toMatchObject({ method: 'POST' })
    expect(JSON.parse(chatCall![1].body).messages).toEqual([{ role: 'user', content: 'DS 工作流现在是什么状态？' }])
    expect(wrapper.text()).toContain('你好，我已收到。')
    expect(wrapper.text()).toContain('你')
  })

  it('uses the separate operator key for approval decisions without persisting it', async () => {
    const approval = { jobId: 'job-1', jobKind: 'workflow_update', projectCode: '12', workflowCode: '44', approvalId: 'approval-1', changeSetId: 'change-1', changeDigest: 'abcdef0123456789', baselineDigest: 'base', requestedBy: 'agent', expiresAt: '2027-01-01T00:00:00Z' }
    const fetchMock = vi.fn().mockImplementation(async (url: string) => ({
      ok: true,
      json: async () => url.includes('/approvals/pending') ? ({ items: [approval] }) : url.includes('/jobs?limit=20') ? ({ items: [] }) : url.includes('/providers') ? ({ items: providers }) : ({ status: 'not_configured', version: null, message: null, tools: [] }),
    }))
    vi.stubGlobal('fetch', fetchMock)
    const wrapper = mount(AgentChatPanel)
    await flushPromises()
    const inputs = wrapper.findAll('input')
    await inputs[0].setValue('alice')
    await inputs[1].setValue('temporary-operator-key')
    await wrapper.get('.operator-panel button').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('abcdef012345')
    const listCall = fetchMock.mock.calls.find(([url]) => String(url).includes('/approvals/pending'))
    expect(listCall?.[1].headers['x-ds-approval-key']).toBe('temporary-operator-key')
    await wrapper.get('.approval-list button').trigger('click')
    await flushPromises()
    const decisionCall = fetchMock.mock.calls.find(([url]) => String(url).includes('/decision'))
    expect(decisionCall?.[0]).toContain('/approval-1/decision')
    expect(JSON.parse(decisionCall![1].body)).toMatchObject({ decision: 'approved', approver_id: 'alice' })
  })

  it('reports provider discovery errors and allows retry', async () => {
    let providerCalls = 0
    const fetchMock = vi.fn().mockImplementation(async (url: string) => {
      if (url.includes('/agents/')) {
        providerCalls += 1
        return providerCalls === 1 ? { ok: false, status: 503 } : { ok: true, json: async () => ({ items: providers }) }
      }
      return { ok: true, json: async () => ({ status: 'not_configured', version: null, message: 'DS API 未配置', tools: [] }) }
    })
    vi.stubGlobal('fetch', fetchMock)
    const wrapper = mount(AgentChatPanel)
    await flushPromises()
    expect(wrapper.find('[role="alert"]').text()).toContain('API 返回 503')

    await wrapper.get('.refresh-providers').trigger('click')
    await flushPromises()
    expect(wrapper.find('[role="alert"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('Pi CLI 已检测到')
  })
})
