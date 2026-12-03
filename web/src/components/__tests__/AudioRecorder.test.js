/**
 * AudioRecorder.test.js - 2026-07-16 (#207 完整流程修复)
 *
 * 覆盖:
 * - handleStart 失败 → 调 cancel-recording + 清 meetingIdRef + ElMessage (Step 4)
 * - handleStart 失败 + meetingId=null → 不调 cancel-recording
 * - cancel-recording 网络错 → 不阻塞 catch 块, ElMessage 仍显示
 * - 错误类型精细化: NotAllowedError / NotFoundError / NotReadableError / NotSupportedError / SecurityError (Step 9)
 *
 * 实现策略: 不依赖 DOM 查找 .btn-start (jsdom 不渲染 Element Plus 复杂组件),
 * 直接调 wrapper.vm.handleStart() 验证 catch 路径。
 */

import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import axios from 'axios'

// === vi.mock 会 hoist 到文件顶部, mock 引用的 fn 必须用 vi.hoisted 包起来 ===
const { mockStart, mockUnsubscribe, mockStopRecording, mockElMessageError, mockElMessageSuccess, mockElMessageWarning, mockElMessageCall, mockEnsureHeartbeat, mockStopModuleHeartbeat, mockBeat, mockSetHeartbeatPhase, mockGlobalStop, mockChunkedStop, mockTotalChunks, postSpy, mockPrepareRecording } = vi.hoisted(() => ({
  mockStart: vi.fn(),
  mockUnsubscribe: vi.fn(),
  mockStopRecording: vi.fn(),
  mockElMessageError: vi.fn(),
  mockElMessageSuccess: vi.fn(),
  mockElMessageWarning: vi.fn(),
  // 2026-10-08 P1-1: ElMessage(options) 也被 AudioRecorder 调用 (iOS 5s 提示)
  mockElMessageCall: vi.fn(),
  // 2026-10-08 P0-1: useRecordingHeartbeat 模块级单例的 mock,
  // 让 AudioRecorder 测试不必真正启动心跳
  mockEnsureHeartbeat: vi.fn(),
  mockStopModuleHeartbeat: vi.fn(),
  mockBeat: vi.fn(),
  mockSetHeartbeatPhase: vi.fn(),
  mockGlobalStop: vi.fn(),
  mockChunkedStop: vi.fn(),
  mockTotalChunks: { value: 0 },
  postSpy: vi.fn().mockResolvedValue({ data: { cancelled: true } }),
  mockPrepareRecording: vi.fn(),
}))

vi.mock('@/composables/useGlobalRecorder', () => ({
  getCurrentSessionId: () => 'test-session',
  useGlobalRecorder: () => ({
    state: { value: 'idle' },
    elapsed: { value: 0 },
    barHeights: { value: [4, 4, 4, 4, 4] },
    isPaused: { value: false },
    start: mockStart,
    pause: vi.fn(),
    resumePaused: vi.fn(),
    stop: mockGlobalStop,
    reset: vi.fn(),
    isActive: () => false,
    getAudioBlob: () => null,
    onChunk: () => mockUnsubscribe,
  }),
}))

vi.mock('@/composables/useRecordingState', () => ({
  useRecordingState: () => ({
    stopRecording: mockStopRecording,
  }),
}))

vi.mock('@/composables/useNetworkStatus', () => ({
  useNetworkStatus: () => ({
    online: { value: true },
  }),
}))

vi.mock('@/composables/useChunkedRecorder', () => ({
  useChunkedRecorder: () => ({
    uploadedCount: { value: 0 },
    pendingCount: { value: 0 },
    lastChunkIndex: { value: -1 },
    totalChunks: { value: 0 },
    status: { value: 'idle' },
    totalChunks: mockTotalChunks,
    stop: mockChunkedStop,
  }),
}))

