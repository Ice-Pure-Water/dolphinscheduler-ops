import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, describe, expect, it, vi } from 'vitest'
import AgentChatPanel from './AgentChatPanel.vue'

const providers = [
  { id: 'pi', name: 'Pi CLI', installed: true, version: 'pi 1.8.0', status: 'installed_unverified', authentication: 'not_checked', canChat: false, protocol: 'rpc-jsonl' },
  { id: 'codex', name: 'Codex CLI', installed: true, version: 'codex-cli 0.174.0', status: 'installed_unverified', authentication: 'not_checked', canChat: false, protocol: 'app-server-json-rpc' },
  { id: 'claude', name: 'Claude CLI', installed: false, version: null, status: 'not_installed', authentication: 'not_checked', canChat: false, protocol: 'headless-stream-json' },
]

afterEach(() => vi.unstubAllGlobals())

describe('AgentChatPanel', () => {
  it('shows detected CLI state without enabling a non-existent chat adapter', async () => {
    const fetchMock = vi.fn().mockImplementation(async (url: string) => ({ ok: true, json: async () => url.includes('/agents/') ? ({ items: providers }) : ({ status: 'not_configured', version: null, message: 'DS API 未配置', tools: [{ name: 'dolphinscheduler_get_workflow_summary', access: 'read_only' }] }) }))
    vi.stubGlobal('fetch', fetchMock)
    const wrapper = mount(AgentChatPanel)
    await flushPromises()

    expect(fetchMock).toHaveBeenCalledWith('/api/v1/agents/providers')
    expect(fetchMock).toHaveBeenCalledWith('/api/v1/ds/workbench-status')
    expect(wrapper.text()).toContain('Pi CLI 已检测到')
    expect(wrapper.text()).toContain('dolphinscheduler_get_workflow_summary')
    expect(wrapper.text()).toContain('查看 MCP 工具调用审计')
    expect(wrapper.text()).toContain('已安装 · 未验证登录')
    expect(wrapper.get('textarea').attributes('disabled')).toBeDefined()
    expect(wrapper.get('button[type="submit"]').attributes('disabled')).toBeDefined()

    await wrapper.get('select').setValue('claude')
    expect(wrapper.text()).toContain('未安装')
    await wrapper.get('select').setValue('codex')
    expect(wrapper.text()).toContain('Codex CLI 已检测到')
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
