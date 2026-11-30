<template>
  <Teleport to="body">
    <Transition name="rvp-fade">
      <div v-if="open" class="rvp-mask" @click.self="onMaskClick">
        <div class="rvp-panel glass glass-lg" role="dialog" aria-modal="true" aria-label="实时语音对话">
          <!-- 头部 -->
          <div class="rvp-head">
            <div class="rvp-title">
              <span class="rvp-dot" :class="stateClass" />
              <span>{{ stateLabel }}</span>
            </div>
            <button class="rvp-close" type="button" aria-label="关闭" @click="close">
              ✕
            </button>
          </div>

          <!-- 对话区 -->
          <div class="rvp-body">
            <!-- 2026-11-30: 正在听会录音时的互斥提示。
                 录音是模块级单例（类 20.218），离开会议页仍在跑 ⇒ 这里不拦，
                 只把后果讲清楚，让用户自己决定（主指挥 2026-11-30 拍板）。 -->
            <div v-if="recordingConflict" class="rvp-conflict">
              <div class="rvp-conflict-title">🎙️ 当前正在听会录音</div>
              <p class="rvp-conflict-text">
                语音对话会同时占用麦克风，而且你说的话会被一起录进会议转录。
              </p>
              <button class="rvp-btn rvp-btn-primary" type="button" @click="onContinueAnyway">
                仍要使用
              </button>
            </div>

            <template v-else>
              <div v-if="!turns.length && !inputText && !outputText && !error" class="rvp-hint">
                <div class="rvp-hint-icon">🎤</div>
                <p>直接说话，我会边听边答</p>
                <p class="rvp-hint-sub">可以连续问多轮，随时打断我</p>
              </div>

              <!-- 已完成的轮次（多轮交互） -->
              <template v-for="(t, i) in turns" :key="i">
                <div v-if="t.question" class="rvp-line rvp-user rvp-past">
                  <span class="rvp-label">你</span>
                  <span class="rvp-text">{{ t.question }}</span>
                </div>
                <div v-if="t.answer" class="rvp-line rvp-assistant rvp-past">
                  <span class="rvp-label">小气</span>
                  <span class="rvp-text">{{ t.answer }}</span>
                </div>
              </template>

              <!-- 当前轮 -->
              <div v-if="inputText" class="rvp-line rvp-user">
                <span class="rvp-label">你</span>
                <span class="rvp-text">{{ inputText }}</span>
              </div>

              <div v-if="toolName" class="rvp-tool">
                🔍 正在查询：{{ toolLabel }}
              </div>

              <div v-if="outputText" class="rvp-line rvp-assistant">
                <span class="rvp-label">小气</span>
                <span class="rvp-text">{{ outputText }}</span>
              </div>

              <div v-if="error" class="rvp-error">{{ error }}</div>
            </template>
          </div>

          <!-- 波形 / 状态 -->
          <div class="rvp-wave" :class="{ active: state === 'listening' }">
            <span v-for="i in 12" :key="i" class="rvp-bar" :style="{ animationDelay: `${i * 60}ms` }" />
          </div>

          <!-- 底部 -->
          <div class="rvp-foot">
            <span class="rvp-usage">
              <template v-if="usageSeconds > 0">已用 {{ usageSeconds.toFixed(0) }}s</template>
            </span>
            <div class="rvp-actions">
              <button
                v-if="state === 'speaking'"
                class="rvp-btn rvp-btn-ghost"
                type="button"
                @click="onInterrupt"
              >
                打断
              </button>
              <!-- 冲突提示期间隐藏「开始说话」：否则它会绕过提示直接开麦（2026-11-30 自查发现） -->
              <button
                v-if="!recordingConflict"
                class="rvp-btn rvp-btn-primary"
                type="button"
                @click="onPrimary"
              >
                {{ isActive ? '结束' : '开始说话' }}
              </button>
            </div>
          </div>
        </div>
      </div>
    </Transition>
  </Teleport>
</template>

<script setup>
import { computed, ref, watch } from 'vue'
import { useRealtimeVoice } from '@/composables/useRealtimeVoice'
import { useGlobalRecorder } from '@/composables/useGlobalRecorder'

const props = defineProps({
  open: { type: Boolean, default: false },
})
const emit = defineEmits(['update:open', 'transcript'])

const {
  state, inputText, outputText, error, toolName, usageSeconds, turns, isActive,
  start, stop, interrupt,
} = useRealtimeVoice()

