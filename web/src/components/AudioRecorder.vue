<template>
  <div class="audio-recorder">
    <!-- 状态：idle — 待录音 -->
    <div v-if="state === 'idle'" class="recorder-idle">
      <div class="recorder-icon">🎙️</div>
      <button class="btn-start" @click="handleStart">{{ isActive() ? '返回录音' : '开始听会' }}</button>
      <p v-if="isActive()" class="recorder-hint resume-hint">录音在后台持续进行中</p>
      <p v-else class="recorder-hint">点击后即开始录音，无需填写任何信息</p>
    </div>

    <!-- 状态：recording — 录音中 -->
    <div v-else-if="state === 'recording' || state === 'paused'" class="recorder-active">
      <div class="recorder-status">
        <span class="rec-dot" :class="{ paused: state === 'paused' }" />
        {{ state === 'paused' ? '已暂停' : '录音中' }}
      </div>
      <div class="recorder-timer">{{ formattedTime }}</div>

      <!-- 音量指示器 -->
      <div class="volume-bars">
        <div v-for="(h, i) in barHeights" :key="i" class="vol-bar" :style="{ height: h + 'px' }" />
      </div>

      <!-- 实时字幕（线上 ASR，仅展示，不写数据库） -->
      <div v-if="LIVE_CAPTION_ENABLED && (liveLines.length || liveRunning)" class="live-transcript" role="status" aria-live="polite">
        <div class="live-transcript-label">实时字幕</div>
        <div v-if="liveLines.length" ref="liveTranscriptEl" class="live-transcript-lines">
          <div v-for="(line, idx) in liveLines" :key="`${idx}-${line.slice(0, 8)}`" class="live-transcript-line">
            {{ line }}
          </div>
        </div>
        <div v-else class="live-transcript-wait">连接线上识别…</div>
      </div>

      <div class="recorder-controls">
        <button v-if="state === 'recording'" class="btn-pause" @click="handlePause">⏸ 暂停</button>
        <button v-else class="btn-resume" @click="handleResume">▶ 继续</button>
        <button class="btn-stop" @click="confirmStop">⏹ 结束听会</button>
      </div>
    </div>

    <!-- 状态：stopped — 已进入后台处理，不再显示前端回放/等待 -->
    <div v-else-if="state === 'stopped'" class="recorder-stopped">
      <div class="recorder-done">会议已进入后续处理</div>
      <div class="recorder-duration">可以关闭此页面</div>
      <p class="recorder-hint">录音已安全保存，转写与纪要在后台继续生成。</p>
    </div>
  </div>
</template>

<script setup>
import { ref, computed, onMounted, onUnmounted, nextTick, watch } from 'vue'
import axios from 'axios'
import { ElMessage, ElMessageBox } from 'element-plus'
import { useGlobalRecorder, getCurrentSessionId } from '@/composables/useGlobalRecorder'
import { useRecordingState } from '@/composables/useRecordingState'
import { useChunkedRecorder } from '@/composables/useChunkedRecorder'
import { useLiveTranscription } from '@/composables/useLiveTranscription'
import {
  ensureHeartbeat,
  setHeartbeatPhase,
  stopHeartbeat as stopModuleHeartbeat,
  beat as beatModule,
} from '@/composables/useRecordingHeartbeat'

const props = defineProps({
  meetingId: { type: Number, default: null },
  meetingTitle: { type: String, default: '' },
  // 2026-11-23: 可等待的建会回调。父组件必须先确保服务端会议存在，
  // 子组件才会启动 MediaRecorder，避免「波形在动但 meetingId=null」。
  prepareRecording: { type: Function, default: null },
})

const emit = defineEmits(['recording-start', 'recording-stop', 'recording-start-failed', 'audio-ready'])

const {
  state, elapsed, barHeights, isPaused,
  start, pause, resumePaused, stop, reset, isActive, getAudioBlob,
} = useGlobalRecorder()

const { stopRecording: clearRecordingIndicator } = useRecordingState()
// 2026-11-30: 实时字幕临时关闭，代码保留。恢复时改回 true 即可。
const LIVE_CAPTION_ENABLED = false
const {
  lines: liveLines,
  running: liveRunning,
  start: startLiveTranscription,
  stop: stopLiveTranscription,
} = useLiveTranscription()
const liveTranscriptEl = ref(null)

