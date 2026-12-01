/**
 * PCM 采集 AudioWorklet —— 输出 16kHz mono int16 帧
 *
 * 为什么不用 ScriptProcessor（现有 useLiveTranscription.js:121 用的那个）：
 *   - 主线程执行，会议页有渲染压力时会丢帧
 *   - 已废弃，Safari 上行为不稳定
 *   - 4096 帧 @48kHz ≈ 85ms，对双工交互偏大
 *
 * 设计：
 *   - 在 worker 线程里做 48k→16k 重采样（线性插值，够用且开销低）
 *   - 每 20ms 输出一帧（320 samples @16k = 640 bytes）
 *   - 用 postMessage 把 Int16Array 的 buffer 转移给主线程（零拷贝）
 */

const TARGET_RATE = 16000
const FRAME_MS = 20

class PcmCaptureProcessor extends AudioWorkletProcessor {
  constructor(options) {
    super()
    const opts = (options && options.processorOptions) || {}
    this.targetRate = opts.targetRate || TARGET_RATE
    this.frameSamples = Math.round((this.targetRate * FRAME_MS) / 1000)
    this.ratio = sampleRate / this.targetRate
    // 重采样相位，跨 process() 调用保持连续
    this.pos = 0
    this.prev = 0
    this.out = new Int16Array(this.frameSamples)
    this.outLen = 0
    this.running = true
    this.port.onmessage = (e) => {
      if (e.data && e.data.type === 'stop') this.running = false
    }
  }

  process(inputs) {
    if (!this.running) return false
    const input = inputs[0]
    if (!input || !input[0]) return true

    // 双工只需要单声道；多声道时取第一路
    const ch = input[0]
    const n = ch.length

    // 线性插值重采样：从 this.pos 开始，每 ratio 个源样本取一个目标样本
    let i = this.pos
    while (i < n) {
      const i0 = Math.floor(i)
      const i1 = Math.min(i0 + 1, n - 1)
      const frac = i - i0
      const a = i0 < 0 ? this.prev : ch[i0]
      const b = ch[i1]
      const v = a * (1 - frac) + b * frac

      const s = Math.max(-1, Math.min(1, v))
      this.out[this.outLen++] = s < 0 ? s * 0x8000 : s * 0x7fff

      if (this.outLen >= this.frameSamples) {
        // 转移 buffer（零拷贝），再分配新的
        this.port.postMessage(this.out.buffer, [this.out.buffer])
        this.out = new Int16Array(this.frameSamples)
        this.outLen = 0
      }
      i += this.ratio
    }
    this.prev = ch[n - 1] || 0
    this.pos = i - n
    return true
  }
}

registerProcessor('pcm-capture', PcmCaptureProcessor)