const STATE_LABEL = {
  idle: '准备就绪',
  connecting: '正在连接…',
  listening: '正在听…',
  thinking: '正在思考…',
  speaking: '正在回答…',
  error: '出错了',
}
const stateLabel = computed(() => STATE_LABEL[state.value] || '')
const stateClass = computed(() => `is-${state.value}`)

// 工具名中文化，避免用户看到 query_meetings 这种内部标识
const TOOL_LABELS = {
  query_tasks: '任务',
  query_all_member_tasks: '成员任务',
  get_task_stats: '任务统计',
  query_meetings: '会议列表',
  get_recent_meeting_conclusions: '会议结论',
  get_meeting_detail: '会议详情',
  search_knowledge: '知识库',
  query_members: '成员',
  get_member_profile: '成员档案',
}
const toolLabel = computed(() => TOOL_LABELS[toolName.value] || toolName.value)

// ============================================================================
// 2026-11-30: 与「听会录音」的麦克风互斥提示
// ----------------------------------------------------------------------------
// 录音是模块级单例（类 20.218），离开会议页仍在跑；此时打开本面板会同时
// getUserMedia，且用户说的话会被录进会议转录。不拦（主指挥拍板），只提示。
// ⚠️ 用 recorder.state（readonly ref）而非 isActive()（普通函数，不触发更新）。
// ============================================================================
const recorder = useGlobalRecorder()
const recordingConflict = ref(false)

function recorderBusy() {
  const s = recorder.state.value
  return s === 'recording' || s === 'paused'
}

// 打开即开始；关闭即结束（按墙钟计费，不能挂着）
watch(() => props.open, (v) => {
  if (v) {
    if (recorderBusy()) {
      // 先只提示，不启动 —— 用户点「仍要使用」才真正开麦
      recordingConflict.value = true
      return
    }
    recordingConflict.value = false
    start()
  } else {
    recordingConflict.value = false
    stop()
  }
})

/** 用户在冲突提示里确认继续 */
function onContinueAnyway() {
  recordingConflict.value = false
  start()
}

function close() {
  stop()
  emit('update:open', false)
}

function onMaskClick() {
  close()
}

function onPrimary() {
  if (isActive.value) {
    stop()
  } else {
    start()
  }
}

function onInterrupt() {
  interrupt()
}

// 会话结束后把**所有轮次**抛给父组件（可以落进聊天记录）。
// ⚠️ 不能用 inputText/outputText —— finish() 已把它们清空并归入 turns。
watch(state, (v) => {
  if (v === 'idle' && turns.value.length) {
    emit('transcript', { turns: turns.value.slice() })
  }
})
</script>

<style scoped>
.rvp-mask {
  position: fixed;
  inset: 0;
  z-index: 3000;
  display: flex;
  align-items: center;
  justify-content: center;
  background: rgba(0, 0, 0, 0.42);
  backdrop-filter: blur(4px);
  padding: 16px;
}