// 边录边传 chunked recorder（v2: lazy meetingId, meetingId 迟到不丢 chunks）
// 修复 (2026-07-02): 之前 props.meetingId 在 setup() 时可能为 null,
// 1s 内 ondataavailable 触发 chunks 全部丢失 (永远不调用 useChunkedRecorder).
// 改成传 ref, useChunkedRecorder 内部 watch meetingId 变化时 flush 缓存.
const meetingIdRef = ref(props.meetingId)
watch(() => props.meetingId, (mid) => {
  meetingIdRef.value = mid
}, { immediate: true })

// P1-5 fix (2026-07-08): meetingTitle 也走 ref 模式, 否则 useChunkedRecorder
// setup() 时只能读到 props.meetingTitle 初始值 ("开始听会" / ""), 后续父组件
// pageTitle 变化 (meetingId 到位后变成 "正在录音 #N") 不会更新 IDB meta.title.
// 改成传 titleRef, useChunkedRecorder 内部 watch 变化时实时 patch meta.title.
const titleRef = ref(props.meetingTitle)
watch(() => props.meetingTitle, (t) => {
  titleRef.value = t
}, { immediate: true })

// 录音中启动线上实时字幕；暂停/结束即停止（字幕仅展示，不参与正式转录）。
// 注意：useGlobalRecorder.start() 会先把 state 置为 recording，再 await getUserMedia，
// 所以 watch 首次触发时 getMediaStream() 仍可能是 null。这里短暂重试到 stream 就绪。
let liveStartAttempts = 0
let liveRetryTimer = null

function stopLiveRetry() {
  if (liveRetryTimer) {
    clearTimeout(liveRetryTimer)
    liveRetryTimer = null
  }
}

function scheduleLiveStart(mid) {
  stopLiveRetry()
  liveStartAttempts = 0
  const target = Number(mid)
  const tryStart = async () => {
    liveRetryTimer = null
    if (state.value !== 'recording' || Number(meetingIdRef.value) !== target) return
    const ok = await startLiveTranscription(target)
    if (!ok && liveStartAttempts < 20) {
      liveStartAttempts += 1
      liveRetryTimer = setTimeout(tryStart, 250)
    }
  }
  void tryStart()
}

watch([meetingIdRef, state], ([mid, st]) => {
  if (!LIVE_CAPTION_ENABLED) {
    stopLiveRetry()
    stopLiveTranscription()
    return
  }
  if (mid && st === 'recording') {
    scheduleLiveStart(mid)
  } else {
    stopLiveRetry()
    stopLiveTranscription()
  }
}, { immediate: true })

watch(() => liveLines.value.length, async () => {
  await nextTick()
  if (liveTranscriptEl.value) {
    liveTranscriptEl.value.scrollTop = liveTranscriptEl.value.scrollHeight
  }
})

onUnmounted(() => {
  stopLiveRetry()
  stopLiveTranscription()
})

const chunkedRecorder = useChunkedRecorder(meetingIdRef, { titleRef })
const uploadedCount = computed(() => chunkedRecorder.uploadedCount.value)
const pendingCount = computed(() => chunkedRecorder.pendingCount.value)
const totalChunks = computed(() => chunkedRecorder.totalChunks.value)

// 回放状态（组件局部）
const isPlaying = ref(false)
const currentPlayTime = ref(0)
let audioElement = null
let waveformData = null
const waveformCanvas = ref(null)
const stoppedDuration = ref(0) // stop 后记住时长

const formattedTime = computed(() => formatTime(stoppedDuration.value || elapsed.value))

function formatTime(seconds) {
  const s = Math.floor(seconds)
  const h = Math.floor(s / 3600)
  const m = Math.floor((s % 3600) / 60)
  const sec = s % 60
  return `${String(h).padStart(2, '0')}:${String(m).padStart(2, '0')}:${String(sec).padStart(2, '0')}`
}

