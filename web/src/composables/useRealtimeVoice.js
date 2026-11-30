/**
 * 实时语音对话 —— Qwen-Audio-3.1-Live 前端
 *
 * 链路：
 *   麦克风 → AudioWorklet(16k PCM 20ms 帧) → WS → 后端代理 → Qwen Live
 *                                        ← 24k PCM 音频 ←
 *
 * ⚠️ 关键约束（都是实测踩出来的）：
 *   1. **按连接墙钟计费**，零音频挂着也扣钱 ⇒ 收到 done 必须立刻 close，
 *      另外本地再设一道硬超时兜底（后端也有，双保险）
 *   2. **停嘴后必须继续推静音**，否则上游 VAD 判不出"说完了"，模型永远不开口
 *   3. 音频必须是 16kHz mono int16 PCM
 *
 * 用法：
 *   const voice = useRealtimeVoice()
 *   await voice.start()          // 请求麦克风 + 建连
 *   voice.stop()                 // 结束（立刻断流，停止计费）
 */
import { ref, computed, onUnmounted } from 'vue'
// worklet 放在 public/ 下按绝对路径加载：
// - 避免 Vite 把 2.3KB 的 worklet 内联成 data: URL（浏览器无法缓存、调试困难）
// - public/ 下的文件原样复制到 dist 根目录，路径稳定
const WORKLET_URL = '/pcm-worklet.js'

const TARGET_RATE = 16000
const OUTPUT_RATE = 24000
const SILENCE_TAIL_MS = 1200     // 停嘴后补推静音时长（上游 VAD 需要）
const HARD_TIMEOUT_MS = 95000    // 本地硬超时（后端 90s，留 5s 余量）

/**
 * 把浏览器的原始错误翻成用户能据此行动的话。
 * 浏览器 getMediaStream 的报错是英文枚举（NotAllowedError / NotFoundError …），
 * 直接甩给用户等于什么都没说 —— 与 MeetingDetailView 失败卡片的做法一致。
 */
function friendlyError(e) {
  const name = e?.name || ''
  const msg = e?.message || String(e || '')
  if (name === 'NotAllowedError' || /permission denied/i.test(msg)) {
    return '没有麦克风权限。请在浏览器地址栏左侧的图标里允许使用麦克风后重试。'
  }
  if (name === 'NotFoundError' || /requested device not found/i.test(msg)) {
    return '没有找到可用的麦克风，请检查设备是否连接。'
  }
  if (name === 'NotReadableError' || /could not start audio source/i.test(msg)) {
    return '麦克风被其他程序占用了，关掉正在录音的应用后重试。'
  }
  if (/audioWorklet/i.test(msg) || /addModule/i.test(msg)) {
    return '当前浏览器不支持语音采集，请换用新版 Chrome / Edge / Safari。'
  }
  return msg || '语音服务启动失败'
}

