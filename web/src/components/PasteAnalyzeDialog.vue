<!--
  PasteAnalyzeDialog —— 导入会议录音（2026-12-06 重写）

  用户要求：「粘贴转录」不需要手动选项；直接把会议音频拖进去，后面的流程全部自动化，
  不需要有人去选「谁在说话、说话的人是谁」。

  因此本组件**不再粘贴转录文本**，也不再有任何手动项（参会人选择 / 说话人映射 /
  跳过映射）。它现在只做一件事，且全自动：

      拖入音频 → 建会（标题取文件名）→ 上传录音 → 触发整条处理流水线

  没有任何人工改写识别结果的入口。
-->
<template>
  <el-dialog
    v-model="visible"
    title="导入会议录音"
    :width="isMobile ? '95vw' : '520px'"
    :close-on-click-modal="!busy"
    :close-on-press-escape="!busy"
    :show-close="!busy"
  >
    <div
      class="drop"
      :class="{ 'drop--over': over, 'drop--busy': busy }"
      role="button"
      tabindex="0"
      :aria-disabled="busy"
      aria-label="拖入会议音频，或点击选择文件"
      @click="pick"
      @keydown.enter.prevent="pick"
      @keydown.space.prevent="pick"
      @dragover.prevent="over = true"
      @dragleave.prevent="over = false"
      @drop.prevent="onDrop"
    >
      <input
        ref="fileInput"
        class="drop__input"
        type="file"
        accept="audio/*,.m4a,.mp3,.wav,.webm,.ogg,.flac,.aac"
        @change="onPick"
      />
      <p class="drop__title">
        {{ busy ? stage : file ? file.name : '把会议音频拖到这里' }}
      </p>
      <p class="drop__hint">
        {{
          busy
            ? '请不要关闭'
            : file
              ? `已选 ${fmtSize(file.size)} · 再次点击可重选`
              : '或点击选择文件 · 导入后自动转写、识别说话人、生成纪要'
        }}
      </p>
    </div>

    <p v-if="error" class="err" role="alert">{{ error }}</p>

    <template #footer>
      <el-button :disabled="busy" @click="visible = false">取消</el-button>
      <el-button type="primary" :loading="busy" :disabled="!file" @click="start">
        导入并自动处理
      </el-button>
    </template>
  </el-dialog>
</template>

<script setup>
import { ref } from 'vue'
import axios from 'axios'
import { ElMessage } from 'element-plus'
import { useIsMobile } from '@/composables/useIsMobile'

const emit = defineEmits(['saved'])
const { isMobile } = useIsMobile()

const visible = ref(false)
const file = ref(null)
const busy = ref(false)
const over = ref(false)
const stage = ref('')
const error = ref('')
const fileInput = ref(null)

const open = () => {
  file.value = null
  error.value = ''
  stage.value = ''
  busy.value = false
  visible.value = true
}

function pick() {
  if (busy.value) return
  fileInput.value?.click()
}

function accept(f) {
  if (!f) return
  error.value = ''
  file.value = f
}

function onPick(e) {
  accept(e.target.files?.[0])
  e.target.value = ''
}

function onDrop(e) {
  over.value = false
  if (busy.value) return
  accept(e.dataTransfer?.files?.[0])
}

function fmtSize(n) {
  const b = Number(n) || 0
  if (b < 1024) return `${b} B`
  if (b < 1024 * 1024) return `${(b / 1024).toFixed(1)} KB`
  return `${(b / 1024 / 1024).toFixed(1)} MB`
}

async function start() {
  if (!file.value || busy.value) return
  busy.value = true
  error.value = ''
  try {
    const title = file.value.name.replace(/\.[^.]+$/, '') || '导入的会议'
    stage.value = '正在创建会议…'
    const created = await axios.post('/api/v1/meetings', { title })
    const id = created.data?.id ?? created.data?.data?.id
    if (!id) throw new Error('建会未返回会议 id')

    stage.value = '正在上传录音…'
    const fd = new FormData()
    fd.append('file', file.value)
    await axios.post(`/api/v1/meetings/${id}/upload-audio`, fd)

    stage.value = '正在启动处理…'
    await axios.post(`/api/v1/meetings/${id}/process`)

    ElMessage.success('已导入，正在自动处理')
    visible.value = false
    file.value = null
    emit('saved', id)
  } catch (e) {
    const detail = e?.response?.data?.error?.message || e?.response?.data?.detail || e.message
    error.value = `导入失败：${detail}`
  } finally {
    busy.value = false
    stage.value = ''
  }
}

defineExpose({ open })
</script>

<style scoped>
.drop {
  position: relative;
  display: grid;
  place-items: center;
  gap: var(--p-s2, 0.5rem);
  min-height: 11rem;
  padding: var(--p-s5, 1.5rem);
  border: 1px dashed var(--p-ink-3, #5f6875);
  border-radius: var(--p-radius, 2px);
  background: var(--p-paper-raised, #fbf9f3);
  text-align: center;
  cursor: pointer;
  transition: border-color 120ms ease, background-color 120ms ease;
}
.drop:hover,
.drop--over {
  border-color: var(--p-mblue, #174a9e);
  background: var(--p-mblue-wash, #dde7f6);
}
.drop:focus-visible {
  outline: 2px solid var(--p-mblue, #174a9e);
  outline-offset: 2px;
}
.drop--busy {
  cursor: progress;
  opacity: 0.75;
}
.drop__input {
  position: absolute;
  width: 1px;
  height: 1px;
  opacity: 0;
  pointer-events: none;
}
.drop__title {
  margin: 0;
  font-size: 1rem;
  font-weight: 600;
  color: var(--p-ink, #151e28);
  overflow-wrap: anywhere;
}
.drop__hint {
  margin: 0;
  font-size: 0.8125rem;
  color: var(--p-ink-3, #5f6875);
}
.err {
  margin: var(--p-s3, 0.75rem) 0 0;
  padding: var(--p-s2, 0.5rem) var(--p-s3, 0.75rem);
  border: 1px solid var(--p-loss, #a8261c);
  background: var(--p-loss-wash, #f3dfdc);
  color: var(--p-loss, #a8261c);
  font-size: 0.8125rem;
}
</style>
