/**
 * 全局录音器单例
 * 录音在后台持续进行，不受组件销毁/挂载影响。
 * AudioRecorder 组件只是这个单例的 UI 壳。
 */

import { ref, readonly } from 'vue'

// ===== 模块级工具函数 =====

/**
 * getUserMedia 调用加 Promise.race timeout 兜底 (#207 直接根因)
 * 2026-07-16 修复: HarmonyOS 6.x ArkWeb 6.0 内核 + 企业微信 X5 老内核 +
 *   部分内嵌 WebView 调 getUserMedia 既不 resolve 也不 reject, UI 永久卡死。
 *   修复: 5s 内未拿到 stream 主动 reject, 让 handleStart catch 块能感知失败并 rollback 会议。
 * @param {number} timeoutMs
 * @returns {Promise<MediaStream>}
 */
function getUserMediaWithTimeout(timeoutMs) {
  const getUserMediaPromise = navigator.mediaDevices.getUserMedia({ audio: true })
  const timeoutPromise = new Promise((_, __reject) =>
    setTimeout(() => __reject(new Error(
      `getUserMedia ${timeoutMs}ms timeout (浏览器可能不支持, 如 HarmonyOS ArkWeb / 企业微信 X5)`
    )), timeoutMs)
  )
  return Promise.race([getUserMediaPromise, timeoutPromise])
}

/**
 * 探测浏览器支持的 MediaRecorder MIME 类型。
 * 2026-07-16 修复 (#207): 主录音路径原本硬编码 'audio/webm;codecs=opus',
 *   iOS Safari / HarmonyOS ArkWeb / 企业微信 X5 / 老 WebView 不支持即抛
 *   NotSupportedError, 导致录音链路直接中断。
 * 修复: 探测链 webm;opus → webm → ogg;opus → mp4, 任一支持即用。
 *   (其他 7 个录音组件 VoiceRecorder/VoiceTestDialog/VoiceprintEnrollDialog
 *    /mobile/VoiceprintEnrollFlow/mobile/VoiceTestFlow/MobileChatView
 *    已有类似探测, 此处统一抽到 useGlobalRecorder)
 * @returns {string} 支持的 MIME 类型, 空字符串表示走浏览器默认
 */
function getSupportedMimeType() {
  if (typeof MediaRecorder === 'undefined' || !MediaRecorder.isTypeSupported) {
    return ''  // 浏览器不支持 MediaRecorder (e.g. 企业微信 X5 老内核)
  }
  const candidates = [
    'audio/webm;codecs=opus',
    'audio/webm',
    'audio/ogg;codecs=opus',
    'audio/mp4',  // iOS Safari 必须
  ]
  for (const m of candidates) {
    try {
      if (MediaRecorder.isTypeSupported(m)) return m
    } catch {
      // 单个候选探测抛错不影响整体
      continue
    }
  }
  return ''  // 都不支持, 走浏览器默认
}

// ===== 模块级状态（跨组件持久） =====
let mediaRecorder = null
let mediaStream = null
let audioContext = null
let analyser = null
let dataArray = null
let audioChunks = []
let timerInterval = null
let animationFrame = null
let chunkIndex = 0              // 已发出的 chunk 序号（仅 start 时重置）
let recorderStartEpoch = null  // 2026-06-27 新增：本次录音会话的 wall clock 起点（毫秒）
// 2026-10-08 P0-1: 当前录音会话的 meetingId（由调用方 setCurrentMeetingId 设置），
// 让 start() 成功后能兜底 ensureHeartbeat —— 用例：调用方提前设 id 然后 start 录音。
// 候选实现：
//   - 任务书「重要陷阱 1」要求 useGlobalRecorder 不感知 meetingId 强耦合,
//     因此 setter 是显式契约，start() 仅在 setter 调用过且 start 成功后才兜底心跳
//   - 这是个弱契约, 强保证仍由 AudioRecorder.watch + MeetingRoomView.onMounted 兜底
let pendingMeetingIdForHeartbeat = null
// 2026-11-16 会议恢复加固：模块级录音会话 ID。
// 每次 start()（含刷新恢复 start）都新建，传给心跳让后端能区分「上一轮残留心跳」与「本轮录音」。
// 组件卸载/重挂载不会改它，只有真正的新 start() 才重置。
let currentSessionId = null
const chunkCallbacks = []       // 外部 chunk 钩子（阶段1: 边录边传持久化用）