// ===== 录音心跳（2026-09-15 P0, 2026-10-08 P0-1 升级为模块级单例）=====
// 后端 orphan_meeting_cleanup 每 10 分钟扫一次"录音超 30min 未 stop"的会议并标 error。
// 事故链：
//   - 2026-09-14 会议 250（杜同贺 / iPhone）：09-15 修复加了心跳，但 60s interval 在 #207 完整流程下有效
//   - 2026-10-08 会议 255（user 58 / iOS 18.7 Safari）：发现 09-15 心跳绑 UI 组件，恢复路径
//     （从其他页面跳回 /meetings/room）直接调 useGlobalRecorder().start()，**绕过**
//     AudioRecorder.handleStart() → 心跳从未启动 → 38min 录音全程 0 心跳 → orphan 误判 error
//   - 修复：心跳从组件局部提升为模块级单例（web/src/composables/useRecordingHeartbeat.js），
//     与 useGlobalRecorder 同寿命，**不**绑 UI 组件生命周期。
//
// 调用约定（任务书「重要陷阱 1」）：
//   - 组件 unmount **不**调用 stopModuleHeartbeat —— 模块级心跳应与录音会话同寿
//   - 只有 stop-recording / cancel-recording / merge 完成（doStop / handleCancel）才停
//   - onMounted 内补一次 ensureHeartbeat（堵死 A-6 缺口：组件重建后无心跳）

let iOS5sWarned = false  // P1-1: iOS 5s 无分片提示只弹一次
let iOS5sWarnTimer = null

function beatHeartbeat() {
  // 旧组件局部入口保留 — 现在转发到模块级 beat，确保旧路径不破
  beatModule()
}

// 启动模块级心跳（启动一次 beat + 60s interval）
// 重复调幂等 —— ensureHeartbeat 内部有 currentMeetingId !== meetingId 守卫
// 2026-11-16: 必须带 sessionId + phase，否则后端无法把心跳关联到当前录音会话。
function startHeartbeat() {
  ensureHeartbeat(meetingIdRef.value, {
    sessionId: getCurrentSessionId(),
    phase: 'recording',
  })
}

// 停止模块级心跳（**仅**录音真正结束时调用，组件卸载不调）
function stopHeartbeat() {
  stopModuleHeartbeat()
  if (iOS5sWarnTimer) {
    clearTimeout(iOS5sWarnTimer)
    iOS5sWarnTimer = null
  }
}

// meetingId 是父组件异步创建的，到位后立刻补一次心跳（不等下一个 60s 周期）
// 2026-10-08 修复：原来 `if (mid && isActive()) beatHeartbeat()`，
// 但恢复路径时序让 isActive() 在 meetingId 变化时恒为 false → 这条 watch 永远不发
// 新方案：无条件 ensureHeartbeat —— 让模块级守护接管 A-6 缺口
watch(meetingIdRef, (mid) => {
  // 组件 watch 可能早于 useGlobalRecorder.start()；勿显式传空 sessionId，
  // 让模块级单例保留 start 建立的会话 ID（ensureHeartbeat 内部已做保护）。
  if (mid) {
    ensureHeartbeat(mid, { sessionId: getCurrentSessionId(), phase: 'recording' })
  }
})

// 注意：onUnmounted **不**调 stopHeartbeat（模块级心跳应继续跑）。
// 录音真正结束由 doStop / handleCancel 主动 stopHeartbeat。

// ===== 初始化 =====

onMounted(() => {
  // 如果录音已停止或胶囊已消失（无会议ID），重置为 idle
  // 如果录音正在进行中且胶囊仍在（用户从其他页面返回），保持当前状态
  // 2026-11-23: stale sessionStorage meeting id must not revive recording UI.
  if (state.value === 'stopped' || !isActive()) {
    reset()
  }
  // 2026-10-08 P0-1 修复 A-6: 组件重建 / 恢复时若无心跳, 立即补一次
  // —— 之前 onMounted 从不调 startHeartbeat, 导致组件重建路径心跳永久丢失
  if (isActive() && meetingIdRef.value) {
    ensureHeartbeat(meetingIdRef.value, {
      sessionId: getCurrentSessionId(),
      phase: 'recording',
    })
  }
})

// ===== 操作 =====

/**
 * P1-1 (2026-10-08): 检测是否为 iOS Safari（UA 含 iPhone + Safari 且不包含 Chrome/CriOS/FxiOS）
 * —— 这是 iOS Safari 不遵守 MediaRecorder.start(timeslice) 的精确判定条件。
 */
