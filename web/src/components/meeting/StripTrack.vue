<!--
  StripTrack —— 会议时间纸带（走纸方向的主角）

  四条泳道自上而下：说话人 / 密度 / 处理阶段 / 缺口。
  纸带是**概览 + 粗跳**：点击或方向键选中的是「格」（bin），选中后由父组件把列表
  滚到该格第一段；**精确挑选在转录段列表里做**（评审第 1 条：不让主动作建在点不准的靶子上）。

  实现纪律
  - 每条泳道按**游程合并**成一个元素（评审第 7 条），节点数与格数解耦。
  - 缺口按**真实区间**画（评审第 8 条），最小 2px 宽 —— 30 秒一格时 3 秒的缺口
    按格画只有 0.48px，等于把洞画没了。
  - 容器窄时换竖条用**容器查询**（不是视口断点）：缩放/分屏时容器与屏幕会脱钩。
  - 尺寸全部 rem，随根字号缩放；发丝线保持 1px。
-->
<template>
  <section class="strip" :aria-label="`${band.title || '会议'} 时间纸带`">
    <!-- 读数行 -->
    <div class="strip__read">
      <span
        v-for="s in band.stages || []"
        :key="s.key"
        class="read"
        :class="{ 'read--done': s.done, 'read--failed': s.failed }"
      >
        <i class="mark mark--s" :class="s.done ? 'mark--solid' : s.failed ? 'mark--loss' : 'mark--open'" />
        {{ s.label }}
      </span>
      <span class="read num">{{ fmtDuration(band.duration_seconds) }}</span>
      <span class="read num">{{ band.total_segments }} 段</span>
      <span v-if="band.unbinnable_segments" class="read num" title="这些段没有时间戳，无法分箱，也无法登记裁决">
        {{ band.unbinnable_segments }} 段无时间戳
      </span>
      <span v-if="band.gaps_warn_count" class="read num read--strong">
        疑似漏抓 {{ band.gaps_warn_count }} 处（≥60s）
      </span>
      <span v-if="band.chunks && band.chunks.missing > 0" class="read num read--loss">
        丢 {{ band.chunks.missing }} 片
      </span>
    </div>

    <!-- 纸带本体 -->
    <div
      ref="body"
      class="strip__body"
      tabindex="0"
      role="group"
      :aria-label="`按左右方向键移动格，回车跳到该格第一段。当前第 ${selectedBin + 1} 格，共 ${band.bins} 格`"
      @click="onClick"
      @keydown="onKey"
    >
      <div
        v-for="lane in visibleLanes"
        :key="lane.speaker"
        class="lane lane--speaker"
      >
        <span class="lane__name" :title="`${lane.speaker}：${lane.segments} 段`">
          {{ lane.speaker }}
        </span>
        <div class="lane__track">
          <span
            v-for="run in laneRuns(lane)"
            :key="run.key"
            class="cell cell--solid"
            :style="{ '--t0': run.t0, '--t1': run.t1 }"
          />
        </div>
      </div>

      <div v-if="hiddenLaneCount > 0" class="lane lane--more">
        <span class="lane__name">其他 {{ hiddenLaneCount }} 人</span>
        <div class="lane__track lane__track--more" />
      </div>

      <div class="lane lane--density" aria-hidden="true">
        <span class="lane__name">密度</span>
        <div class="lane__track">
          <span
            v-for="(n, i) in densityBars"
            :key="i"
            class="bar"
            :style="{ '--t0': i / band.bins, '--t1': (i + 1) / band.bins, '--h': n }"
          />
        </div>
      </div>

      <div class="lane lane--gap" aria-hidden="true">
        <span class="lane__name">缺口</span>
        <div class="lane__track">
          <span
            v-for="(g, i) in band.gaps || []"
            :key="i"
            class="gap"
            :style="{ '--t0': g.start / band.duration_seconds, '--t1': g.end / band.duration_seconds }"
            :title="`${fmtDuration(g.start)} – ${fmtDuration(g.end)} 有音频但没转录（${g.seconds.toFixed(1)}s）`"
          />
        </div>
      </div>

      <div class="cursor" :style="{ '--t0': cursorRatio }" />
    </div>

    <!-- 时间刻度 -->
    <div class="strip__ticks num" aria-hidden="true">
      <span>{{ fmtDuration(0) }}</span>
      <span>{{ fmtDuration(band.duration_seconds / 4) }}</span>
      <span>{{ fmtDuration(band.duration_seconds / 2) }}</span>
      <span>{{ fmtDuration((band.duration_seconds * 3) / 4) }}</span>
      <span>{{ fmtDuration(band.duration_seconds) }}</span>
    </div>
  </section>