/** 生成录音会话 ID：优先 crypto.randomUUID，老 WebView 用时间戳+随机数兜底 */
function createSessionId() {
  try {
    if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
      return crypto.randomUUID()
    }
  } catch {
    // 某些内嵌 WebView 暴露 crypto 但 randomUUID 抛错 → 走兜底
  }
  return `${Date.now()}-${Math.random().toString(36).slice(2, 10)}`
}

/** 供 UI / 心跳调用方读取当前录音会话 ID */
export function getCurrentSessionId() {
  return currentSessionId
}

// ===== 响应式状态（UI 绑定） =====
const state = ref('idle')       // idle | recording | paused | stopped
const elapsed = ref(0)
const barHeights = ref([4, 4, 4, 4, 4])
const isPaused = ref(false)

// ===== 方法 =====

async function start() {
  if (state.value === 'recording' || state.value === 'paused') return

  state.value = 'recording'
  // 新录音会话 = 新 sessionId（即使 recordingStartEpoch 因恢复路径保留旧值）
  currentSessionId = createSessionId()
  // 2026-06-27 改：不再无条件清零 elapsed。
  // 手动 start() 路径（用户点"开始听会"）elapsed 默认 0 → 行为不变。
  // 刷新恢复路径（MeetingRoomView 先调 setElapsed(N) 再 start()）保留 N，
  // 让 setInterval 从 N+1 起跳，实现"计时器接续"。
  isPaused.value = false
  if (!recorderStartEpoch) recorderStartEpoch = Date.now()
  // chunkIndex 不重置 — 留给 setChunkStartIndex() 控制（刷新后从 last_chunk_index+1 续传）

  mediaStream = await getUserMediaWithTimeout(5000)

  // 音频分析
  audioContext = new AudioContext()
  const source = audioContext.createMediaStreamSource(mediaStream)
  analyser = audioContext.createAnalyser()
  analyser.fftSize = 256
  source.connect(analyser)
  dataArray = new Uint8Array(analyser.frequencyBinCount)

  // MediaRecorder
  // 2026-07-16 修复 (#207): 不再硬编码 webm/opus, 用探测链兜底 iOS Safari / HarmonyOS / 老 WebView
  const supportedMime = getSupportedMimeType()
  mediaRecorder = supportedMime
    ? new MediaRecorder(mediaStream, { mimeType: supportedMime })
    : new MediaRecorder(mediaStream)
  audioChunks = []

  mediaRecorder.ondataavailable = (e) => {
    if (e.data.size === 0) return
    audioChunks.push(e.data)
    // 通知所有外部 chunk 订阅者（不阻塞 ondataavailable 本身）
    const idx = chunkIndex++
    for (const cb of chunkCallbacks) {
      try {
        cb({ index: idx, blob: e.data, size: e.data.size })
      } catch (err) {
        console.error('[useGlobalRecorder] chunk callback 错误:', err)
      }
    }
  }

  mediaRecorder.start(1000)

  // 计时器
  timerInterval = setInterval(() => { elapsed.value++ }, 1000)

  // 音量动画
  updateVolumeBars()

  // 2026-10-08 P0-1 / 2026-11-16 加固 (会议 255 事故): 兜底心跳 —— 如果调用方在 start() 之前
  // 通过 setCurrentMeetingId 注册过 meetingId, 这里直接 ensureHeartbeat。
  // 这是弱契约: 真正的强保证仍由 AudioRecorder.watch + MeetingRoomView.onMounted 提供
  if (pendingMeetingIdForHeartbeat) {
    try {
      const { ensureHeartbeat } = await import('./useRecordingHeartbeat')
      ensureHeartbeat(pendingMeetingIdForHeartbeat, { sessionId: currentSessionId, phase: 'recording' })
    } catch (err) {
      console.warn('[useGlobalRecorder] 兜底心跳启动失败 (best-effort):', err?.message)
    }
  }
}

function pause() {
  if (mediaRecorder?.state === 'recording') {
    mediaRecorder.pause()
    state.value = 'paused'
    isPaused.value = true
    clearInterval(timerInterval)
    cancelAnimationFrame(animationFrame)
  }
}

