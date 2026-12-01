/**
 * useRealtimeVoice — 多轮交互语义测试
 *
 * 2026-11-30 改造：一条连接内可连续多轮对话。
 *
 * 三个必须守住的行为：
 *   1. 收到 `turn_end` **不能**关闭连接（旧代码把 done 当会话结束）
 *   2. 一轮结束后状态必须回到 listening，否则用户不知道还能不能说话
 *   3. 已完成轮次要留档到 turns，且当前轮文本要清空（否则多轮文字连成一段）
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'

class FakeWS {
  static OPEN = 1
  constructor(url) {
    this.url = url
    this.readyState = FakeWS.OPEN
    this.sent = []
    this.closed = false
    FakeWS.last = this
    setTimeout(() => this.onopen && this.onopen(), 0)
  }
  send(d) { this.sent.push(d) }
  close() { this.closed = true; this.readyState = 3; this.onclose && this.onclose() }
  emit(obj) { this.onmessage && this.onmessage({ data: JSON.stringify(obj) }) }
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
  global.WebSocket = FakeWS
  global.AudioContext = FakeAudioCtx
  global.AudioWorkletNode = FakeWorkletNode
  global.location = { protocol: 'http:', host: 'localhost:3000' }
  global.localStorage = { getItem: () => 't' }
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
  return FakeWS.last
}

describe('useRealtimeVoice 多轮交互', () => {
  let useRealtimeVoice

  beforeEach(async () => {
    vi.resetModules()
    ;({ useRealtimeVoice } = await import('../useRealtimeVoice.js'))
  })

  it('turn_end 不关闭连接（这是多轮的核心）', async () => {
    const voice = useRealtimeVoice()
    const ws = await startSession(voice)

    ws.emit({ type: 'turn_end' })
    await vi.advanceTimersByTimeAsync(500)

    // 连接必须仍然打开，状态回到可提问（不是 idle）
    expect(ws.closed).toBe(false)
    expect(voice.state.value).toBe('listening')
  })

  it('turn_end 后仍能收到下一轮的音频并播放', async () => {
    const voice = useRealtimeVoice()
    const ws = await startSession(voice)

    // 第一轮
    ws.emit({ type: 'input_transcript', text: '第一个问题' })
    ws.emit({ type: 'output_transcript', text: '第一个回答' })
    ws.emit({ type: 'output_audio', pcm: pcmBase64() })
    await vi.advanceTimersByTimeAsync(80)
    ws.emit({ type: 'turn_end' })
    await vi.advanceTimersByTimeAsync(50)

    // 第二轮
    ws.emit({ type: 'input_transcript', text: '第二个问题' })
    ws.emit({ type: 'output_audio', pcm: pcmBase64() })
    await vi.advanceTimersByTimeAsync(20)
    expect(voice.state.value).toBe('speaking')
  })

  it('一轮结束后留档到 turns，当前轮文本清空', async () => {
    const voice = useRealtimeVoice()
    const ws = await startSession(voice)

    ws.emit({ type: 'input_transcript', text: '问题一' })
    ws.emit({ type: 'output_transcript', text: '回答一' })
    await vi.advanceTimersByTimeAsync(10)

    ws.emit({ type: 'turn_end' })
    await vi.advanceTimersByTimeAsync(10)

    expect(voice.turns.value).toHaveLength(1)
    expect(voice.turns.value[0]).toEqual({ question: '问题一', answer: '回答一' })
    // 当前轮已清空，下一轮不会接在后面
    expect(voice.inputText.value).toBe('')
    expect(voice.outputText.value).toBe('')
  })

  it('连续三轮：turns 累积，当前轮始终独立', async () => {
    const voice = useRealtimeVoice()
    const ws = await startSession(voice)

    for (let i = 1; i <= 3; i++) {
      ws.emit({ type: 'input_transcript', text: `问题${i}` })
      ws.emit({ type: 'output_transcript', text: `回答${i}` })
      await vi.advanceTimersByTimeAsync(10)
      ws.emit({ type: 'turn_end' })
      await vi.advanceTimersByTimeAsync(10)
    }

    expect(voice.turns.value).toHaveLength(3)
    expect(voice.turns.value.map((t) => t.question)).toEqual(['问题1', '问题2', '问题3'])
    expect(ws.closed).toBe(false)
  })

  it('播放结束且队列为空 ⇒ 状态回到 listening（不会卡在 speaking）', async () => {
    const voice = useRealtimeVoice()
    const ws = await startSession(voice)

    ws.emit({ type: 'output_audio', pcm: pcmBase64() })
    await vi.advanceTimersByTimeAsync(20)
    expect(voice.state.value).toBe('speaking')

    // 让那段音频播完（FakeSource 50ms 后 onended）
    await vi.advanceTimersByTimeAsync(200)
    expect(voice.state.value).toBe('listening')
  })

  it('会话结束时把最后一轮也留档（不留半截）', async () => {
    const voice = useRealtimeVoice()
    const ws = await startSession(voice)

    ws.emit({ type: 'input_transcript', text: '最后的问题' })
    ws.emit({ type: 'output_transcript', text: '最后的回答' })
    await vi.advanceTimersByTimeAsync(10)

    // 没收到 turn_end 就直接结束
    voice.stop()
    await vi.advanceTimersByTimeAsync(500)

    expect(voice.turns.value).toHaveLength(1)
    expect(voice.turns.value[0].question).toBe('最后的问题')
    expect(voice.turns.value[0].answer).toBe('最后的回答')
  })

  it('新会话清空历史轮次', async () => {
    const voice = useRealtimeVoice()
    const ws = await startSession(voice)
    ws.emit({ type: 'input_transcript', text: '旧问题' })
    ws.emit({ type: 'output_transcript', text: '旧回答' })
    await vi.advanceTimersByTimeAsync(10)
    ws.emit({ type: 'turn_end' })
    await vi.advanceTimersByTimeAsync(10)
    expect(voice.turns.value).toHaveLength(1)

    voice.stop()
    await vi.advanceTimersByTimeAsync(500)
    await startSession(voice)

    expect(voice.turns.value).toHaveLength(0)
  })
})
