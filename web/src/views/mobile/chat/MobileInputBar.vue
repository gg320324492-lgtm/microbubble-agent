<template>
  <footer
    class="mobile-input-bar glass glass-lg mg-glass-strong"
    :class="{ 'is-expanded': plusOpen || selectedImage || selectedFile }"
    :style="{ paddingBottom: inputPaddingBottom }"
  >
    <!-- 选中预览 -->
    <div v-if="selectedImage || selectedFile" class="attachment-preview">
      <span v-if="selectedImage" class="attachment-tag">
        <el-icon :size="14" class="attachment-icon"><Picture /></el-icon>
        {{ selectedImage.name }}
        <button type="button" @click="clearImage" aria-label="移除图片">✕</button>
      </span>
      <span v-if="selectedFile" class="attachment-tag">
        <el-icon :size="14" class="attachment-icon"><Paperclip /></el-icon>
        {{ selectedFile.name }}
        <button type="button" @click="clearFile" aria-label="移除文件">✕</button>
      </span>
    </div>

    <!-- + 号展开面板: 语音转文字 / 实时对话 / 图片 / 文件（单行 4 项, 展开在输入行上方） -->
    <Transition name="plus-panel">
      <div v-if="plusOpen" class="plus-panel" role="menu" aria-label="更多功能面板">
        <MobileVoiceInputButton
          class="plus-item"
          :text="modelValue"
          :disabled="isSending"
          :auto-send="false"
          label="语音转文字"
          aria-label="语音转文字（按住说话，松开转写填入输入框）"
          @update:text="$emit('update:modelValue', $event)"
          @transcribed="onTranscribed"
          @recording="onVoiceRecordingState"
          @send="onVoiceAutoSend"
        />
        <button
          id="mobile-input-live-voice"
          name="mobile-input-live-voice"
          type="button"
          class="plus-item plus-action"
          role="menuitem"
          aria-label="实时语音对话"
          :disabled="isSending"
          @click="onLiveVoice"
        >
          <el-icon :size="18"><Connection /></el-icon>
          <span>实时对话</span>
        </button>
        <button
          id="mobile-input-image"
          name="mobile-input-image"
          type="button"
          class="plus-item plus-action"
          role="menuitem"
          aria-label="上传图片"
          @click="onPick('image')"
        >
          <el-icon :size="18"><Picture /></el-icon>
          <span>图片</span>
        </button>
        <button
          id="mobile-input-file"
          name="mobile-input-file"
          type="button"
          class="plus-item plus-action"
          role="menuitem"
          aria-label="上传文件"
          @click="onPick('file')"
        >
          <el-icon :size="18"><Paperclip /></el-icon>
          <span>文件</span>
        </button>
      </div>
    </Transition>

    <div class="input-row">
      <!-- 2026-12-02 主指挥拍板: 输入栏简化为「+ 输入框 发送」。
           语音转文字 / 实时对话 / 图片 / 文件全部收进 + 号弹出面板 -->
      <button
        id="mobile-input-plus"
        name="mobile-input-plus"
        type="button"
        class="plus-btn"
        :class="{ 'is-open': plusOpen }"
        aria-label="更多功能（语音转文字 / 实时对话 / 图片 / 文件）"
        title="更多功能"
        :aria-expanded="plusOpen"
        @click="plusOpen = !plusOpen"
      >
        <el-icon :size="22"><Plus /></el-icon>
      </button>

      <textarea
        ref="textareaRef"
        :value="modelValue"
        :placeholder="placeholder"
        class="input-textarea"
        rows="1"
        :aria-label="'聊天输入框'"
        :title="'聊天输入框'"
        @input="onInput"
        @keydown="onKeydown"
        @focus="$emit('focus')"
      />

      <button
        v-if="isSending"
        id="mobile-input-stop"
        name="mobile-input-stop"
        type="button"
        class="stop-btn"
        aria-label="停止生成"
        title="停止生成"
        @click="$emit('stop')"
      >
        <el-icon :size="20"><VideoPause /></el-icon>
      </button>
      <button
        v-else-if="modelValue.trim() || selectedImage || selectedFile"
        id="mobile-input-send"
        name="mobile-input-send"
        type="button"
        class="send-btn"
        aria-label="发送"
        title="发送"
        @click="$emit('send')"
      >
        <el-icon :size="20"><Promotion /></el-icon>
      </button>
      <!-- 输入为空时显示占位圆钮（与 40px 发送钮同位，避免行高跳变） -->
      <span v-else class="send-placeholder" aria-hidden="true" />
    </div>
  </footer>
</template>