export function useRealtimeVoice() {
  const state = ref('idle')       // idle | connecting | listening | thinking | speaking | error
  const inputText = ref('')
  const outputText = ref('')
  const error = ref('')
  const toolName = ref('')
  const usageSeconds = ref(0)

  let ws = null
  let audioCtx = null
  let workletNode = null
  let sourceNode = null
  let stream = null
  let playbackCtx = null
  let playQueue = []
  let playing = false
  let hardTimer = null
  let lastAudioAt = 0
  let silenceTimer = null
  let closing = false

  const isActive = computed(() => state.value !== 'idle' && state.value !== 'error')

  // ---------------------------------------------------------------------------
  // 播放：24kHz PCM 排队播
  // ---------------------------------------------------------------------------
  function enqueueAudio(base64) {
    if (!base64) return
    try {
      const bin = atob(base64)
      const bytes = new Uint8Array(bin.length)
      for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i)
      const pcm = new Int16Array(bytes.buffer)
      const f32 = new Float32Array(pcm.length)
      for (let i = 0; i < pcm.length; i++) f32[i] = pcm[i] / 32768
      playQueue.push(f32)
      lastAudioAt = Date.now()
      if (state.value !== 'speaking') state.value = 'speaking'
      pumpPlayback()
    } catch (e) {
      console.warn('[realtimeVoice] 音频解码失败', e)
    }
  }

  async function pumpPlayback() {
    if (playing || !playQueue.length) return
    playing = true
    try {
      if (!playbackCtx) playbackCtx = new AudioContext({ sampleRate: OUTPUT_RATE })
      if (playbackCtx.state === 'suspended') await playbackCtx.resume()

      while (playQueue.length) {
        const chunk = playQueue.shift()
        const buf = playbackCtx.createBuffer(1, chunk.length, OUTPUT_RATE)
        buf.copyToChannel(chunk, 0)
        const src = playbackCtx.createBufferSource()
        src.buffer = buf
        src.connect(playbackCtx.destination)
        await new Promise((resolve) => {
          src.onended = resolve
          src.start()
        })
      }
    } catch (e) {
      console.warn('[realtimeVoice] 播放失败', e)
    } finally {
      playing = false
    }
  }

  function clearPlayback() {
    playQueue = []
    if (playbackCtx) {
      try { playbackCtx.close() } catch { /* ignore */ }
      playbackCtx = null
    }
    playing = false
  }

  // ---------------------------------------------------------------------------
  // 上行：麦克风 → PCM 帧 → WS
  // ---------------------------------------------------------------------------
  function sendSilence() {
    if (!ws || ws.readyState !== WebSocket.OPEN) return
    // 20ms @16k mono int16 = 640 bytes
    ws.send(new Uint8Array(640))
  }

  function scheduleSilenceTail() {
    // ⚠️ 停嘴后必须继续推静音，否则上游 VAD 永远判不出"说完了"
    if (silenceTimer) clearTimeout(silenceTimer)
    const endAt = Date.now() + SILENCE_TAIL_MS
    const tick = () => {
      if (!isActive.value || closing) return
      if (Date.now() >= endAt) { silenceTimer = null; return }
      sendSilence()
      silenceTimer = setTimeout(tick, 20)
    }
    silenceTimer = setTimeout(tick, 20)
  }

  async function startCapture() {
    stream = await navigator.mediaDevices.getUserMedia({
      audio: {
        channelCount: 1,
        echoCancellation: true,
        noiseSuppression: true,
        autoGainControl: true,
      },
    })
    audioCtx = new AudioContext()
    await audioCtx.audioWorklet.addModule(WORKLET_URL)
    sourceNode = audioCtx.createMediaStreamSource(stream)
    workletNode = new AudioWorkletNode(audioCtx, 'pcm-capture', {
      processorOptions: { targetRate: TARGET_RATE },
    })
    workletNode.port.onmessage = (e) => {
      if (ws && ws.readyState === WebSocket.OPEN) {
        ws.send(e.data)   // ArrayBuffer，二进制帧
      }
    }
    sourceNode.connect(workletNode)
    // 不接 destination，避免回声
  }

  function stopCapture() {
    if (silenceTimer) { clearTimeout(silenceTimer); silenceTimer = null }
    if (workletNode) { try { workletNode.port.postMessage({ type: 'stop' }) } catch { /* ignore */ } }
    if (sourceNode) { try { sourceNode.disconnect() } catch { /* ignore */ } }
    if (audioCtx) { try { audioCtx.close() } catch { /* ignore */ } }
    if (stream) { stream.getTracks().forEach((t) => t.stop()) }
    workletNode = null
    sourceNode = null
    audioCtx = null
    stream = null
  }

  // ---------------------------------------------------------------------------
  // WS
  // ---------------------------------------------------------------------------
  function wsUrl() {
    const token = localStorage.getItem('access_token') || ''
    const proto = location.protocol === 'https:' ? 'wss:' : 'ws:'
    return `${proto}//${location.host}/api/v1/ws/voice-live?token=${encodeURIComponent(token)}`
  }

  function handleMessage(ev) {
    if (typeof ev.data !== 'string') return
    let msg
    try { msg = JSON.parse(ev.data) } catch { return }

    switch (msg.type) {
      case 'ready':
        state.value = 'listening'
        break
      case 'input_transcript':
        inputText.value += msg.text || ''
        // 用户又说话了 ⇒ 重新计静音尾巴
        scheduleSilenceTail()
        if (state.value !== 'listening') state.value = 'listening'
        break
      case 'output_transcript':
        outputText.value += msg.text || ''
        state.value = 'thinking'
        break
      case 'output_audio':
        enqueueAudio(msg.pcm)
        break
      case 'tool_call':
        toolName.value = msg.name || ''
        state.value = 'thinking'
        break
      case 'usage':
        usageSeconds.value = msg.seconds || 0
        break
      case 'done':
        finish()
        break
      case 'error':
        error.value = msg.message || '语音服务出错'
        state.value = 'error'
        finish()
        break
      default:
        break
    }
  }

  function finish() {
    if (closing) return
    closing = true
    // ⚠️ 立刻断流 —— 按墙钟计费，挂着就烧钱
    if (ws) { try { ws.close() } catch { /* ignore */ } ws = null }
    stopCapture()
    if (hardTimer) { clearTimeout(hardTimer); hardTimer = null }
    setTimeout(() => { if (state.value !== 'error') state.value = 'idle' }, 300)
  }

  async function start() {
    if (isActive.value) return
    closing = false
    error.value = ''
    inputText.value = ''
    outputText.value = ''
    toolName.value = ''
    usageSeconds.value = 0
    state.value = 'connecting'

    try {
      ws = new WebSocket(wsUrl())
      ws.binaryType = 'arraybuffer'

      await new Promise((resolve, reject) => {
        const to = setTimeout(() => reject(new Error('建连超时')), 10000)
        ws.onopen = () => { clearTimeout(to); resolve() }
        ws.onerror = () => { clearTimeout(to); reject(new Error('建连失败')) }
      })

      ws.onmessage = handleMessage
      ws.onclose = () => { if (!closing) finish() }

      await startCapture()

      // 本地硬超时兜底（后端也有 90s，这里再防一层）
      hardTimer = setTimeout(() => {
        error.value = '会话已达时长上限，已自动结束'
        finish()
      }, HARD_TIMEOUT_MS)

      // 建连后先推 300ms 静音，让上游 VAD 有个干净的起点
      for (let i = 0; i < 15; i++) sendSilence()
    } catch (e) {
      error.value = friendlyError(e)
      state.value = 'error'
      finish()
    }
  }

  function stop() {
    if (closing) return
    // 主动结束：先告诉后端停止，再断流
    if (ws && ws.readyState === WebSocket.OPEN) {
      try { ws.send(JSON.stringify({ type: 'stop' })) } catch { /* ignore */ }
    }
    finish()
  }

  /** 打断当前播报（barge-in）：清空播放队列，继续听 */
  function interrupt() {
    clearPlayback()
    if (state.value === 'speaking') state.value = 'listening'
  }

  onUnmounted(() => {
    stop()
    clearPlayback()
  })

  return {
    state,
    inputText,
    outputText,
    error,
    toolName,
    usageSeconds,
    isActive,
    start,
    stop,
    interrupt,
  }
}