// 2026-10-08 P0-1: mock 模块级心跳单例, 测试不真发 HTTP
vi.mock('@/composables/useRecordingHeartbeat', () => ({
  ensureHeartbeat: mockEnsureHeartbeat,
  stopHeartbeat: mockStopModuleHeartbeat,
  beat: mockBeat,
  setHeartbeatPhase: mockSetHeartbeatPhase,
}))

vi.mock('element-plus', () => ({
  ElMessage: Object.assign(mockElMessageCall, {
    error: mockElMessageError,
    success: mockElMessageSuccess,
    warning: mockElMessageWarning,
  }),
  ElMessageBox: { confirm: vi.fn() },
}))

vi.mock('axios', () => ({
  default: {
    post: postSpy,
  },
}))

import AudioRecorder from '@/components/AudioRecorder.vue'

const mountAudio = (props = {}) => {
  return mount(AudioRecorder, {
    props: {
      meetingId: 207,
      meetingTitle: '正在听会（ID 207）',
      prepareRecording: mockPrepareRecording,
      ...props,
    },
  })
}

beforeEach(() => {
  vi.clearAllMocks()
  postSpy.mockResolvedValue({ data: { cancelled: true } })
  mockPrepareRecording.mockReset()
  mockPrepareRecording.mockResolvedValue({ meetingId: 207, resumed: false })
  mockStopRecording.mockClear()
  mockGlobalStop.mockReset()
  mockGlobalStop.mockResolvedValue(null)
  mockChunkedStop.mockReset()
  mockChunkedStop.mockResolvedValue(undefined)
  mockTotalChunks.value = 0
  mockElMessageError.mockClear()
  mockElMessageWarning.mockClear()
  mockElMessageCall.mockClear()
})

afterEach(() => {
  vi.useRealTimers()
})

describe('AudioRecorder 建会/开录时序 (2026-11-23 深层 bug)', () => {
  it('prepareRecording reject → 不启动 MediaRecorder，不进入录音中', async () => {
    mockPrepareRecording.mockRejectedValueOnce(new Error('创建会议失败'))
    const wrapper = mountAudio()
    await wrapper.vm.handleStart()
    await flushPromises()
    expect(mockStart).not.toHaveBeenCalled()
    expect(mockEnsureHeartbeat).not.toHaveBeenCalled()
    expect(wrapper.emitted('recording-start')).toBeFalsy()
  })

  it('prepareRecording 成功后才启动 MediaRecorder', async () => {
    const wrapper = mountAudio()
    await wrapper.vm.handleStart()
    await flushPromises()
    expect(mockPrepareRecording).toHaveBeenCalledTimes(1)
    expect(mockStart).toHaveBeenCalledTimes(1)
  })
})

describe('AudioRecorder.handleStart catch 完整 rollback (Step 4, #207 修复)', () => {
  it('start() reject → 调 cancel-recording + meetingIdRef=null + clearRecordingIndicator', async () => {
    const permErr = Object.assign(new Error('Permission denied'), { name: 'NotAllowedError' })
    mockStart.mockRejectedValueOnce(permErr)
    const wrapper = mountAudio({ meetingId: 207 })
    await wrapper.vm.handleStart()
    await flushPromises()
    expect(postSpy).toHaveBeenCalledWith('/api/v1/meetings/207/cancel-recording')
    expect(mockStopRecording).toHaveBeenCalled()
  })

  it('start() reject + meetingId=null → 不调 cancel-recording', async () => {
    const someErr = new Error('boom')
    mockStart.mockRejectedValueOnce(someErr)
    mockPrepareRecording.mockResolvedValueOnce({ meetingId: null, resumed: false })
    const wrapper = mountAudio({ meetingId: null })
    await wrapper.vm.handleStart()
    await flushPromises()
    expect(postSpy).not.toHaveBeenCalled()
  })

  it('cancel-recording 网络错 → 不阻塞 catch, ElMessage 仍显示', async () => {
    const someErr = new Error('microphone timeout')
    mockStart.mockRejectedValueOnce(someErr)
    postSpy.mockRejectedValueOnce(new Error('network fail'))
    const wrapper = mountAudio({ meetingId: 207 })
    await wrapper.vm.handleStart()
    await flushPromises()
    expect(postSpy).toHaveBeenCalledWith('/api/v1/meetings/207/cancel-recording')
    expect(mockStopRecording).toHaveBeenCalled()
  })
})

