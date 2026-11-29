/**
 * 会议中实时字幕（最小版本，线上 ASR）。
 *
 * 设计边界：
 *  - 只把当前录音流切成 5 秒 PCM 窗口，调后端 /live-transcribe；
 *  - 后端调用 MiniMax asr-1.0（线上模型），不写数据库；
 *  - 实时字幕只用于会议中查看，结束时仍走正式 ASR/声纹/纪要。
 */
import { ref } from 'vue'
import axios from 'axios'
import { useGlobalRecorder } from '@/composables/useGlobalRecorder'

const SEGMENT_SECONDS = 5
const TARGET_RATE = 16000
const MAX_DISPLAY_CHARS = 800

function resampleTo16k(input, srcRate) {
  if (!input.length) return input
  if (srcRate === TARGET_RATE) return input
  const ratio = srcRate / TARGET_RATE
  const length = Math.floor(input.length / ratio)
  const out = new Float32Array(length)
  for (let i = 0; i < length; i++) {
    const pos = i * ratio
    const i0 = Math.floor(pos)
    const i1 = Math.min(i0 + 1, input.length - 1)
    const frac = pos - i0
    out[i] = input[i0] * (1 - frac) + input[i1] * frac
  }
  return out
}

function toPcm16(samples) {
  const out = new Int16Array(samples.length)
  for (let i = 0; i < samples.length; i++) {
    const v = Math.max(-1, Math.min(1, samples[i]))
    out[i] = v < 0 ? v * 0x8000 : v * 0x7fff
  }
  return out
}

export function useLiveTranscription() {
  const text = ref('')
  const lines = ref([])
  const running = ref(false)
  const lastError = ref('')

  let meetingId = null
  let audioContext = null
  let sourceNode = null
  let processorNode = null
  let sinkNode = null
  let pending = []
  let pendingSamples = 0
  let sending = false
  let sessionToken = 0

  function appendText(part) {
    const clean = String(part || '').trim()
    if (!clean) return
    const next = (text.value ? text.value + clean : clean)
    text.value = next.slice(-MAX_DISPLAY_CHARS)
    // 字幕按 5s 窗口分行；相同相邻文本不重复堆叠。
    if (lines.value[lines.value.length - 1] === clean) return
    lines.value = [...lines.value, clean].slice(-6)
  }

  async function flushBuffer() {
    if (sending || !pendingSamples) return
    const srcRate = audioContext?.sampleRate || 48000
    const total = new Float32Array(pendingSamples)
    let offset = 0
    for (const chunk of pending) {
      total.set(chunk, offset)
      offset += chunk.length
    }
    pending = []
    pendingSamples = 0

    sending = true
    const token = sessionToken
    try {
      const pcm = toPcm16(resampleTo16k(total, srcRate))
      if (!pcm.length) return
      const res = await axios.post(
        `/api/v1/meetings/${meetingId}/live-transcribe`,
        pcm.buffer,
        {
          headers: { 'Content-Type': 'application/octet-stream' },
          timeout: 30000,
        }
      )
      if (token === sessionToken) appendText(res?.data?.text)
    } catch (err) {
      if (token !== sessionToken) return
      const status = err?.response?.status
      lastError.value = err?.response?.data?.detail || err?.message || '实时转写失败'
      // 线上 ASR 不可用时不制造重试风暴，直接停掉本次实时字幕。
      if (status === 503 || status === 429) stop()
    } finally {
      if (token === sessionToken) sending = false
    }
  }

  async function start(id) {
    if (running.value) return true
    const mid = Number(id)
    if (!Number.isFinite(mid) || mid <= 0) return false
    const stream = useGlobalRecorder().getMediaStream()
    if (!stream) return false

    try {
      meetingId = mid
      text.value = ''
      lines.value = []
      lastError.value = ''
      sessionToken += 1
      audioContext = new AudioContext()
      await audioContext.resume()
      sourceNode = audioContext.createMediaStreamSource(stream)
      processorNode = audioContext.createScriptProcessor(4096, 1, 1)
      sinkNode = audioContext.createGain()
      sinkNode.gain.value = 0
      processorNode.onaudioprocess = (event) => {
        if (!running.value) return
        const data = event.inputBuffer.getChannelData(0)
        pending.push(new Float32Array(data))
        pendingSamples += data.length
        if (pendingSamples >= Math.round(audioContext.sampleRate * SEGMENT_SECONDS)) {
          void flushBuffer()
        }
      }
      sourceNode.connect(processorNode)
      processorNode.connect(sinkNode)
      sinkNode.connect(audioContext.destination)
      running.value = true
      return true
    } catch (err) {
      lastError.value = err?.message || '无法启动实时字幕'
      stop()
      return false
    }
  }

  function stop() {
    running.value = false
    sessionToken += 1
    processorNode?.disconnect()
    sourceNode?.disconnect()
    sinkNode?.disconnect()
    processorNode = null
    sourceNode = null
    sinkNode = null
    pending = []
    pendingSamples = 0
    sending = false
    meetingId = null
    if (audioContext) {
      audioContext.close().catch(() => {})
      audioContext = null
    }
  }

  return { text, lines, running, lastError, start, stop }
}