function isIOSSafari() {
  if (typeof navigator === 'undefined') return false
  const ua = navigator.userAgent || ''
  const isIOS = /iPhone/.test(ua) || (/iPad/.test(ua) && !/Android/.test(ua))
  const isAppleWebKit = /Safari/.test(ua)
  // 排除 Chrome/Firefox/Edge 等在 iOS 上的外壳
  const isNotChromeShell = !/CriOS|Chrome|FxiOS|EdgiOS|OPiOS/.test(ua)
  return isIOS && isAppleWebKit && isNotChromeShell
}

async function handleStart() {
  let sessionPrepared = false
  try {
    // 2026-11-23 深层竞态修复：先 await 父组件建会/校验，成功后才开 MediaRecorder。
    // emit 是同步派发，不能等待 async 父处理，因此必须用可等待 prop。
    if (typeof props.prepareRecording === 'function') {
      const prepared = await props.prepareRecording()
      if (prepared?.meetingId) meetingIdRef.value = prepared.meetingId
    } else {
      // 兼容旧调用点：没有 prepareRecording 时保留原事件语义。
      emit('recording-start')
    }
    sessionPrepared = true
    await start()
    startHeartbeat()

    // P1-1 (2026-10-08): iOS Safari 5s 内若 totalChunks 仍为 0, 提示用户产品限制.
    // 不打断录音, 仅 ElMessage 弹一次. 任务书「重要陷阱 4」: UA 含 iPhone+Safari 且不含
    // Chrome/CriOS/FxiOS 才算 iOS Safari.
    if (!iOS5sWarned && isIOSSafari()) {
      iOS5sWarned = true
      // clear 旧 timer 防止 handleStart 重复调时叠加
      if (iOS5sWarnTimer) clearTimeout(iOS5sWarnTimer)
      iOS5sWarnTimer = setTimeout(() => {
        // 5s 后若实时分片数仍为 0（典型 iOS Safari 行为：timeslice 不触发 ondataavailable）
        // 则提醒用户产品限制, 引导手机自带录音器补录.
        if (totalChunks.value === 0) {
          ElMessage({
            message: '⚠️ 检测到您使用的是 iOS Safari，网页录音在切换到后台时会被系统挂起，'
              + '可能导致录音中断或丢失。强烈建议同时开启手机自带「语音备忘录」录音，'
              + '结束后可在会议详情页上传补充。',
            type: 'warning',
            duration: 12000,
            showClose: true,
          })
        }
      }, 5000)
    }
  } catch (err) {
    // 2026-07-16 修复 (#207 完整流程): 精细化错误处理 + catch 块完整 rollback
    //   1. 按 DOMException error name 分类给用户精确引导
    //   2. 已创建的会议: 调 cancel-recording 把 status=recording → error
    //   3. 已设置的 meetingIdRef: 清空 (防 store 残留导致 ghost 录音)
    //   4. 已开启的录音状态指示器: 清空
    console.error('[AudioRecorder] 录音启动失败:', err)
    const errorName = err?.name || ''
    let userHint = ''
    if (errorName === 'NotAllowedError' || errorName === 'PermissionDeniedError') {
      userHint = '麦克风权限被拒绝, 请在浏览器设置中允许麦克风访问。'
    } else if (errorName === 'NotFoundError') {
      userHint = '未检测到麦克风设备, 请检查硬件连接。'
    } else if (errorName === 'NotReadableError') {
      userHint = '麦克风被其他程序占用, 请关闭后重试。'
    } else if (errorName === 'NotSupportedError' || errorName === 'TypeError') {
      userHint = '当前浏览器不支持录音, 请使用 Chrome / Edge / Safari 14+ 浏览器。'
    } else if (errorName === 'SecurityError') {
      userHint = '当前页面不安全, 请使用 HTTPS 或 localhost 访问。'
    } else if (errorName === 'AbortError') {
      userHint = '录音启动被中断, 请重试。'
    } else {
      // getUserMedia timeout / 其他自定义错误
      userHint = (err?.message || err) || '未知错误'
    }

    if (meetingIdRef.value) {
      try {
        await axios.post(`/api/v1/meetings/${meetingIdRef.value}/cancel-recording`)
        console.warn('[AudioRecorder] 已 cancel meeting', meetingIdRef.value)
      } catch (cancelErr) {
        console.error('[AudioRecorder] cancel-recording 失败:', cancelErr)
      }
      meetingIdRef.value = null
    }
    clearRecordingIndicator()
    // 启动失败时没有 audio-ready/finalize 父回调，必须自己停掉模块级心跳
    stopHeartbeat()
    if (sessionPrepared) emit('recording-start-failed')
    ElMessage.error('录音启动失败: ' + userHint)
  }
}

