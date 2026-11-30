/**
 * useRealtimeVoice — 断网重连
 *
 * 验收要求：「断网重连后不重复播报」。
 *
 * 关键语义（决定了实现方式）：
 *   上游是**新会话**，重连后不会重发之前的内容 ⇒ 只要本地不重放旧队列，
 *   就天然不会重复播报。所以实现的重点是**丢弃旧队列**，而不是去重。
 *   代价：重连时正在播的那一句会丢（可接受，比重复播报好）。
 *
 * 必须守住的三条：
 *   1. 非主动断开 ⇒ 自动重连，不直接结束会话
 *   2. 重连后旧队列被丢弃（不重复播报）
 *   3. 用户主动停止 / 达到墙钟上限 ⇒ 不重连
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'

const WS_INSTANCES = []

class FakeWS {
  static OPEN = 1
  constructor(url) {
    this.url = url
    this.readyState = FakeWS.OPEN
    this.sent = []
    this.closed = false
    WS_INSTANCES.push(this)
    this._openTimer = setTimeout(() => this.onopen && this.onopen(), 0)
  }
  send(d) { this.sent.push(d) }
  close() {
    this.closed = true
    this.readyState = 3
    clearTimeout(this._openTimer)
    this.onclose && this.onclose()
  }
  emit(obj) { this.onmessage && this.onmessage({ data: JSON.stringify(obj) }) }
  // 模拟网络中断：不调 onclose 之外的任何东西
  dropByNetwork() {
    this.readyState = 3
    this.onclose && this.onclose()
  }
}

class FakeSource {
  static all = []
  constructor() { this.onended = null; this.stopped = false; FakeSource.all.push(this) }
  connect() {}
  start() { this.timer = setTimeout(() => { if (!this.stopped) this.onended && this.onended() }, 50) }
  stop() { this.stopped = true; clearTimeout(this.timer); this.onended && this.onended() }
}

class FakeAudioCtx {
  constructor(o) { this.sampleRate = (o && o.sampleRate) || 24000; this.state = 'running'; this.destination = {} }
  resume() { return Promise.resolve() }
  close() { return Promise.resolve() }
  createBuffer(c, n) { return { copyToChannel() {}, length: n } }
  createBufferSource() { return new FakeSource() }
  createMediaStreamSource() { return { connect() {}, disconnect() {} } }
  get audioWorklet() { return { addModule: () => Promise.resolve() } }
}

class FakeWorkletNode {
  constructor() { this.port = { postMessage() {}, onmessage: null } }
  connect() {}
  disconnect() {}
}

const fakeStream = { getTracks: () => [{ stop() {} }] }

beforeEach(() => {
  vi.useFakeTimers()
  WS_INSTANCES.length = 0
  FakeSource.all.length = 0
  global.WebSocket = FakeWS
  global.AudioContext = FakeAudioCtx
  global.AudioWorkletNode = FakeWorkletNode
  global.location = { protocol: 'http:', host: 'localhost:3000' }
  global.localStorage = { getItem: () => 'tok' }
  global.navigator = { mediaDevices: { getUserMedia: () => Promise.resolve(fakeStream) } }
  global.atob = (s) => Buffer.from(s, 'base64').toString('binary')
})

afterEach(() => { vi.useRealTimers() })

function pcmBase64(n = 240) {
  const b = Buffer.alloc(n * 2)
  for (let i = 0; i < n; i++) b.writeInt16LE(1000, i * 2)
  return b.toString('base64')
}

async function startSession(voice) {
  const p = voice.start()
  await vi.advanceTimersByTimeAsync(1)
  await p
  await vi.advanceTimersByTimeAsync(1)
  return WS_INSTANCES[WS_INSTANCES.length - 1]
}

describe('useRealtimeVoice 断网重连', () => {
  let useRealtimeVoice

  beforeEach(async () => {
    vi.resetModules()
    ;({ useRealtimeVoice } = await import('../useRealtimeVoice.js'))
  })

  it('网络中断 ⇒ 自动重连（不直接结束会话）', async () => {
    const voice = useRealtimeVoice()
    const ws1 = await startSession(voice)
    const before = WS_INSTANCES.length

    ws1.dropByNetwork()
    await vi.advanceTimersByTimeAsync(10)

    // 进入 connecting，而不是 idle/error
    expect(voice.state.value).toBe('connecting')

    // 退避后应新建连接
    await vi.advanceTimersByTimeAsync(1500)
    expect(WS_INSTANCES.length).toBe(before + 1)
  })

  it('重连后旧播放队列被丢弃（不重复播报）', async () => {
    const voice = useRealtimeVoice()
    const ws1 = await startSession(voice)

    // 灌一段音频，让它进入播放队列
    ws1.emit({ type: 'output_audio', pcm: pcmBase64() })
    ws1.emit({ type: 'output_audio', pcm: pcmBase64() })
    await vi.advanceTimersByTimeAsync(5)
    expect(voice.state.value).toBe('speaking')

    ws1.dropByNetwork()
    await vi.advanceTimersByTimeAsync(10)

    // 重连成功
    await vi.advanceTimersByTimeAsync(1500)
    const ws2 = WS_INSTANCES[WS_INSTANCES.length - 1]
    expect(ws2).not.toBe(ws1)

    // 关键：重连后不应有任何"自动开始播报"的行为
    // （旧队列已丢弃；新会话没有音频进来，状态应停在 listening）
    await vi.advanceTimersByTimeAsync(500)
    expect(voice.state.value).toBe('listening')

    // 新会话推音频 ⇒ 正常播（说明不是被抑制）
    ws2.emit({ type: 'output_audio', pcm: pcmBase64() })
    await vi.advanceTimersByTimeAsync(10)
    expect(voice.state.value).toBe('speaking')
  })

  it('重连时队列里有残留音频 ⇒ 必须丢弃（不接着播）', async () => {
    const voice = useRealtimeVoice()
    const ws1 = await startSession(voice)

    // 灌很多段，确保断线时队列里还堆着没播的
    for (let i = 0; i < 8; i++) {
      ws1.emit({ type: 'output_audio', pcm: pcmBase64() })
    }
    await vi.advanceTimersByTimeAsync(5)
    expect(voice.state.value).toBe('speaking')

    const createdBeforeDrop = FakeSource.all.length
    ws1.dropByNetwork()
    await vi.advanceTimersByTimeAsync(10)
    await vi.advanceTimersByTimeAsync(1500)   // 重连完成

    // 重连后若旧队列没清，播放循环会继续 createBufferSource 播残留
    await vi.advanceTimersByTimeAsync(1000)
    // 允许重连本身带来极少量新建（理论上为 0），但不能接近 8
    expect(FakeSource.all.length - createdBeforeDrop).toBeLessThan(3)
  })

  it('用户主动停止 ⇒ 不重连', async () => {
    const voice = useRealtimeVoice()
    await startSession(voice)
    const before = WS_INSTANCES.length

    voice.stop()
    await vi.advanceTimersByTimeAsync(30000)

    expect(WS_INSTANCES.length).toBe(before)   // 没有新建连接
    expect(voice.state.value).toBe('idle')
  })

  it('达到墙钟上限 ⇒ 不重连（重连只会继续烧钱）', async () => {
    const voice = useRealtimeVoice()
    const ws = await startSession(voice)
    const before = WS_INSTANCES.length

    // 后端发 session_timeout
    ws.emit({ type: 'error', message: '会话已达 180 秒上限', code: 'session_timeout' })
    await vi.advanceTimersByTimeAsync(500)

    expect(voice.state.value).toBe('error')
    await vi.advanceTimersByTimeAsync(30000)
    expect(WS_INSTANCES.length).toBe(before)
  })

  it('重连次数超限 ⇒ 报错并结束（不死循环）', async () => {
    const voice = useRealtimeVoice()
    await startSession(voice)

    // 每次连上就断，模拟持续不可用
    for (let i = 0; i < 8; i++) {
      const ws = WS_INSTANCES[WS_INSTANCES.length - 1]
      if (ws && !ws.closed) ws.dropByNetwork()
      await vi.advanceTimersByTimeAsync(9000)
    }

    // finish() 会在 300ms 后把 state 置 idle，所以这里断言的是
    // 「不再处于 connecting（即不会无限重试）」+ 有可见的错误文案
    expect(voice.state.value).not.toBe('connecting')
    expect(voice.error.value).toMatch(/重试|断开|恢复/)
  })

  it('重连成功后已完成的轮次保留（不丢历史）', async () => {
    const voice = useRealtimeVoice()
    const ws1 = await startSession(voice)

    ws1.emit({ type: 'input_transcript', text: '第一问' })
    ws1.emit({ type: 'output_transcript', text: '第一答' })
    await vi.advanceTimersByTimeAsync(10)
    ws1.emit({ type: 'turn_end' })
    await vi.advanceTimersByTimeAsync(10)
    expect(voice.turns.value).toHaveLength(1)

    ws1.dropByNetwork()
    await vi.advanceTimersByTimeAsync(1500)

    // 历史保留，用户能看到之前问过什么
    expect(voice.turns.value).toHaveLength(1)
    expect(voice.turns.value[0].question).toBe('第一问')
  })
})
