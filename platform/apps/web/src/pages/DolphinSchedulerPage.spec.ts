import { describe, expect, it } from 'vitest'
import { mount } from '@vue/test-utils'
import DolphinSchedulerPage from './DolphinSchedulerPage.vue'

describe('DolphinScheduler native page', () => {
  it('explains how to configure the native web entry without creating a task UI', () => {
    const wrapper = mount(DolphinSchedulerPage)
    expect(wrapper.text()).toContain('任务定义、DAG、调度、实例状态和日志均在 DolphinScheduler 原生 Web')
    expect(wrapper.text()).toContain('VITE_DS_WEB_URL')
    expect(wrapper.find('iframe').exists()).toBe(false)
  })
})