function handlePause() {
  pause()
}

function handleResume() {
  resumePaused()
}

function confirmStop() {
  ElMessageBox.confirm('确定结束听会？', '确认', {
    confirmButtonText: '确定',
    cancelButtonText: '取消',
    type: 'warning',
  }).then(() => {
    doStop()
  }).catch(() => {})
}

async function doStop() {
  stoppedDuration.value = elapsed.value
  // 收尾上传仍需防孤儿清理：切到 finalizing 但不停止心跳。
  // 真正的 stopHeartbeat 由父组件 finalize 成功/失败后调用（见 onFinalizeComplete）。
  setHeartbeatPhase('finalizing')

  // 2026-12-03 会议 307 修复：长会议收尾链不能被本地 await 阻塞。
  // 原实现串行 await stop()（组装整段 blob）+ await chunkedRecorder.stop()（排空分片队列），
  // 2h/110MB/6677 分片时这两步要十几秒；用户点结束后页面一卸载，
  // emit('audio-ready') 从未执行 ⇒ 服务端分片全部完整却无人触发
  // merge-chunks(auto_stop=true)/stop-recording，会议卡 recording。
  // 现场证据：307 心跳 11:04:08 进入 finalizing、分片传到 11:04:17、
  // 11:04:19 pagehide —— 但零 merge/stop 请求。
  // 修法：只要有实时分片（音频已在服务端 MinIO），立即 emit audio-ready 让父组件
  // 走 finalize（它内部查 upload-status + 等分片收敛），本地 blob 组装与队列清理
  // 转后台，不阻塞收尾链。
  const hasLiveChunks = (chunkedRecorder.totalChunks?.value || 0) > 0

  if (hasLiveChunks) {
    // 同步触发 MediaRecorder.stop() 停止产生新分片；不 await onstop 回调
    stop().then(() => chunkedRecorder.stop()).catch((err) =>
      console.warn('[AudioRecorder] 后台清理失败:', err)
    )
    emit('recording-stop')
    clearRecordingIndicator()
    // 空 blob 占位：finalizeMeetingAudioUpload 见 blob.size===0 会强制查服务端
    // upload-status，分片完整即走 merge-chunks(auto_stop=true)。
    emit('audio-ready', new Blob([], { type: 'audio/webm' }))
    nextTick(() => generateWaveform())
    return
  }

  // 无实时分片（iOS Safari 一次性录制）：必须等 onstop 给完整 blob
  let blob = await stop()
  // 2026-12-03 会议 303 根因修复：
  // 页面刷新/跳转恢复后 MediaRecorder 可能已 inactive，useGlobalRecorder.stop()
  // 直接 resolve(null)；而实时分片此时往往已完整落库 MinIO。原实现 blob 为 null
  // 就只调 stopHeartbeat() 静默放弃 —— 父组件的 finalize → merge-chunks
  // (auto_stop=true) → stop-recording 整条收尾链从不执行，会议永久卡 recording。
  // 现场证据：303 的 6/6 分片 08:07:31 全部 200，08:08:21 胶囊消失（doStop
  // 执行到 clearRecordingIndicator），但之后零 merge/stop 请求。
  // 修法：优先取内存里残留的 audioChunks，仍无则用空 blob 占位让父组件走 finalize。
  // finalizeMeetingAudioUpload 按服务端分片状态决策：分片完整时直接 merge，
  // 根本不读 blob；分片不完整时空 blob 会在切片分支抛明确错误（用户可见），
  // 也远好过静默卡死。
  if (!blob) blob = getAudioBlob()
  if (!blob && meetingIdRef.value) {
    console.warn('[AudioRecorder] stop() 无 blob（录音会话已 inactive），'
      + '用空 blob 触发服务端分片收尾; meetingId=', meetingIdRef.value)
    blob = new Blob([], { type: 'audio/webm' })
  }
  await chunkedRecorder.stop()
  emit('recording-stop')
  clearRecordingIndicator()
  if (blob) {
    emit('audio-ready', blob)
  } else {
    stopHeartbeat()
  }
  nextTick(() => generateWaveform())
}