</template>

<script setup>
import { computed, ref } from 'vue'

const props = defineProps({
  band: { type: Object, required: true },
  cursorSeconds: { type: Number, default: 0 },
  selectedBin: { type: Number, default: 0 },
  maxLanes: { type: Number, default: 8 },
})
const emit = defineEmits(['select'])

const body = ref(null)

const duration = computed(() => Math.max(1, Number(props.band.duration_seconds) || 1))
const bins = computed(() => Math.max(1, Number(props.band.bins) || 1))

const visibleLanes = computed(() => (props.band.lanes || []).slice(0, props.maxLanes))
const hiddenLaneCount = computed(() => Math.max(0, (props.band.lanes || []).length - props.maxLanes))

const cursorRatio = computed(() => {
  const r = Number(props.cursorSeconds) / duration.value
  return Math.min(1, Math.max(0, r))
})

const maxDensity = computed(() => {
  const d = props.band.density || []
  return Math.max(1, ...d)
})
const densityBars = computed(() =>
  (props.band.density || []).map((n) => (n > 0 ? Math.max(0.12, n / maxDensity.value) : 0))
)

/** 一条泳道 → 游程列表（连续同状态的格合并成一个元素）。 */
function laneRuns(lane) {
  const out = []
  const b = lane.bins || []
  let i = 0
  while (i < b.length) {
    const state = b[i] === 0 ? 'empty' : 'solid'
    let j = i + 1
    while (j < b.length) {
      const s = b[j] === 0 ? 'empty' : 'solid'
      if (s !== state) break
      j++
    }
    if (state !== 'empty') {
      out.push({ key: `${i}-${j}`, state, t0: i / b.length, t1: j / b.length })
    }
    i = j
  }
  return out
}

function fmtDuration(sec) {
  const s = Math.max(0, Math.round(Number(sec) || 0))
  const h = Math.floor(s / 3600)
  const m = Math.floor((s % 3600) / 60)
  const r = s % 60
  const p = (n) => String(n).padStart(2, '0')
  return h > 0 ? `${p(h)}:${p(m)}:${p(r)}` : `${p(m)}:${p(r)}`
}

function trackRect() {
  const el = body.value?.querySelector('.lane__track')
  return el ? el.getBoundingClientRect() : null
}

function isVertical() {
  return body.value ? getComputedStyle(body.value).flexDirection === 'row' : false
}

function binFromEvent(e) {
  const r = trackRect()
  if (!r) return 0
  const ratio = isVertical()
    ? (e.clientY - r.top) / Math.max(1, r.height)
    : (e.clientX - r.left) / Math.max(1, r.width)
  return Math.min(bins.value - 1, Math.max(0, Math.floor(ratio * bins.value)))
}

function emitBin(i) {
  const bin = Math.min(bins.value - 1, Math.max(0, i))
  const per = duration.value / bins.value
  emit('select', { bin, start: bin * per, end: (bin + 1) * per })
}

function onClick(e) {
  emitBin(binFromEvent(e))
}

function onKey(e) {
  if (e.key === 'ArrowRight' || e.key === 'ArrowDown') {
    e.preventDefault()
    emitBin(props.selectedBin + 1)
  } else if (e.key === 'ArrowLeft' || e.key === 'ArrowUp') {
    e.preventDefault()
    emitBin(props.selectedBin - 1)
  } else if (e.key === 'Enter' || e.key === ' ') {
    e.preventDefault()
    emitBin(props.selectedBin)
  }
}
</script>

<style scoped>
.strip {
  container-type: inline-size;
  background: var(--p-paper-raised);
  border-top: var(--p-hair);
  border-bottom: var(--p-hair);
  padding: var(--p-s3) 0;
}

.strip__read {
  display: flex;
  flex-wrap: wrap;
  gap: var(--p-s2) var(--p-s4);
  align-items: center;
  font-size: var(--p-fs-sm);
  color: var(--p-ink-2);
  margin-bottom: var(--p-s3);
}
.read {
  display: inline-flex;
  align-items: center;
  gap: var(--p-s1);
  white-space: nowrap;
}
.read--strong { color: var(--p-ink); font-weight: 600; }
.read--loss { color: var(--p-loss); }

/* 红色只表示不可逆损失：丢分片 / 处理失败 / 裁决与转录不一致 */
.mark--loss {
  border: 1.5px solid var(--p-loss);
  background: var(--p-loss);
}