.rvp-panel {
  width: min(520px, 100%);
  max-height: min(78vh, 640px);
  display: flex;
  flex-direction: column;
  border-radius: var(--radius-xl, 16px);
  background: var(--color-bg-elevated, #fff);
  box-shadow: var(--shadow-lg, 0 12px 40px rgba(0, 0, 0, 0.18));
  overflow: hidden;
}

.rvp-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 14px 16px;
  border-bottom: 1px solid var(--color-border, #eee);
}

.rvp-title {
  display: flex;
  align-items: center;
  gap: 8px;
  font-weight: 600;
  font-size: 14px;
}

.rvp-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: var(--color-text-placeholder, #c9c9c9);
}
.rvp-dot.is-connecting { background: var(--color-warning, #f0a020); animation: rvp-pulse 1.2s infinite; }
.rvp-dot.is-listening { background: var(--color-success, #22c55e); animation: rvp-pulse 1.2s infinite; }
.rvp-dot.is-thinking { background: var(--color-warning, #f0a020); animation: rvp-pulse 1.2s infinite; }
.rvp-dot.is-speaking { background: var(--color-primary, #ff7a5c); animation: rvp-pulse 0.8s infinite; }
.rvp-dot.is-error { background: var(--color-danger, #ef4444); }

@keyframes rvp-pulse {
  0%, 100% { opacity: 1; transform: scale(1); }
  50% { opacity: 0.45; transform: scale(0.82); }
}

.rvp-close {
  border: none;
  background: transparent;
  font-size: 16px;
  color: var(--color-text-secondary, #888);
  cursor: pointer;
  padding: 4px 8px;
  border-radius: 6px;
}
.rvp-close:hover { background: rgba(0, 0, 0, 0.06); }

.rvp-body {
  flex: 1;
  overflow-y: auto;
  padding: 16px;
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.rvp-hint {
  text-align: center;
  color: var(--color-text-secondary, #888);
  padding: 24px 0;
}
.rvp-hint-icon { font-size: 32px; margin-bottom: 8px; }
.rvp-hint p { margin: 4px 0; font-size: 14px; }
.rvp-hint-sub { font-size: 12px; opacity: 0.75; }

.rvp-line {
  display: flex;
  gap: 8px;
  font-size: 14px;
  line-height: 1.6;
}
.rvp-label {
  flex: 0 0 auto;
  font-weight: 600;
  color: var(--color-text-secondary, #888);
}
.rvp-user .rvp-text { color: var(--color-text-primary, #222); }
.rvp-assistant .rvp-text { color: var(--color-primary, #ff7a5c); font-weight: 500; }
/* 已完成的轮次：淡化，让当前轮更突出（多轮交互） */
.rvp-past { opacity: 0.62; }
.rvp-past .rvp-text { font-weight: 400; }

.rvp-tool {
  font-size: 12px;
  color: var(--color-text-secondary, #888);
  padding: 6px 10px;
  background: rgba(255, 122, 92, 0.08);
  border-radius: 8px;
  align-self: flex-start;
}

.rvp-error {
  color: var(--color-danger, #ef4444);
  font-size: 13px;
  padding: 8px 12px;
  background: rgba(var(--color-danger-rgb, 239, 68, 68), 0.08);
  border-radius: 8px;
}

/* 与听会录音的互斥提示（2026-11-30） */
.rvp-conflict {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 16px;
  background: rgba(255, 179, 71, 0.12);
  border: 1px solid rgba(255, 179, 71, 0.45);
  border-radius: 12px;
}
.rvp-conflict-title {
  font-size: 14px;
  font-weight: 600;
  color: var(--color-text-primary, #222);
}
.rvp-conflict-text {
  margin: 0;
  font-size: 13px;
  line-height: 1.6;
  color: var(--color-text-secondary, #888);
}
.rvp-conflict .rvp-btn { align-self: flex-start; }

.rvp-wave {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 4px;
  height: 40px;
  padding: 0 16px;
}
.rvp-bar {
  width: 3px;
  height: 8px;
  border-radius: 2px;
  background: var(--color-primary, #ff7a5c);
  opacity: 0.35;
}
.rvp-wave.active .rvp-bar {
  animation: rvp-wave 1s ease-in-out infinite;
  opacity: 0.85;
}
@keyframes rvp-wave {
  0%, 100% { height: 8px; }
  50% { height: 26px; }
}

.rvp-foot {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 12px 16px;
  border-top: 1px solid var(--color-border, #eee);
}
.rvp-usage {
  font-size: 12px;
  color: var(--color-text-secondary, #999);
}
.rvp-actions { display: flex; gap: 8px; }

.rvp-btn {
  border: none;
  border-radius: 999px;
  padding: 8px 18px;
  font-size: 14px;
  cursor: pointer;
  transition: opacity var(--duration-fast, 150ms);
}
.rvp-btn:active { opacity: 0.75; }
.rvp-btn-primary {
  background: var(--color-primary, #ff7a5c);
  color: var(--el-color-white, #fff);
  font-weight: 600;
}
.rvp-btn-ghost {
  background: rgba(0, 0, 0, 0.06);
  color: var(--color-text-regular, #333);
}

.rvp-fade-enter-active,
.rvp-fade-leave-active { transition: opacity 200ms ease; }
.rvp-fade-enter-from,
.rvp-fade-leave-to { opacity: 0; }

@media (max-width: 1023px) {
  .rvp-mask { align-items: flex-end; padding: 0; }
  .rvp-panel {
    width: 100%;
    max-height: 82vh;
    border-radius: 20px 20px 0 0;
    /* 2026-11-30 移动端实测：面板贴到屏幕底部时，底部按钮会压在 TabBar 上
       （面板 bottom=844 / TabBar top=786，重叠 45px）。这里抬出 TabBar 高度，
       让按钮落在 TabBar 之上而不是盖住它。 */
    padding-bottom: calc(var(--tabbar-height, 56px) + env(safe-area-inset-bottom, 0px));
  }
}
</style>
