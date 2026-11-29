<template>
  <div class="meeting-room">
    <!-- 顶部栏 -->
    <header class="room-header glass glass-lg">
      <span class="room-title">{{ pageTitle }}</span>
    </header>

    <!-- 主内容 -->
    <main class="room-main">
      <AudioRecorder
        ref="recorderRef"
        :prepare-recording="prepareRecording"
        @recording-start-failed="onRecordingStartFailed"
        @recording-stop="onRecordingStop"
        @audio-ready="onAudioReady"
      />
    </main>

  </div>
</template>

<script setup>
import { ref, computed } from 'vue'
import { ElMessage } from 'element-plus'
import axios from 'axios'
import AudioRecorder from '@/components/AudioRecorder.vue'
import { useRecordingState } from '@/composables/useRecordingState'
import { useMeetingRecordingStart } from '@/composables/useMeetingRecordingStart'
import { markMeetingFinalizing, clearMeetingFinalizing } from '@/composables/useMeetingFinalizeState'

const props = defineProps({
  meetingId: { type: Number, default: null },
  meetingTitle: { type: String, default: '' },
})

const emit = defineEmits(['call-ended'])

const { startRecording, stopRecording } = useRecordingState()

const recorderRef = ref(null)
const meetingId = ref(props.meetingId)
// 2026-11-29: 依赖 meetingId 的 ref 已声明之后再调用，否则 TDZ ReferenceError
const { prepareRecording, onRecordingStartFailed: onRecordingStartFailedHelper } = useMeetingRecordingStart(meetingId)

const pageTitle = computed(() => {
  if (meetingId.value) return `正在听会（ID ${meetingId.value}）`
  return '开始听会'
})

function onRecordingStartFailed() {
  // MediaRecorder 启动失败：清掉刚创建的会议 ID 和右下角胶囊，避免假录音态。
  onRecordingStartFailedHelper()
}

function onRecordingStop() {
  // AudioRecorder 内部处理
}

async function onAudioReady(blob) {
  if (!meetingId.value) return
  const mid = meetingId.value
  markMeetingFinalizing(mid)

  // 2026-11-29: 结束听会立即进入后台处理，不再显示前端等待弹窗。
  stopRecording()
  ElMessage.success('会议已进入后续处理')
  emit('call-ended', mid)

  try {
    const fd = new FormData()
    fd.append('file', blob, `recording_${mid}.webm`)
    await axios.post(`/api/v1/meetings/${mid}/upload-audio`, fd)
    await axios.post(`/api/v1/meetings/${mid}/stop-recording`)
  } catch (err) {
    ElMessage.error('上传失败: ' + (err.response?.data?.detail || err.message))
  } finally {
    clearMeetingFinalizing(mid)
  }
}
</script>

<style scoped>
/* v77: dark mode 背景跟随主题 (3 处硬编码浅色→token) */
.meeting-room {
  display: flex; flex-direction: column;
  height: 100%; min-height: 400px;
  background: var(--color-bg-card);
  border-radius: var(--radius-lg, 12px); overflow: hidden;
}
.room-header {
  display: flex; align-items: center; justify-content: center;
  padding: 12px 20px; border-bottom: 1px solid var(--color-border-base);
}
.room-title { font-size: 15px; font-weight: 600; color: var(--color-text-primary); }
.room-main { flex: 1; display: flex; align-items: center; justify-content: center; background: var(--color-bg-page); }
</style>
