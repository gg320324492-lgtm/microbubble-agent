/**
 * RealtimeVoicePanel — 与「听会录音」的麦克风互斥提示
 *
 * 背景（2026-11-30）：录音是模块级单例（类 20.218），离开会议页仍在跑。
 * 此时打开语音面板会同时 getUserMedia，用户说的话还会被录进会议转录。
 * 主指挥拍板：不拦，只提示，用户点「仍要使用」才真正开麦。
 *
 * 本测试只覆盖这条判定链，不启动真实音频链路：
 * - useRealtimeVoice 被 mock（它会在挂载时申请麦克风）
 * - useGlobalRecorder 被 mock（只提供 state / isActive 两个读口）
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount } from '@vue/test-utils'
import { ref, nextTick } from 'vue'

// ---------------------------------------------------------------------------
// mocks —— 必须在 import 组件之前 hoisted 定义
// ---------------------------------------------------------------------------
const recorderState = vi.hoisted(() => ({ value: 'idle' }))
const voiceStart = vi.hoisted(() => vi.fn())
const voiceStop = vi.hoisted(() => vi.fn())

vi.mock('@/composables/useGlobalRecorder', async () => {
  const { ref: r } = await import('vue')
  const stateRef = r('idle')
  recorderState.ref = stateRef
  return {
    useGlobalRecorder: () => ({
      state: stateRef,
      isActive: () => stateRef.value === 'recording' || stateRef.value === 'paused',
    }),
  }
})

vi.mock('@/composables/useRealtimeVoice', async () => {
  const { ref: r } = await import('vue')
  return {
    useRealtimeVoice: () => ({
      state: r('idle'),
      inputText: r(''),
      outputText: r(''),
      error: r(''),
      toolName: r(''),
      usageSeconds: r(0),
      turns: r([]),
      isActive: r(false),
      start: voiceStart,
      stop: voiceStop,
      interrupt: vi.fn(),
    }),
  }
})

import RealtimeVoicePanel from '../RealtimeVoicePanel.vue'

const mountPanel = (open = true) =>
  mount(RealtimeVoicePanel, {
    props: { open },
    global: { stubs: { Teleport: true, Transition: true } },
  })

function setRecorderState(v) {
  recorderState.ref.value = v
}

describe('RealtimeVoicePanel 录音互斥提示', () => {
  beforeEach(() => {
    voiceStart.mockClear()
    voiceStop.mockClear()
    setRecorderState('idle')
  })

  it('未录音时打开面板 → 直接启动，不显示冲突提示', async () => {
    const wrapper = mountPanel(false)
    await wrapper.setProps({ open: true })
    await nextTick()

    expect(wrapper.find('.rvp-conflict').exists()).toBe(false)
    expect(voiceStart).toHaveBeenCalledTimes(1)
  })

  it('录音中打开面板 → 显示提示且不启动语音', async () => {
    setRecorderState('recording')
    const wrapper = mountPanel(false)
    await wrapper.setProps({ open: true })
    await nextTick()

    const box = wrapper.find('.rvp-conflict')
    expect(box.exists()).toBe(true)
    expect(box.text()).toContain('当前正在听会录音')
    // 关键：提示期间绝不能开麦
    expect(voiceStart).not.toHaveBeenCalled()
  })

  it('暂停中同样视为占用麦克风', async () => {
    setRecorderState('paused')
    const wrapper = mountPanel(false)
    await wrapper.setProps({ open: true })
    await nextTick()

    expect(wrapper.find('.rvp-conflict').exists()).toBe(true)
    expect(voiceStart).not.toHaveBeenCalled()
  })

  it('点「仍要使用」→ 提示消失且真正启动', async () => {
    setRecorderState('recording')
    const wrapper = mountPanel(false)
    await wrapper.setProps({ open: true })
    await nextTick()

    await wrapper.find('.rvp-conflict .rvp-btn-primary').trigger('click')
    await nextTick()

    expect(wrapper.find('.rvp-conflict').exists()).toBe(false)
    expect(voiceStart).toHaveBeenCalledTimes(1)
  })

  it('冲突提示期间关闭面板 → 不残留提示状态', async () => {
    setRecorderState('recording')
    const wrapper = mountPanel(false)
    await wrapper.setProps({ open: true })
    await nextTick()
    expect(wrapper.find('.rvp-conflict').exists()).toBe(true)

    await wrapper.setProps({ open: false })
    await nextTick()
    // 重新打开且此时录音已停 → 应直接启动，而不是又弹提示
    setRecorderState('idle')
    await wrapper.setProps({ open: true })
    await nextTick()

    expect(wrapper.find('.rvp-conflict').exists()).toBe(false)
    expect(voiceStart).toHaveBeenCalledTimes(1)
  })

  it('冲突提示期间底部不出现「开始说话」（否则会绕过提示开麦）', async () => {
    setRecorderState('recording')
    const wrapper = mountPanel(false)
    await wrapper.setProps({ open: true })
    await nextTick()

    const footButtons = wrapper.findAll('.rvp-foot .rvp-btn')
    const labels = footButtons.map((b) => b.text())
    expect(labels.some((t) => t.includes('开始说话'))).toBe(false)
    // 冲突提示里的「仍要使用」仍在
    expect(wrapper.find('.rvp-conflict .rvp-btn-primary').exists()).toBe(true)
  })

  it('录音中不会因为 re-render 反复弹提示（只提示一次）', async () => {
    setRecorderState('recording')
    const wrapper = mountPanel(false)
    await wrapper.setProps({ open: true })
    await nextTick()
    const first = wrapper.find('.rvp-conflict').exists()

    // 触发无关状态变化
    await wrapper.vm.$forceUpdate()
    await nextTick()

    expect(first).toBe(true)
    expect(wrapper.find('.rvp-conflict').exists()).toBe(true)
    expect(voiceStart).not.toHaveBeenCalled()
  })
})