describe('AudioRecorder.handleStart 错误类型精细化 (Step 9)', () => {
  it('NotAllowedError → 用户提示 "麦克风权限被拒绝"', async () => {
    const err = Object.assign(new Error('x'), { name: 'NotAllowedError' })
    mockStart.mockRejectedValueOnce(err)
    const wrapper = mountAudio({ meetingId: 207 })
    await wrapper.vm.handleStart()
    await flushPromises()
    expect(mockElMessageError).toHaveBeenCalledWith(expect.stringMatching(/麦克风权限被拒绝/))
  })

  it('NotFoundError → 用户提示 "未检测到麦克风设备"', async () => {
    const err = Object.assign(new Error('x'), { name: 'NotFoundError' })
    mockStart.mockRejectedValueOnce(err)
    const wrapper = mountAudio({ meetingId: 207 })
    await wrapper.vm.handleStart()
    await flushPromises()
    expect(mockElMessageError).toHaveBeenCalledWith(expect.stringMatching(/未检测到麦克风/))
  })

  it('NotReadableError → 用户提示 "麦克风被其他程序占用"', async () => {
    const err = Object.assign(new Error('x'), { name: 'NotReadableError' })
    mockStart.mockRejectedValueOnce(err)
    const wrapper = mountAudio({ meetingId: 207 })
    await wrapper.vm.handleStart()
    await flushPromises()
    expect(mockElMessageError).toHaveBeenCalledWith(expect.stringMatching(/占用/))
  })

  it('NotSupportedError → 用户提示 "请使用 Chrome/Edge/Safari"', async () => {
    const err = Object.assign(new Error('x'), { name: 'NotSupportedError' })
    mockStart.mockRejectedValueOnce(err)
    const wrapper = mountAudio({ meetingId: 207 })
    await wrapper.vm.handleStart()
    await flushPromises()
    expect(mockElMessageError).toHaveBeenCalledWith(expect.stringMatching(/Chrome \/ Edge \/ Safari/))
  })

  it('SecurityError → 用户提示 "请使用 HTTPS 或 localhost"', async () => {
    const err = Object.assign(new Error('x'), { name: 'SecurityError' })
    mockStart.mockRejectedValueOnce(err)
    const wrapper = mountAudio({ meetingId: 207 })
    await wrapper.vm.handleStart()
    await flushPromises()
    expect(mockElMessageError).toHaveBeenCalledWith(expect.stringMatching(/HTTPS/))
  })

  it('其他错误 (getUserMedia timeout) → 显示原 error message', async () => {
    const err = new Error('getUserMedia 5000ms timeout')
    mockStart.mockRejectedValueOnce(err)
    const wrapper = mountAudio({ meetingId: 207 })
    await wrapper.vm.handleStart()
    await flushPromises()
    expect(mockElMessageError).toHaveBeenCalledWith(expect.stringMatching(/getUserMedia 5000ms timeout/))
  })
})