.strip__body {
  --name-w: 5.5rem;
  position: relative;
  display: flex;
  flex-direction: column;
  gap: 2px;
  cursor: pointer;
  outline: none;
}
.strip__body:focus-visible {
  outline: 2px solid var(--p-mblue);
  outline-offset: 2px;
}

.lane {
  display: grid;
  grid-template-columns: var(--name-w) 1fr;
  align-items: center;
  gap: var(--p-s2);
}
.lane__name {
  font-size: var(--p-fs-xs);
  color: var(--p-ink-2);
  text-align: right;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.lane__track {
  position: relative;
  height: 0.875rem;
  background: var(--p-paper-sunk);
}
.lane--density .lane__track { height: 0.625rem; background: transparent; }
.lane--gap .lane__track { height: 0.5rem; background: var(--p-paper-sunk); }
.lane__track--more {
  background-image: repeating-linear-gradient(135deg, var(--p-ink-3) 0 1px, transparent 1px 4px);
  opacity: 0.5;
}

/* 格：横条用 left/width，竖条用 top/height（容器查询切换） */
.cell,
.bar,
.gap {
  position: absolute;
  top: 0;
  bottom: 0;
  left: calc(var(--t0) * 100%);
  width: calc((var(--t1) - var(--t0)) * 100%);
}
.cell--solid { background: var(--p-mblue); }
.cell {
  transition: background-color var(--p-d-ink) var(--p-ease);
}

.bar {
  top: auto;
  height: calc(var(--h) * 100%);
  background: var(--p-mblue-dilute);
}

/* 缺口 = 纸上的断口：中性斜线纹理 + 最小 2px 宽。
   **不用红色** —— 红色只表示不可逆的损失（丢分片 / 处理失败 / 裁决冲突）；
   「有音频但没转录」是可补的，不是损失。 */
.gap {
  background-color: var(--p-paper);
  background-image: repeating-linear-gradient(135deg, var(--p-ink-3) 0 1px, transparent 1px 3px);
  min-width: 2px;
}

/* 游标：必须对齐**轨道**而不是整个容器 —— 轨道右侧才是时间轴，
   左侧是姓名列。位置按轨道左缘 + 比例算（与 binFromEvent 同一口径）。 */
.cursor {
  position: absolute;
  top: 0;
  bottom: 0;
  left: calc(var(--name-w) + var(--p-s2) + var(--t0) * (100% - var(--name-w) - var(--p-s2)));
  width: 2px;
  margin-left: -1px;
  background: var(--p-ink);
  pointer-events: none;
}

.strip__ticks {
  display: flex;
  justify-content: space-between;
  margin-top: var(--p-s2);
  padding-left: calc(5.5rem + var(--p-s2));
  font-size: var(--p-fs-xs);
  color: var(--p-ink-3);
}

/* ---- 容器窄：换竖条（时间自上而下）---- */
@container (max-width: 34rem) {
  .strip__body {
    flex-direction: row;
    align-items: stretch;
    height: min(60vh, 28rem);
    gap: 3px;
  }
  .lane {
    display: flex;
    flex-direction: column;
    grid-template-columns: none;
    flex: 1 1 0;
    min-width: 0;
    gap: var(--p-s1);
  }
  .lane__name {
    text-align: center;
    font-size: var(--p-fs-xs);
  }
  .lane__track {
    flex: 1 1 auto;
    width: 100%;
    height: auto;
  }
  .cell,
  .bar,
  .gap {
    left: 0;
    right: 0;
    width: auto;
    top: calc(var(--t0) * 100%);
    height: calc((var(--t1) - var(--t0)) * 100%);
    bottom: auto;
  }
  /* 竖条：时间是纵向 ⇒ 密度用**宽度**表达（横条时用高度）。
     原先这里写 `top:auto; bottom:0; height:calc(var(--h)*100%)`，与上面的纵向定位
     冲突 ⇒ 69 根柱子全锚在底部互相重叠，糊成一整块蓝（实测截图）。 */
  .bar {
    right: auto;
    width: calc(var(--h) * 100%);
    top: calc(var(--t0) * 100%);
    height: calc((var(--t1) - var(--t0)) * 100%);
    bottom: auto;
  }
  .gap { min-width: 0; min-height: 2px; }
  .cursor {
    left: 0;
    right: 0;
    width: auto;
    height: 2px;
    margin-left: 0;
    top: calc(var(--t0) * 100%);
    bottom: auto;
  }
  .strip__ticks {
    display: none;
  }
}
</style>