// ===== 波形渲染 =====

async function generateWaveform() {
  const blob = getAudioBlob()
  if (!blob || !waveformCanvas.value) return

  const decodeContext = new AudioContext()

  const canvas = waveformCanvas.value
  const ctx = canvas.getContext('2d')
  const width = canvas.offsetWidth * 2
  const height = canvas.offsetHeight * 2
  canvas.width = width
  canvas.height = height

  const arrayBuffer = await blob.arrayBuffer()
  const decoded = await decodeContext.decodeAudioData(arrayBuffer)
  const channelData = decoded.getChannelData(0)

  const step = Math.floor(channelData.length / width)
  waveformData = []
  for (let i = 0; i < width; i++) {
    let min = 1, max = -1
    for (let j = i * step; j < (i + 1) * step && j < channelData.length; j++) {
      if (channelData[j] < min) min = channelData[j]
      if (channelData[j] > max) max = channelData[j]
    }
    waveformData.push({ min, max })
  }

  ctx.fillStyle = '#f5f5f5'
  ctx.fillRect(0, 0, width, height)

  ctx.fillStyle = 'var(--color-primary)'
  const mid = height / 2
  for (let i = 0; i < waveformData.length; i++) {
    const { min, max } = waveformData[i]
    const yMin = mid + min * mid
    const yMax = mid + max * mid
    ctx.fillRect(i, yMin, 1, yMax - yMin || 1)
  }

  decodeContext.close()
}

function seekWaveform(e) {
  if (!audioElement || !waveformData) return
  const rect = e.target.getBoundingClientRect()
  const ratio = (e.clientX - rect.left) / rect.width
  audioElement.currentTime = ratio * audioElement.duration
  currentPlayTime.value = audioElement.currentTime
}

// ===== 播放 =====

function togglePlayback() {
  if (!audioElement) {
    const blob = getAudioBlob()
    if (!blob) return
    audioElement = new Audio(URL.createObjectURL(blob))
    audioElement.ontimeupdate = () => {
      currentPlayTime.value = audioElement.currentTime
    }
    audioElement.onended = () => {
      isPlaying.value = false
      currentPlayTime.value = 0
    }
  }

  if (isPlaying.value) {
    audioElement.pause()
    isPlaying.value = false
  } else {
    audioElement.play()
    isPlaying.value = true
  }
}

// ===== 暴露方法 =====

defineExpose({
  getAudioBlob,
  getDuration: () => elapsed.value,
  /**
   * 2026-09-15 P0: 把"实时分片"的落库情况暴露给父组件。
   * 父组件在停止后用它判断该走 merge-chunks（实时分片完整）
   * 还是走字节切片重传（iOS Safari 从不触发 timeslice，分片数恒为 0）。
   * @returns {{uploadedCount:number,totalChunks:number,pendingCount:number}}
   */
  getLiveUploadStats: () => ({
    uploadedCount: uploadedCount.value,
    totalChunks: totalChunks.value,
    pendingCount: pendingCount.value,
  }),
  // 318: 供 finalize 的 merge 400 兜底做缺口对齐
  reconcileFromServer: (mid) => chunkedRecorder.reconcileFromServer(mid),
})
</script>

<style scoped>
.audio-recorder {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  min-height: 400px;
  padding: 40px 20px;
}