<script setup>
/**
 * MobileInputBar.vue — 移动端输入栏（贴底 + 键盘自适应）
 *
 * 2026-12-02 第二轮（主指挥截图反馈拍板）:
 * - 输入栏简化为「+ 号 + 输入框 + 发送」单行
 * - 语音转文字 / 实时对话 / 图片 / 文件收进 + 号弹出面板（单行 4 项）
 * - 原 voice-row 双胶囊行删除（气泡重叠 + 视觉拥挤的根源）
 *
 * 历史方案 A（同日首轮）: 双语音按钮行 + 图片/文件直排 —— 已被本轮替代
 */

import { ref, watch } from 'vue'
import { Picture, Paperclip, Promotion, VideoPause, Plus, Connection } from '@element-plus/icons-vue'
import MobileVoiceInputButton from '@/components/mobile/MobileVoiceInputButton.vue'

const props = defineProps({
  modelValue: { type: String, default: '' },
  placeholder: { type: String, default: '问问小气…' },
  selectedImage: { type: Object, default: null },
  selectedFile: { type: Object, default: null },
  inputPaddingBottom: { type: String, default: 'var(--sab, 0px)' },
  // 2026-06-14 方案 C Stage 5 收尾：流式中显示 ⏹ 停止按钮
  isSending: { type: Boolean, default: false },
})

const emit = defineEmits([
  'update:modelValue',
  'send',
  'stop',  // 2026-06-14 方案 C Stage 5 收尾
  'image',
  'file',
  // 2026-07-24 W68 路线 G-1: 语音输入迁移到 MobileVoiceInputButton, 仍保留事件向上抛
  'voice-start',
  'voice-end',
  'voice-transcribed',  // (text: string) ASR 完成后
  'voice-auto-send',   // (text: string) autoSend=true 时
  'voice-state',       // ('start' | 'cancel' | 'error')
  // 2026-12-02 方案 A: 实时语音对话入口（打开 RealtimeVoicePanel）
  'open-realtime-voice',
  'focus',
  'clear-image',
  'clear-file',
])

const textareaRef = ref(null)
const plusOpen = ref(false)

function onInput(e) {
  emit('update:modelValue', e.target.value)
  autoResize()
}

function onKeydown(e) {
  // 移动端通常用换行键发送；这里保持桌面行为（Enter 发送，Shift+Enter 换行）
  if (e.key === 'Enter' && !e.shiftKey) {
    e.preventDefault()
    emit('send')
  }
}

function autoResize() {
  const el = textareaRef.value
  if (!el) return
  el.style.height = 'auto'
  el.style.height = Math.min(el.scrollHeight, 100) + 'px'
}

function onTranscribed(text) {
  // ASR 完成后透传 (父组件已通过 v-model:text 收到 update:text, 这里只用于钩子)
  emit('voice-transcribed', text)
}

function onVoiceAutoSend(text) {
  emit('voice-auto-send', text)
}

function onVoiceRecordingState(state) {
  // state: start/cancel/error —— 录音浮层提示由 MobileVoiceInputButton 自身 Teleport 显示
  emit('voice-state', state)
}

function onLiveVoice() {
  plusOpen.value = false
  emit('open-realtime-voice')
}

function onPick(kind) {
  plusOpen.value = false
  emit(kind)
}

function clearImage() {
  emit('clear-image')
}
function clearFile() {
  emit('clear-file')
}

// 外部修改 modelValue 时同步高度
watch(
  () => props.modelValue,
  () => {
    setTimeout(autoResize, 0)
  }
)
</script>

<style scoped>
.mobile-input-bar {
  position: fixed;
  /* 2026-12-02 第二轮: 单行结构（+ 输入框 发送）。
     左右让位与 TabBar 胶囊对齐, bottom 避开 TabBar;
     padding-bottom 由 inputPaddingBottom prop 动态控制（键盘高度 + safe-area）。
     单行(高≈54px)用 pill 圆角弧线不会切到内容（内容内缩 8px 已够）;
     面板展开时容器变两行 —— border-radius 动态降为 radius-lg, 见 .is-expanded。
     overflow 保持 visible: 面板/浮层都在容器内部, 无需裁剪。 */
  left: var(--mg-tabbar-float, 14px);
  right: var(--mg-tabbar-float, 14px);
  bottom: var(--tabbar-height, 76px);
  z-index: 1100; /* 高于 TabBar 内容（TabBar 容器 z=2500，input bar 视觉在上层） */
  background: var(--mg-glass-bg-strong);
  border: 1.5px solid var(--mg-glass-border);
  border-radius: var(--mg-radius-pill, 999px);
  overflow: visible;
  -webkit-backdrop-filter: blur(24px);
  backdrop-filter: blur(24px);
  box-shadow: var(--mg-shadow-lg);
  padding-top: 6px;
}

/* 面板展开时容器变两行 —— pill 弧线会切角, 降为 radius-lg 大圆角矩形 */
.mobile-input-bar.is-expanded {
  border-radius: var(--mg-radius-lg, 16px);
}

