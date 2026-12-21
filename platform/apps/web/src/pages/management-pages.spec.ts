import { afterEach, describe, expect, it, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import ProjectsPage from './projects/ProjectsPage.vue'
import TasksPage from './tasks/TasksPage.vue'
import ConnectionsPage from './connections/ConnectionsPage.vue'
import ModulesPage from './modules/ModulesPage.vue'
import RunsPage from './runs/RunsPage.vue'
import RunDetailPage from './runs/RunDetailPage.vue'
import TaskDetailPage from './tasks/TaskDetailPage.vue'
import { createMemoryHistory, createRouter } from 'vue-router'

function response(value: unknown, ok = true) {
  return { ok, status: ok ? 200 : 503, json: async () => value } as Response
}

afterEach(() => { vi.restoreAllMocks() })

describe('management pages', () => {
  it('shows projects returned by the API', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(response([{ id: 'alpha', name: 'Alpha', description: 'Local project', status: 'active', revision: 1, taskCount: 0 }])))
    const wrapper = mount(ProjectsPage)
    await flushPromises()
    expect(wrapper.text()).toContain('Alpha')
    expect(wrapper.text()).toContain('Local project')
  })

  it('opens create forms on both project and task pages', async () => {
    vi.stubGlobal('fetch', vi.fn().mockImplementation(async (input: string) => {
      if (input.endsWith('/projects')) return response([{ id: 'alpha', name: 'Alpha', status: 'active', revision: 1 }])
      if (input.endsWith('/tasks')) return response([])
      return response([])
    }))
    const projectPage = mount(ProjectsPage)
    await flushPromises()
    await projectPage.get('button.primary').trigger('click')
    expect(projectPage.find('form').exists()).toBe(true)

    const taskPage = mount(TasksPage)
    await flushPromises()
    await taskPage.get('button.primary').trigger('click')
    expect(taskPage.find('form').exists()).toBe(true)
  })

  it('shows an actionable error when the connections API is unavailable', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(response({ detail: 'API unavailable' }, false)))
    const wrapper = mount(ConnectionsPage)
    await flushPromises()
    expect(wrapper.get('[role="alert"]').text()).toContain('API unavailable')
    expect(wrapper.text()).toContain('重试')
  })

  it('builds connector settings and submits the selected DS key mode with a secret reference', async () => {
    const connectorModules = [
      { id: 'hive.connector', name: 'Hive', kind: 'connector', connectionKind: 'hive', authMode: 'basic', configFields: [{ name: 'database', label: '数据库', type: 'string', required: true }], secretFields: ['username', 'password'] },
      { id: 'dolphinscheduler.connector', name: 'DolphinScheduler', kind: 'connector', connectionKind: 'dolphinscheduler', authMode: 'api_key', authModes: ['api_key', 'oauth_session'], configFields: [{ name: 'apiUrl', label: 'API URL', type: 'url', required: true }, { name: 'projectCode', label: '项目编码', type: 'string', required: true }], secretFields: ['apiKey'] },
    ]
    const requests: Array<{ url: string; init?: RequestInit }> = []
    vi.stubGlobal('fetch', vi.fn().mockImplementation(async (input: string, init?: RequestInit) => {
      requests.push({ url: input, init })
      if (input.endsWith('/modules')) return response(connectorModules)
      if (input.endsWith('/projects')) return response([{ id: 'alpha', name: 'Alpha' }])
      if (input.endsWith('/connections') && init?.method === 'POST') return response({ id: 'c1', hasSecretRef: true })
      return response([])
    }))
    const wrapper = mount(ConnectionsPage)
    await flushPromises()
    await wrapper.get('button.primary').trigger('click')
    await wrapper.get('.form-dialog label:nth-of-type(1) select').setValue('alpha')
    await wrapper.get('.form-dialog label:nth-of-type(2) select').setValue('dolphinscheduler.connector')
    await wrapper.get('input[name="connection-name"]').setValue('DS local test')
    await wrapper.get('input[placeholder="API URL"]').setValue('http://localhost:12345')
    await wrapper.get('input[placeholder="项目编码"]').setValue('local')
    await wrapper.get('input[placeholder="vault://team/resource 或 secret://team/resource"]').setValue('vault://team/ds-api-key')
    await flushPromises()
    expect(wrapper.text()).toContain('DS Access Token 密钥引用')
    expect(wrapper.find('input[placeholder="apiKey"]').exists()).toBe(false)
    // Trigger Vue's submit handler directly; jsdom does not implement native
    // constraint validation consistently for a type=url input.
    await wrapper.get('.form-dialog form').trigger('submit')
    await flushPromises()
    const postRequest = requests.find(request => request.init?.method === 'POST')
    expect(postRequest, wrapper.text()).toBeDefined()
    const body = JSON.parse(postRequest?.init?.body as string)
    expect(body).toMatchObject({ moduleId: 'dolphinscheduler.connector', authMode: 'api_key', secretRef: 'vault://team/ds-api-key', settings: { apiUrl: 'http://localhost:12345', projectCode: 'local' } })
    expect(body.settings).not.toHaveProperty('apiKey')
  })

  it('allows DS OAuth mode without storing an API key', async () => {
    const connectorModules = [{ id: 'dolphinscheduler.connector', name: 'DolphinScheduler', kind: 'connector', connectionKind: 'dolphinscheduler', authMode: 'api_key', authModes: ['api_key', 'oauth_session'], configFields: [{ name: 'apiUrl', label: 'API URL', type: 'url', required: true }, { name: 'projectCode', label: '项目编码', type: 'string', required: true }], secretFields: ['apiKey'] }]
    const requests: Array<{ url: string; init?: RequestInit }> = []
    vi.stubGlobal('fetch', vi.fn().mockImplementation(async (input: string, init?: RequestInit) => {
      requests.push({ url: input, init })
      if (input.endsWith('/modules')) return response(connectorModules)
      if (input.endsWith('/projects')) return response([{ id: 'alpha', name: 'Alpha' }])
      if (input.endsWith('/connections') && init?.method === 'POST') return response({ id: 'oauth-1' })
      return response([])
    }))
    const wrapper = mount(ConnectionsPage)
    await flushPromises()
    await wrapper.get('button.primary').trigger('click')
    await wrapper.get('.form-dialog label:nth-of-type(1) select').setValue('alpha')
    await wrapper.get('.form-dialog label:nth-of-type(2) select').setValue('dolphinscheduler.connector')
    await wrapper.get('select[name="authMode"]').setValue('oauth_session')
    await wrapper.get('input[name="connection-name"]').setValue('DS OAuth local')
    await wrapper.get('input[placeholder="API URL"]').setValue('http://localhost:12345')
    await wrapper.get('input[placeholder="项目编码"]').setValue('local')
    expect(wrapper.text()).toContain('会话授权和 API 验证尚未接通')
    expect(wrapper.find('input[name="secretRef"]').exists()).toBe(false)
    await wrapper.get('.form-dialog form').trigger('submit')
    await flushPromises()
    const postRequest = requests.find(request => request.init?.method === 'POST')
    const body = JSON.parse(postRequest?.init?.body as string)
    expect(body).toMatchObject({ moduleId: 'dolphinscheduler.connector', authMode: 'oauth_session' })
    expect(body).not.toHaveProperty('secretRef')
  })

  it('loads a module catalog and project enablement from the API', async () => {
    vi.stubGlobal('fetch', vi.fn().mockImplementation(async (input: string) => {
      if (input.endsWith('/projects')) return response([{ id: 'alpha', name: 'Alpha' }])
      if (input.endsWith('/projects/alpha/modules')) return response([{ id: 'parse', name: 'Parser', version: '1.0.0', kind: 'connector', connectionKind: 'postgresql', authMode: 'password', configFields: [{ name: 'host', label: '主机' }], secretFields: ['password'], capabilities: ['unit.parse'], unitCount: 2, dependencies: [], enabled: true }])
      if (input.endsWith('/modules')) return response([{ id: 'parse', name: 'Parser', version: '1.0.0', kind: 'connector', connectionKind: 'postgresql', authMode: 'password', configFields: [{ name: 'host', label: '主机' }], secretFields: ['password'], capabilities: ['unit.parse'], unitCount: 2, dependencies: [] }])
      return response([{ id: 'parse', name: 'Parser', version: '1.0.0', kind: 'connector', connectionKind: 'postgresql', authMode: 'password', configFields: [{ name: 'host', label: '主机' }], secretFields: ['password'], capabilities: ['unit.parse'], unitCount: 2, dependencies: [], enabled: true }])
    }))
    const wrapper = mount(ModulesPage)
    await flushPromises()
    expect(wrapper.text()).toContain('Parser')
    expect(wrapper.text()).toContain('Alpha')
    expect(wrapper.text()).toContain('连接器')
    expect(wrapper.text()).toContain('postgresql')
    expect(wrapper.text()).toContain('已启用')
  })

  it('keeps the shared module catalog visible without a project', async () => {
    vi.stubGlobal('fetch', vi.fn().mockImplementation(async (input: string) => {
      if (input.endsWith('/projects')) return response([])
      if (input.endsWith('/modules')) return response([{ id: 'hive.connector', name: 'Hive', version: '0.2.0', kind: 'connector', connectionKind: 'hive', configFields: [{ name: 'database', type: 'string', required: true }], secretFields: ['password'], authMode: 'basic', capabilities: ['connection.hive'], unitCount: 1, dependencies: [] }])
      return response([])
    }))
    const wrapper = mount(ModulesPage)
    await flushPromises()
    expect(wrapper.text()).toContain('平台级共享资源')
    expect(wrapper.text()).toContain('Hive')
    expect(wrapper.text()).toContain('目前没有项目')
    expect(wrapper.findAll('input[type="checkbox"]')).toHaveLength(0)
    expect(wrapper.get('button.primary').attributes('disabled')).toBeDefined()
  })

  it('keeps monitoring empty state separate from API errors', async () => {
    vi.stubGlobal('fetch', vi.fn().mockImplementation(async (input: string) => {
      if (input.endsWith('/projects')) return response([])
      if (input.endsWith('/tasks')) return response([])
      return response([])
    }))
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/', component: RunsPage }] })
    await router.push('/')
    await router.isReady()
    const wrapper = mount(RunsPage, { global: { plugins: [router], stubs: { RouterLink: true } } })
    await flushPromises()
    expect(wrapper.text()).toContain('还没有运行记录')
    expect(wrapper.find('[role="alert"]').exists()).toBe(false)
  })

  it.each([['failed', '失败'], ['succeeded', '成功'], ['vendor_state', 'vendor_state']])('renders run status %s as %s', async (status, label) => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(response({
      id: 'run-1', taskId: 'task-1', taskName: 'Flow', taskRevision: 3, status,
      isSimulated: false, summary: 'Run summary', createdAt: '2026-12-07T00:00:00Z', attempts: [], audit: [],
    })))
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/runs/:runId', component: RunDetailPage }] })
    await router.push('/runs/run-1')
    await router.isReady()
    const wrapper = mount(RunDetailPage, { global: { plugins: [router], stubs: { RouterLink: true } } })
    await flushPromises()
    expect(wrapper.text()).toContain(label)
  })
})