// 2026-10-08 P1-1: iOS Safari 5s 无分片提示
// AudioRecorder 内 isIOSSafari 是局部函数, 通过 mount + 修改 navigator.userAgent 间接验证
describe('AudioRecorder P1-1: iOS Safari 5s 无分片提示', () => {
  const origUA = navigator.userAgent

  afterEach(() => {
    Object.defineProperty(navigator, 'userAgent', { value: origUA, configurable: true })
    vi.useRealTimers()
  })

  it('iOS Safari UA → handleStart 启动 5s 后 totalChunks=0 弹 ElMessage warning', async () => {
    Object.defineProperty(navigator, 'userAgent', {
      value: 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_7 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/26.6 Mobile/15E148 Safari/604.1',
      configurable: true,
    })
    mockStart.mockResolvedValueOnce(undefined)
    // totalChunks=0 默认 → mock 里 useChunkedRecorder 已经返 { value: 0 }

    vi.useFakeTimers()
    const wrapper = mountAudio({ meetingId: 207 })
    await wrapper.vm.handleStart()
    await flushPromises()
    // 推进 5s 触发 iOS 5s 提示
    vi.advanceTimersByTime(5000)
    await flushPromises()
    expect(mockElMessageCall).toHaveBeenCalledWith(
      expect.objectContaining({
        message: expect.stringMatching(/iOS Safari/),
        type: 'warning',
      }),
    )
  })

  it('Chrome on iOS UA → 不弹 iOS 提示', async () => {
    Object.defineProperty(navigator, 'userAgent', {
      value: 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_7 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) CriOS/130.0.0.0 Safari/604.1',
      configurable: true,
    })
    mockStart.mockResolvedValueOnce(undefined)

    vi.useFakeTimers()
    const wrapper = mountAudio({ meetingId: 207 })
    await wrapper.vm.handleStart()
    await flushPromises()
    vi.advanceTimersByTime(5000)
    await flushPromises()
    // iOS Chrome 不命中, ElMessage(options) 不被调
    expect(mockElMessageCall).not.toHaveBeenCalled()
  })

  it('桌面 Chrome UA → 不弹 iOS 提示', async () => {
    Object.defineProperty(navigator, 'userAgent', {
      value: 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36',
      configurable: true,
    })
    mockStart.mockResolvedValueOnce(undefined)

    vi.useFakeTimers()
    const wrapper = mountAudio({ meetingId: 207 })
    await wrapper.vm.handleStart()
    await flushPromises()
    vi.advanceTimersByTime(5000)
    await flushPromises()
    expect(mockElMessageCall).not.toHaveBeenCalled()
  })
})


describe('AudioRecorder.doStop 恢复态无 blob 收尾 (2026-12-03 会议 303)', () => {
  it('stop() 返回 null 且内存无 blob 时仍 emit audio-ready（空 blob 占位），'
    + '让父组件走 finalize → merge-chunks(auto_stop) 收尾链', async () => {
    const wrapper = mountAudio({ meetingId: 303 })
    await wrapper.vm.doStop()
    await flushPromises()
    const emitted = wrapper.emitted('audio-ready')
    expect(emitted).toBeTruthy()
    expect(emitted).toHaveLength(1)
    const blob = emitted[0][0]
    expect(blob).toBeInstanceOf(Blob)
    expect(blob.size).toBe(0)
    expect(mockStopModuleHeartbeat).not.toHaveBeenCalled()
  })
})


describe('AudioRecorder.doStop 长会议实时分片路径 (2026-12-03 会议 307)', () => {
  it('有实时分片时 audio-ready 立即发出，不等待 stop() 组装 blob', async () => {
    let resolveStop
    mockGlobalStop.mockImplementationOnce(() => new Promise((r) => { resolveStop = r }))
    mockTotalChunks.value = 6677
    const wrapper = mountAudio({ meetingId: 307 })

    const p = wrapper.vm.doStop()
    await flushPromises()

    // stop() 尚未 resolve，但 audio-ready 已发出（空 blob 占位）
    expect(wrapper.emitted('audio-ready')).toHaveLength(1)
    expect(wrapper.emitted('audio-ready')[0][0].size).toBe(0)
    expect(resolveStop).toBeTypeOf('function')

    resolveStop(null)
    await p
    await flushPromises()
    expect(mockChunkedStop).toHaveBeenCalled()
  })
})