/* idle */
.recorder-idle { text-align: center; }
.recorder-icon { font-size: 64px; margin-bottom: 20px; }
.btn-start {
  padding: 16px 48px; font-size: 18px; font-weight: 700;
  background: linear-gradient(135deg, var(--color-primary), var(--color-primary-light)); color: var(--el-color-white);
  border: none; border-radius: 32px; cursor: pointer;
  transition: var(--transition-all-normal);
}
.btn-start:hover { transform: scale(1.05); box-shadow: 0 6px 20px rgba(var(--color-primary-rgb), 0.4); }
.recorder-hint { color: var(--color-text-secondary); font-size: 13px; margin-top: 12px; }
.resume-hint { color: var(--color-primary); font-weight: 600; font-size: 14px; background: rgba(var(--color-primary-rgb), 0.08); padding: 8px 16px; border-radius: 8px; }

/* recording */
.recorder-active { text-align: center; }
.recorder-status { font-size: 16px; font-weight: 600; color: var(--color-text-primary); display: flex; align-items: center; gap: 8px; justify-content: center; }
.rec-dot { width: 10px; height: 10px; border-radius: 50%; background: var(--color-danger); animation: pulse 1.5s infinite; }
.rec-dot.paused { animation: none; background: var(--color-warning); }
.recorder-timer { font-size: 48px; font-weight: 300; font-family: 'SF Mono', 'Cascadia Code', monospace; color: var(--color-text-primary); margin: 20px 0; }
.volume-bars { display: flex; gap: 6px; align-items: flex-end; justify-content: center; height: 44px; margin: 16px 0; }
.vol-bar { width: 8px; background: var(--gradient-welcome-hero); border-radius: 4px; transition: height 0.1s; }
.recorder-controls { display: flex; gap: 16px; margin-top: 24px; }
.btn-pause, .btn-resume, .btn-stop {
  padding: 10px 28px; font-size: 15px; font-weight: 600;
  border: none; border-radius: 24px; cursor: pointer; transition: var(--transition-all-normal);
}
.btn-pause, .btn-resume { background: var(--color-border-light); color: var(--color-text-primary); }
.btn-pause:hover, .btn-resume:hover { background: var(--color-border-light); }
.btn-stop { background: var(--color-danger); color: var(--el-color-white); }
.btn-stop:hover { background: var(--color-danger); }

/* live transcript */
.live-transcript {
  width: 100%;
  max-width: 560px;
  margin-top: 18px;
  padding: 10px 14px;
  text-align: left;
  background: var(--color-bg-card, #fff);
  border: 1px solid var(--color-border-light, #eee);
  border-radius: 10px;
  color: var(--color-text-secondary, #666);
  font-size: 13px;
  line-height: 1.6;
}
.live-transcript-label {
  margin-bottom: 6px;
  font-size: 11px;
  font-weight: 600;
  letter-spacing: 0.08em;
  color: var(--color-primary);
}
.live-transcript-lines {
  display: flex;
  flex-direction: column;
  gap: 6px;
  max-height: 96px;
  overflow-y: auto;
  padding-right: 4px;
  scroll-behavior: smooth;
}
.live-transcript-line {
  padding-bottom: 6px;
  border-bottom: 1px dashed var(--color-border-light, #eee);
  white-space: pre-wrap;
  /* overflow-wrap: anywhere 等价且不废弃；break-word 已废弃（stylelint 规则） */
  overflow-wrap: anywhere;
}
.live-transcript-line:last-child {
  border-bottom: none;
  padding-bottom: 0;
  color: var(--color-text-primary, #2d2d2d);
}
.live-transcript-wait { color: var(--color-text-secondary, #999); }

/* stopped */
.recorder-stopped { text-align: center; width: 100%; max-width: 600px; }
.recorder-done { font-size: 20px; font-weight: 700; color: var(--color-text-primary); }
.recorder-duration { font-size: 14px; color: var(--color-text-secondary); margin: 4px 0 20px; }
.waveform-canvas {
  width: 100%; height: 80px; border-radius: 8px; cursor: pointer;
  border: 1px solid #eee;
}
.playback-controls { display: flex; align-items: center; gap: 12px; justify-content: center; margin-top: 12px; }
.btn-play {
  width: 40px; height: 40px; border-radius: 50%; border: none;
  background: linear-gradient(135deg, var(--color-primary), var(--color-primary-light)); color: var(--el-color-white);
  font-size: 16px; cursor: pointer;
}
.playback-time { font-size: 13px; color: var(--color-text-regular); font-family: 'SF Mono', 'Cascadia Code', monospace; }
</style>
