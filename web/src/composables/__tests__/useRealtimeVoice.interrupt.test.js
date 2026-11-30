/**
 * useRealtimeVoice — 打断（barge-in）语义测试
 *
 * 背景（2026-11-30 实测上游协议）：
 *   1. 上游**没有取消机制**：14 个取消事件名全部 `unsupported_event`；
 *      server_vad 下推用户语音不中止播报；duplex 模式不被支持。
 *      ⇒ 打断只能在本地做：丢弃后续 output_audio。
 *   2. 上游**也不发任何「本轮结束」事件**（一轮里只有 input/output transcript、
 *      usage、output_audio，没有 response.done）。
 *      ⇒ 抑制的解除只能靠「静默超时」。
 *
 * 第 2 点是最容易写错的地方：如果打断后不解除抑制，**整个会话**都听不到声音，
 * 而表面上一切正常（没有报错、状态还是 listening）。本文件专门守这条。
 *
 * 用假 WebSocket + 假 AudioContext 驱动，不碰真实音频设备。
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'

// ---------------------------------------------------------------------------
// 假 WebSocket
// ---------------------------------------------------------------------------
class FakeWS {
  static OPEN = 1
  static CLOSED = 3
  constructor(url) {
    this.url = url
    this.readyState = FakeWS.OPEN
    this.sent = []
    FakeWS.last = this
    setTimeout(() => this.onopen && this.onopen(), 0)
  }
  send(data) { this.sent.push(data) }
  close() { this.readyState = FakeWS.CLOSED; this.onclose && this.onclose() }
  // 测试用：模拟后端推一条 JSON
  emit(obj) { this.onmessage && this.onmessage({ data: JSON.stringify(obj) }) }
}

// ---------------------------------------------------------------------------
// 假 AudioContext / Worklet
// ---------------------------------------------------------------------------
class FakeSource {
  static all = []
  constructor() {
    this.onended = null
    this.stopped = false
    FakeSource.all.push(this)
  }
  connect() {}
  start() {
    // 模拟一段 100ms 的音频，除非被打断
    this.timer = setTimeout(() => { if (!this.stopped) this.onended && this.onended() }, 100)
  }
  stop() {
    this.stopped = true
    clearTimeout(this.timer)
    this.onended && this.onended()
  }
}

class FakeAudioCtx {
  constructor(opts) {
    this.sampleRate = (opts && opts.sampleRate) || 24000
    this.state = 'running'
    this.destination = {}
    this.created = []
  }
  resume() { return Promise.resolve() }
  close() { this.state = 'closed'; return Promise.resolve() }
  createBuffer(ch, len) {
    return { copyToChannel() {}, length: len }
  }
  createBufferSource() {
    const s = new FakeSource()
    this.created.push(s)
    return s
  }
  createMediaStreamSource() { return { connect() {}, disconnect() {} } }
  get audioWorklet() {
    return { addModule: () => Promise.resolve() }
  }
}

class FakeWorkletNode {
  constructor() { this.port = { postMessage() {}, onmessage: null } }
  connect() {}
  disconnect() {}
}

const fakeStream = {
  getTracks: () => [{ stop() {} }],
}

beforeEach(() => {
  vi.useFakeTimers()
  global.WebSocket = FakeWS
  global.AudioContext = FakeAudioCtx
  global.AudioWorkletNode = FakeWorkletNode
  global.location = { protocol: 'http:', host: 'localhost:3000' }
  global.localStorage = { getItem: () => 'test-token' }
  global.navigator = {
    mediaDevices: { getUserMedia: () => Promise.resolve(fakeStream) },
  }
  global.atob = (s) => Buffer.from(s, 'base64').toString('binary')
})

afterEach(() => {
  vi.useRealTimers()
})

// 24k mono int16 → base64，用于喂 output_audio
function pcmBase64(samples = 240) {
  const buf = Buffer.alloc(samples * 2)
  for (let i = 0; i < samples; i++) buf.writeInt16LE(1000, i * 2)
  return buf.toString('base64')
}

async function startSession(voice) {
  const p = voice.start()
  await vi.advanceTimersByTimeAsync(1)   // 触发 onopen
  await p
  await vi.advanceTimersByTimeAsync(1)   // 让 startCapture 完成
  return FakeWS.last
}

describe('useRealtimeVoice 打断', () => {
  let useRealtimeVoice

  beforeEach(async () => {
    vi.resetModules()
    ;({ useRealtimeVoice } = await import('../useRealtimeVoice.js'))
  })

  it('打断后立刻丢弃后续音频（不播）', async () => {
    const voice = useRealtimeVoice()
    const ws = await startSession(voice)

    ws.emit({ type: 'output_audio', pcm: pcmBase64() })
    await vi.advanceTimersByTimeAsync(10)
    expect(voice.state.value).toBe('speaking')

    voice.interrupt()
    expect(voice.state.value).toBe('listening')

    // 上游仍在推音频（它没有取消机制）
    ws.emit({ type: 'output_audio', pcm: pcmBase64() })
    ws.emit({ type: 'output_audio', pcm: pcmBase64() })
    await vi.advanceTimersByTimeAsync(50)

    // 关键：状态不能被拉回 speaking
    expect(voice.state.value).toBe('listening')
  })

  it('⚠️ 打断后静默一段时间必须解除抑制（否则整个会话静音）', async () => {
    const voice = useRealtimeVoice()
    const ws = await startSession(voice)

    ws.emit({ type: 'output_audio', pcm: pcmBase64() })
    await vi.advanceTimersByTimeAsync(10)

    voice.interrupt()

    // 打断后继续来的音频被丢弃
    ws.emit({ type: 'output_audio', pcm: pcmBase64() })
    await vi.advanceTimersByTimeAsync(10)
    expect(voice.state.value).toBe('listening')

    // 静默超过解除阈值（2.5s）
    await vi.advanceTimersByTimeAsync(3000)

    // 用户再次说话，模型新一轮回答 —— 必须能正常播
    ws.emit({ type: 'output_audio', pcm: pcmBase64() })
    await vi.advanceTimersByTimeAsync(10)
    expect(voice.state.value).toBe('speaking')
  })

  it('连续打断多次，最终仍能恢复播报', async () => {
    const voice = useRealtimeVoice()
    const ws = await startSession(voice)

    for (let i = 0; i < 3; i++) {
      ws.emit({ type: 'output_audio', pcm: pcmBase64() })
      await vi.advanceTimersByTimeAsync(10)
      voice.interrupt()
      ws.emit({ type: 'output_audio', pcm: pcmBase64() })
      await vi.advanceTimersByTimeAsync(10)
    }
    expect(voice.state.value).toBe('listening')

    await vi.advanceTimersByTimeAsync(3000)
    ws.emit({ type: 'output_audio', pcm: pcmBase64() })
    await vi.advanceTimersByTimeAsync(10)
    expect(voice.state.value).toBe('speaking')
  })

  it('打断后旧播放循环必须退出（不能把已取出的块播完）', async () => {
    FakeSource.all.length = 0
    const voice = useRealtimeVoice()
    const ws = await startSession(voice)

    // 灌 4 段：第 1 段在播，后 3 段在队列里
    for (let i = 0; i < 4; i++) {
      ws.emit({ type: 'output_audio', pcm: pcmBase64() })
    }
    await vi.advanceTimersByTimeAsync(10)
    const createdBefore = FakeSource.all.length
    expect(createdBefore).toBeGreaterThan(0)

    voice.interrupt()
    // 打断后旧循环若没退出，会把队列里剩下的块逐个 createBufferSource
    await vi.advanceTimersByTimeAsync(1000)

    // 判据：打断后不应再新建 source（队列已清 + 旧循环已退出）
    expect(FakeSource.all.length).toBe(createdBefore)
  })

  it('新会话开始时复位打断状态', async () => {
    const voice = useRealtimeVoice()
    const ws = await startSession(voice)
    ws.emit({ type: 'output_audio', pcm: pcmBase64() })
    await vi.advanceTimersByTimeAsync(10)
    voice.interrupt()

    // 结束再重开
    voice.stop()
    await vi.advanceTimersByTimeAsync(500)
    const ws2 = await startSession(voice)

    // 新会话第一段音频就要能播（不能因为上一轮的打断而被吞掉）
    ws2.emit({ type: 'output_audio', pcm: pcmBase64() })
    await vi.advanceTimersByTimeAsync(10)
    expect(voice.state.value).toBe('speaking')
  })

  it('打断会 stop() 正在发声的那一段（不是只清队列）', async () => {
    FakeSource.all.length = 0
    const voice = useRealtimeVoice()
    const ws = await startSession(voice)

    // 灌多段音频，确保打断时队列里还有剩余、且有一段正在播
    for (let i = 0; i < 6; i++) {
      ws.emit({ type: 'output_audio', pcm: pcmBase64() })
    }
    await vi.advanceTimersByTimeAsync(10)
    expect(voice.state.value).toBe('speaking')
    expect(FakeSource.all.length).toBeGreaterThan(0)

    voice.interrupt()
    await vi.advanceTimersByTimeAsync(1)

    // 硬判据：至少有一个 source 的 stop() 被真正调用过
    expect(FakeSource.all.some((s) => s.stopped)).toBe(true)
  })
})