function resumePaused() {
  if (mediaRecorder?.state === 'paused') {
    mediaRecorder.resume()
    state.value = 'recording'
    isPaused.value = false
    timerInterval = setInterval(() => { elapsed.value++ }, 1000)
    updateVolumeBars()
  }
}

function stop() {
  return new Promise((resolve) => {
    if (!mediaRecorder || mediaRecorder.state === 'inactive') {
      state.value = 'stopped'
      cleanup()
      resolve(null)
      return
    }

    mediaRecorder.onstop = () => {
      const blob = new Blob(audioChunks, { type: 'audio/webm' })
      state.value = 'stopped'
      cleanup()
      resolve(blob)
    }

    mediaRecorder.stop()
  })
}

function cleanup() {
  clearInterval(timerInterval)
  cancelAnimationFrame(animationFrame)
  timerInterval = null
  animationFrame = null
  if (mediaStream) {
    mediaStream.getTracks().forEach(t => t.stop())
    mediaStream = null
  }
  if (audioContext && audioContext.state !== 'closed') {
    audioContext.close()
    audioContext = null
  }
  mediaRecorder = null
  analyser = null
  dataArray = null
}

function updateVolumeBars() {
  if (!analyser) return
  analyser.getByteFrequencyData(dataArray)

  const bands = 5
  const step = Math.floor(dataArray.length / bands)
  const heights = []
  for (let i = 0; i < bands; i++) {
    let sum = 0
    for (let j = i * step; j < (i + 1) * step; j++) {
      sum += dataArray[j]
    }
    const avg = sum / step
    heights.push(Math.max(4, Math.min(40, avg / 4)))
  }
  barHeights.value = heights

  if (state.value === 'recording') {
    animationFrame = requestAnimationFrame(updateVolumeBars)
  }
}

/** 当前是否正在录音（含暂停） */
function isActive() {
  return state.value === 'recording' || state.value === 'paused'
}

/** 重置为 idle（录音结束后调用，允许开始新录音） */
function reset() {
  state.value = 'idle'
  elapsed.value = 0
  barHeights.value = [4, 4, 4, 4, 4]
  isPaused.value = false
  audioChunks = []
  chunkIndex = 0
  recorderStartEpoch = null
}

/**
 * 2026-06-27 新增：显式设置 elapsed 秒数。
 * 用于刷新后从后端回填真实已录制时长。**必须在 start() 之前调用**，
 * 因为 start() 启动的 setInterval 会从 elapsed.value +1 起跳。
 * @param {number} seconds
 */
function setElapsed(seconds) {
  const n = Math.max(0, Math.floor(Number(seconds) || 0))
  elapsed.value = n
}

/**
 * 2026-06-27 新增：从后端返回的 recording_started_at ISO 字符串恢复 elapsed。
 * 计算 (now - startedAt) / 1000 秒数并设给 elapsed。
 *
 * 时区修复（2026-06-27 v3.1）：后端存的 naive datetime 是 **UTC**（数据库
 * current_setting('TIMEZONE')='UTC'），前端 `new Date(isoString)` 默认按
 * 浏览器本地时区解析 → 北京时间差 +8 小时，elapsed 永远多算 8 小时。
 * 修复：解析时强制追加 'Z' 后缀（UTC）→ `new Date(iso+Z).getTime()` 正确。
 * 已带 'Z' 或 '+HH:MM' 偏移的字符串原样使用（不重复加）。
 * @param {string} isoDatetime - 后端 MeetingResponse.recording_started_at
 */
function resumeFromStartedAt(isoDatetime) {
  if (!isoDatetime) return
  // v3.1 时区修复：naive datetime 视为 UTC，显式加 'Z' 后缀
  let isoStr = String(isoDatetime).trim()
  if (!isoStr.endsWith('Z') && !/[\-+]\d{2}:?\d{2}$/.test(isoStr)) {
    isoStr = isoStr + 'Z'
  }
  const startMs = new Date(isoStr).getTime()
  if (Number.isNaN(startMs)) {
    console.warn('[useGlobalRecorder] resumeFromStartedAt: invalid datetime', isoDatetime)
    return
  }
  const elapsedSec = Math.max(0, Math.floor((Date.now() - startMs) / 1000))
  setElapsed(elapsedSec)
  recorderStartEpoch = startMs
  console.warn('[useGlobalRecorder] 恢复 elapsed =', elapsedSec, '秒 (from', isoStr, ')')
}

