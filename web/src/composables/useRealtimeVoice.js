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
// 本地硬超时，必须**略大于**后端的 REALTIME_VOICE_MAX_SECONDS（180s），
// 否则会抢在后端之前断开，用户看到的是"本地超时"而不是正常的会话结束。
// 留 10s 余量 ⇒ 190s。
// ⚠️ 改后端上限时这里必须同步改，两者是同一件事的两端。
const HARD_TIMEOUT_MS = 190000
// 打断后「多久没有新音频」算本轮结束。上游不发结束事件，只能这样近似。
// 取 2.5s：实测一轮回答结束后上游确实完全静默（见 qwen_events_dump.py）。
const RELEASE_SILENCE_MS = 2500
// 断线自动重连：最多试 4 次（0.8s / 1.6s / 3.2s / 6.4s 退避，约 12s 窗口）
const MAX_RECONNECT_ATTEMPTS = 4
// 连接稳定满这么久才把重连计数清零（防止「连上立刻断」的抖动导致无限重连）
const STABLE_CONNECTION_MS = 10000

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
  // 多轮：已完成的轮次 [{question, answer}]，当前轮的实时文本仍在 input/outputText
  const turns = ref([])

  let ws = null
  let audioCtx = null
  let workletNode = null
  let sourceNode = null
  let stream = null
  let playbackCtx = null
  let playQueue = []
  let playing = false
  let currentSource = null      // 当前正在播的 BufferSource，打断时要立刻停它
  // 每次打断 +1。用途：让**已在 await 中的**旧循环在恢复执行时察觉自己过期。
  // ⚠️ 诚实说明：这两处守卫目前**没有测试覆盖**（注入故障后用例仍全绿）——
  //    因为 clearPlayback() 已清空 playQueue，旧循环在 while 条件处就退出了，
  //    走不到守卫。它们防的是「stop() 后 onended 尚未触发、队列又被新数据填充」
  //    这个窄窗口，属于防御性代码而非已验证路径。
  let playGeneration = 0
  // 2026-11-30: 上游**没有**取消机制（实测 14 个事件名全部 unsupported_event，
  // server_vad 插话不中止播报，duplex 模式不支持）⇒ 打断只能本地做。
  // ⚠️ 更麻烦的是上游**也不发任何「本轮结束」事件**（实测：一轮里只有
  // input_transcript / output_transcript / usage / output_audio，没有
  // response.done）⇒ 解除抑制只能靠「静默超时」判定，见 suppressTimer。
  let suppressAudio = false
  let suppressTimer = null
  // 断网重连（2026-11-30）
  let reconnectTimer = null
  let reconnectAttempts = 0
  let stableTimer = null
  // 是否允许重连：用户主动停止 / 会话正常结束时不重连
  let shouldReconnect = false
  let hardTimer = null
  let lastAudioAt = 0
  let silenceTimer = null
  let closing = false

  const isActive = computed(() => state.value !== 'idle' && state.value !== 'error')

  // ---------------------------------------------------------------------------
  // 播放：24kHz PCM 排队播
  // ---------------------------------------------------------------------------
  /**
   * 解除打断抑制。上游没有「本轮结束」事件，所以用「一段时间没有新音频」
   * 作为本轮结束的近似判据：静默超过 RELEASE_SILENCE_MS 后，用户再说话
   * 产生的新音频就能正常播放。
   */
  function releaseSuppression() {
    suppressAudio = false
    if (suppressTimer) { clearTimeout(suppressTimer); suppressTimer = null }
  }

  function armReleaseTimer() {
    if (suppressTimer) clearTimeout(suppressTimer)
    suppressTimer = setTimeout(() => {
      suppressTimer = null
      suppressAudio = false
    }, RELEASE_SILENCE_MS)
  }

  function enqueueAudio(base64) {
    if (!base64) return
    // 打断后上游仍在继续生成（它没有取消机制）⇒ 直接丢弃，不能塞回队列。
    // 但静默一段时间后必须解除，否则用户再也听不到声音。
    if (suppressAudio) {
      armReleaseTimer()
      return
    }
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
    const gen = playGeneration
    try {
      if (!playbackCtx) playbackCtx = new AudioContext({ sampleRate: OUTPUT_RATE })
      if (playbackCtx.state === 'suspended') await playbackCtx.resume()

      while (playQueue.length) {
        // 打断后旧循环必须退出，否则它会继续播完已取出的块
        if (gen !== playGeneration) return
        const chunk = playQueue.shift()
        const buf = playbackCtx.createBuffer(1, chunk.length, OUTPUT_RATE)
        buf.copyToChannel(chunk, 0)
        const src = playbackCtx.createBufferSource()
        src.buffer = buf
        src.connect(playbackCtx.destination)
        currentSource = src
        await new Promise((resolve) => {
          src.onended = resolve
          src.start()
        })
        if (currentSource === src) currentSource = null
      }
    } catch (e) {
      console.warn('[realtimeVoice] 播放失败', e)
    } finally {
      // 只有本代循环才有资格复位 playing，否则会放行被打断的并发循环
      if (gen === playGeneration) playing = false
      // 多轮交互：一段播完且队列已空 ⇒ 回到「可以再问」的状态。
      // 否则 state 会永远停在 speaking，用户不知道还能不能说话。
      if (gen === playGeneration && !playQueue.length && !suppressAudio
          && state.value === 'speaking') {
        state.value = 'listening'
      }
    }
  }

  /**
   * 一轮对话结束（连接仍在）。
   * 上游不发结束事件，所以这可能来自后端静默判定，也可能是未来协议升级。
   * 必须做两件事：解除打断抑制（否则下一轮静音）、把状态放回可提问。
   */
  function onTurnEnd() {
    releaseSuppression()
    // 队列里可能还有没播完的音频，让它继续播；播完由 pumpPlayback 收尾。
    // 若已经没在播，本轮结束就意味着可以再问 —— 除 error/idle 外都回 listening。
    if (!playQueue.length && !playing
        && state.value !== 'error' && state.value !== 'idle') {
      state.value = 'listening'
    }
    // 多轮：把本轮问答留档，然后清空面板上的实时区，供下一轮使用。
    // 不清的话第 2 轮的文字会接在第 1 轮后面，读起来像一段没分段的长文。
    if (inputText.value || outputText.value) {
      turns.value.push({
        question: inputText.value,
        answer: outputText.value,
      })
      inputText.value = ''
      outputText.value = ''
      toolName.value = ''
    }
  }

  function clearPlayback() {
    // 立刻停掉正在发声的那一段（stop() 后 onended 会触发，旧循环随即退出）
    if (currentSource) {
      try { currentSource.stop() } catch { /* ignore */ }
      currentSource = null
    }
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
        if (state.value !== 'speaking') state.value = 'thinking'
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
      case 'turn_end':
        // 本轮结束，**连接仍在**（多轮交互）⇒ 只收尾本轮，绝不 finish()
        onTurnEnd()
        break
      case 'done':
        // 旧后端/旧协议：真表示会话结束 ⇒ 清干净
        releaseSuppression()
        finish()
        break
      case 'response_done':
        // 上游若某天开始发结束事件就走这条；当前实测它不发（保留以防协议升级）
        onTurnEnd()
        break
      case 'error':
        // 这些错误重连也没用（超时是计费保护、鉴权失败要重新登录）
        if (msg.code === 'session_timeout' || msg.code === 'unauthorized') {
          shouldReconnect = false
        }
        error.value = msg.message || '语音服务出错'
        state.value = 'error'
        finish()
        break
      default:
        break
    }
  }

  function clearReconnectTimer() {
    if (reconnectTimer) { clearTimeout(reconnectTimer); reconnectTimer = null }
  }

  /**
   * 断线后自动重连。
   *
   * ⚠️ 为什么不会重复播报：上游是**新会话**，重连后不会重发之前的内容；
   * 本地也主动丢弃旧播放队列（`playGeneration += 1` + `playQueue = []`）。
   * 代价是重连时**正在播的那一句会丢**，这是可接受的（比重复播报好）。
   *
   * ⚠️ 不能重连的情形（都会让 `shouldReconnect=false`）：
   *   - 用户主动停止 / 关闭面板
   *   - 达到墙钟上限（再连就是继续烧钱）
   *   - 鉴权失败（重试也没用）
   */
  function scheduleReconnect() {
    if (!shouldReconnect) return
    if (reconnectTimer) return
    if (reconnectAttempts >= MAX_RECONNECT_ATTEMPTS) {
      error.value = '连接已断开，重试多次仍未恢复。请重新打开语音对话。'
      state.value = 'error'
      finish()
      return
    }
    reconnectAttempts += 1
    const delay = Math.min(8000, 800 * Math.pow(2, reconnectAttempts - 1))
    state.value = 'connecting'
    reconnectTimer = setTimeout(() => {
      reconnectTimer = null
      reconnectNow()
    }, delay)
  }

  async function reconnectNow() {
    if (!shouldReconnect || closing) return
    // 旧连接与采集全部清掉，避免两套并存
    if (ws) { try { ws.close() } catch { /* ignore */ } ws = null }
    stopCapture()
    // ⚠️ 丢弃旧队列：上游新会话不会重发，留着只会播完上一轮的残留
    playGeneration += 1
    clearPlayback()
    releaseSuppression()

    try {
      await openConnection()
      // 重连成功：保留已完成的轮次，当前轮重新开始
      //
      // ⚠️ 不能在这里把 reconnectAttempts 清零 —— 否则「连上立刻断」的抖动
      // （网络时通时断）会让计数永远归零 ⇒ 无限重连、无限烧钱。
      // 正确做法：只有**稳定连接满一段时间**才清零（见 openConnection 里的
      // stableTimer）。这里只重置「当前轮」的 UI 状态。
      inputText.value = ''
      outputText.value = ''
      state.value = 'listening'
    } catch (e) {
      // 鉴权失败不再重试
      if (e && e.authFailed) {
        error.value = '登录已过期，请刷新页面后重试。'
        state.value = 'error'
        shouldReconnect = false
        finish()
        return
      }
      scheduleReconnect()
    }
  }

  function finish() {
    if (closing) return
    closing = true
    clearReconnectTimer()
    // 会话结束前把没来得及 turn_end 的最后一轮也留档，否则用户看不完整
    if ((inputText.value || outputText.value) && !error.value) {
      turns.value.push({
        question: inputText.value,
        answer: outputText.value,
      })
      inputText.value = ''
      outputText.value = ''
    }
    // ⚠️ 立刻断流 —— 按墙钟计费，挂着就烧钱
    if (ws) { try { ws.close() } catch { /* ignore */ } ws = null }
    stopCapture()
    if (hardTimer) { clearTimeout(hardTimer); hardTimer = null }
    if (suppressTimer) { clearTimeout(suppressTimer); suppressTimer = null }
    if (stableTimer) { clearTimeout(stableTimer); stableTimer = null }
    setTimeout(() => { if (state.value !== 'error') state.value = 'idle' }, 300)
  }

  async function start() {
    if (isActive.value) return
    closing = false
    // 新会话必须复位打断状态，否则上一轮打断会让整个会话都听不到声音
    releaseSuppression()
    playGeneration += 1
    playQueue = []
    error.value = ''
    inputText.value = ''
    outputText.value = ''
    toolName.value = ''
    usageSeconds.value = 0
    turns.value = []          // 新会话从空历史开始
    reconnectAttempts = 0
    shouldReconnect = true    // 允许断线重连
    state.value = 'connecting'

    try {
      await openConnection()
    } catch (e) {
      error.value = friendlyError(e)
      state.value = 'error'
      finish()
    }
  }

  /**
   * 建立 WS + 启动采集。首次连接与重连共用。
   * 失败时抛出，由调用方决定是「报错」还是「重连」。
   */
  async function openConnection() {
    ws = new WebSocket(wsUrl())
    ws.binaryType = 'arraybuffer'

    await new Promise((resolve, reject) => {
      const to = setTimeout(() => reject(new Error('建连超时')), 10000)
      ws.onopen = () => { clearTimeout(to); resolve() }
      ws.onerror = () => { clearTimeout(to); reject(new Error('建连失败')) }
    })

    ws.onmessage = handleMessage
    ws.onclose = () => {
      if (closing) return
      // 非用户主动关闭 ⇒ 尝试重连（而不是直接结束会话）
      if (shouldReconnect) {
        // ⚠️ 断线瞬间就要丢弃播放队列，不能等到 0.8s 后 reconnectNow 才清 ——
        // 否则这 0.8 秒里旧队列还在播，用户会听到一段「断线前的话」，
        // 而且重连后还要再清一次（实测：重连时队列里还剩 7 段在播）。
        playGeneration += 1
        clearPlayback()
        scheduleReconnect()
      } else {
        finish()
      }
    }

    await startCapture()

    // 稳定连接满 10s 才把重连计数清零。
    // 否则「连上立刻断」的抖动会让计数永远归零 ⇒ 无限重连。
    if (stableTimer) { clearTimeout(stableTimer); stableTimer = null }
    stableTimer = setTimeout(() => {
      stableTimer = null
      reconnectAttempts = 0
    }, STABLE_CONNECTION_MS)

    // 本地硬超时兜底（后端 180s 墙钟上限，这里再防一层）
    if (hardTimer) { clearTimeout(hardTimer); hardTimer = null }
    hardTimer = setTimeout(() => {
      shouldReconnect = false     // 到上限了，重连只会继续烧钱
      error.value = '会话已达时长上限，已自动结束'
      finish()
    }, HARD_TIMEOUT_MS)

    // 建连后先推 300ms 静音，让上游 VAD 有个干净的起点
    for (let i = 0; i < 15; i++) sendSilence()
  }

  function stop() {
    if (closing) return
    // 用户主动结束 ⇒ 不再重连
    shouldReconnect = false
    clearReconnectTimer()
    // 主动结束：先告诉后端停止，再断流
    if (ws && ws.readyState === WebSocket.OPEN) {
      try { ws.send(JSON.stringify({ type: 'stop' })) } catch { /* ignore */ }
    }
    finish()
  }

  /**
   * 打断当前播报（barge-in）。
   *
   * ⚠️ 上游**没有取消机制**（2026-11-30 实测：14 个取消事件名全部
   * `unsupported_event`；server_vad 下推用户语音不中止播报；duplex 模式
   * `UNSUPPORTED: Frontend provider does not support the requested turn mode`）
   * ⇒ 上游会继续把剩余音频推下来，**只能本地丢弃**，直到本轮结束。
   *
   * 三件事缺一不可：
   *   1. 立刻 stop() 正在发声的那一段（只清队列的话它会播完）
   *   2. 代数 +1 让旧播放循环退出（否则它拿着已取出的块继续播）
   *   3. suppressAudio 标记，丢弃后续所有 output_audio
   *
   * 第 3 条的解除靠 armReleaseTimer()（上游不发结束事件，只能靠静默判定），
   * 否则一次打断会让**整个会话**再也听不到声音。
   */
  function interrupt() {
    playGeneration += 1
    clearPlayback()
    suppressAudio = true
    armReleaseTimer()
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
    turns,
    isActive,
    start,
    stop,
    interrupt,
  }
}