.attachment-preview {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  padding: 4px 16px 0;
  margin-bottom: 2px;
}
.attachment-tag {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 4px 8px 4px 10px;
  background: var(--mg-glass-bg-strong);
  color: var(--mg-primary);
  border: 1px solid var(--mg-glass-border);
  border-radius: var(--mg-radius-pill);
  font-size: 12px;
  max-width: 180px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.attachment-tag button {
  background: transparent;
  border: none;
  color: var(--mg-primary);
  cursor: pointer;
  font-size: 14px;
  padding: 0;
  line-height: 1;
}

/* ===== 单行输入行: + 输入框 发送 ===== */
.input-row {
  display: flex;
  align-items: flex-end;
  gap: 6px;
  padding: 0 8px 8px;
}

.plus-btn {
  width: 40px;
  height: 40px;
  border-radius: 50%;
  background: var(--mg-tint);
  border: none;
  color: var(--mg-primary);
  cursor: pointer;
  -webkit-tap-highlight-color: transparent;
  flex-shrink: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  transition: transform 150ms ease, background 150ms ease;
}
.plus-btn:active {
  transform: scale(0.94);
}
.plus-btn.is-open {
  transform: rotate(45deg);
  background: var(--mg-gradient-btn);
  color: var(--mg-on-primary, #fff);
}

.input-textarea {
  flex: 1;
  min-height: 40px;
  max-height: 100px;
  padding: 10px 14px;
  border: 1px solid var(--mg-glass-border);
  border-radius: var(--mg-radius-pill);
  background: var(--mg-glass-bg);
  color: var(--mg-text);
  font-size: 15px;
  line-height: 1.4;
  resize: none;
  outline: none;
  font-family: inherit;
  /* iOS Safari 不自动缩放（必须 ≥ 16px） */
}

.input-textarea::placeholder {
  color: var(--mg-text-faint);
}

.input-textarea:focus {
  border-color: var(--mg-primary);
  box-shadow: 0 0 0 3px var(--mg-glass-bg-strong);
}

.send-btn,
.stop-btn {
  width: 40px;
  height: 40px;
  border-radius: 50%;
  background: var(--mg-gradient-btn);
  /* stylelint-disable-next-line color-named */
  color: var(--mg-on-primary);
  border: none;
  font-size: 20px;
  cursor: pointer;
  flex-shrink: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  -webkit-tap-highlight-color: transparent;
  font-weight: bold;
  box-shadow: var(--mg-primary-shadow);
  transition: transform 150ms ease;
}
.send-btn:active,
.stop-btn:active {
  transform: scale(0.95);
}

/* 输入为空时发送位占位（40px，与发送钮同位防行高跳变） */
.send-placeholder {
  width: 40px;
  height: 40px;
  border-radius: 50%;
  flex-shrink: 0;
}

/* ===== + 号弹出面板: 单行 4 项（语音转文字 / 实时对话 / 图片 / 文件） =====
   DOM 顺序在 input-row 之前 ⇒ 展开在输入行上方（把输入行往下推, footer 整体变高,
   bottom 锚点不变 ⇒ 面板向上生长, 与消息区无重叠）。 */
.plus-panel {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 10px 12px;
  border-bottom: 1px solid var(--mg-divider);
  margin: 0 2px;
}

.plus-item {
  flex: 1;
  min-width: 0;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 5px;
  height: 40px;
  border-radius: var(--mg-radius-pill, 999px);
  border: none;
  cursor: pointer;
  -webkit-tap-highlight-color: transparent;
  white-space: nowrap;
  font-size: 12.5px;
  font-weight: 700;
}
.plus-item:active { transform: scale(0.96); }

/* 语音转文字: 复用 MobileVoiceInputButton 但重置其胶囊为面板项形态 */
.plus-item.mvi-wrap {
  background: transparent;
}
.plus-item :deep(.mvi-btn) {
  width: 100%;
  height: 40px;
  border-radius: var(--mg-radius-pill, 999px);
  background: var(--mg-tint);
  color: var(--mg-primary);
  border: none;
  justify-content: center;
  gap: 5px;
}
.plus-item :deep(.mvi-btn-label) {
  font-size: 12.5px;
  font-weight: 700;
}

.plus-action {
  background: var(--mg-tint);
  color: var(--mg-primary);
}
.plus-action:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

/* 面板展开/收起过渡 */
.plus-panel-enter-active,
.plus-panel-leave-active {
  transition: opacity 180ms ease, transform 180ms ease;
}
.plus-panel-enter-from,
.plus-panel-leave-to {
  opacity: 0;
  transform: translateY(6px);
}
@media (prefers-reduced-motion: reduce) {
  .plus-panel-enter-active,
  .plus-panel-leave-active { transition: none; }
}
</style>