/**
 * 2026-06-27 新增：设置下一次 chunk 的起始 index。
 * 用于刷新后从后端 last_chunk_index + 1 继续上传，避免覆盖已上传的 chunks。
 * **必须在 start() 之前调用**，否则 ondataavailable 第一次触发时 chunkIndex 已经从默认值 0 ++。
 * @param {number} startIndex - 期望的起始 index（通常是 last_chunk_index + 1）
 */
function setChunkStartIndex(startIndex) {
  const n = Math.max(0, Math.floor(Number(startIndex) || 0))
  // 2026-12-01 会议296: 禁止序号回退。
  // 现场日志: chunk 15 已在 meetingId 未就绪时被缓存, 随后恢复路径
  // 调 setChunkStartIndex(5) 把序号回退 → 重新上传 5..14 覆盖旧片,
  // 而 10..14 又因为某种时序没落盘 ⇒ MinIO 留下 0..9 + 15..809 的洞。
  // 恢复路径拿到的 last_chunk_index 是"服务端已收到"的最大值,
  // 本模块可能已经发出更大的号（存在 IDB/内存 buffer 里）, 此时必须取较大者。
  const next = Math.max(chunkIndex, n)
  if (next !== n) {
    console.warn('[useGlobalRecorder] 拒绝 chunk 起始 index 回退:', n, '当前已发出 =', chunkIndex)
  }
  chunkIndex = next
  console.warn('[useGlobalRecorder] 设置 chunk 起始 index =', chunkIndex)
}

/**
 * 2026-06-27 新增：获取当前 MediaRecorder 已发出的最大 chunk_index。
 * idle/stopped 时返回 0；recording 中返回 next index。
 * @returns {number}
 */
function getChunkStartIndex() {
  return chunkIndex
}

/**
 * 注册 chunk 回调（每次 ondataavailable 触发时调用）
 * 返回取消注册的函数
 * @param {(chunk: { index: number, blob: Blob, size: number }) => void} cb
 */
function onChunk(cb) {
  chunkCallbacks.push(cb)
  return () => {
    const idx = chunkCallbacks.indexOf(cb)
    if (idx >= 0) chunkCallbacks.splice(idx, 1)
  }
}

/**
 * 2026-10-08 P0-1: 设置 start() 时的兜底心跳 meetingId.
 *
 * 用法: 调用方拿到 meetingId 后, 调 setCurrentMeetingId(id), 然后 await startGlobalRecorder()。
 * start() 成功后内部 ensureHeartbeat(id), 防止调用方忘记显式调 ensureHeartbeat。
 *
 * 配套钩子: 真正的强保证仍由 AudioRecorder.watch(meetingIdRef) + MeetingRoomView.onMounted 提供。
 *
 * 注意: stop()/reset() **不**自动清 pendingMeetingIdForHeartbeat —— 因为 stop 后立即 start 新会话
 * 是常见路径 (开发调试), 而不会触发心跳泄漏; 调用方新会话前 set 即可。
 *
 * @param {number|null|undefined} id
 */
function setCurrentMeetingId(id) {
  pendingMeetingIdForHeartbeat = id ? Number(id) : null
}

/** 当前麦克风 MediaStream（实时字幕需要与 MediaRecorder 共用同一路音频） */
function getMediaStream() {
  return mediaStream
}

/** 获取已录制的 blob（仅 stopped 后可用） */
function getAudioBlob() {
  if (audioChunks.length === 0) return null
  return new Blob(audioChunks, { type: 'audio/webm' })
}

export function useGlobalRecorder() {
  return {
    // 只读状态
    state: readonly(state),
    elapsed: readonly(elapsed),
    barHeights: readonly(barHeights),
    isPaused: readonly(isPaused),
    // 方法
    start,
    pause,
    resumePaused,
    stop,
    reset,
    isActive,
    getAudioBlob,
    getMediaStream,
    // 阶段 1 新增：chunk 回调钩子
    onChunk,
    // 2026-06-27 新增：刷新后接续录音支持
    setElapsed,
    resumeFromStartedAt,
    setChunkStartIndex,
    getChunkStartIndex,
    // 2026-10-08 P0-1 新增：start() 时兜底心跳 meetingId
    setCurrentMeetingId,
    // 2026-11-16 恢复加固：当前录音会话 ID
    getCurrentSessionId,
  }
}
