<!--
  MeetingPaperView —— 走纸方向的首屏（会议详情 · 说话人识别结果）

  这是「先做一页」的那一页：真实代码、真实接口。
  布局沿用原会议详情页的骨架（顶栏 + 主体三栏），但**底层交互逻辑重写**：
  - 数据来自 `/meetings/{id}/band`（聚合）与 `/band/segments`（按窗取段），
    不整包拉转录（一场大会 2963 段）；
  - **只呈现识别结果，没有任何人工改写入口**（2026-12-06 用户要求：
    识别出来是什么就是什么）—— 没有确认、没有改判、没有改名；
  - 纸带是概览 + 粗跳，精确查看在列表里（评审第 1 条）。
-->
<template>
  <div class="paper page">
    <header class="page__head">
      <div class="head__title">
        <p class="label">会议 / 说话人识别结果</p>
        <h1 class="head__h1">{{ band?.title || '—' }}</h1>
      </div>
      <div class="head__zoom" role="group" aria-label="画面缩放">
        <button class="btn btn--icon" type="button" aria-label="缩小" @click="zoomOut">A−</button>
        <button class="btn btn--icon num" type="button" aria-label="恢复 100%" @click="zoomReset">
          {{ Math.round(zoom * 100) }}%
        </button>
        <button class="btn btn--icon" type="button" aria-label="放大" @click="zoomIn">A+</button>
      </div>
    </header>

    <p v-if="error" class="notice notice--loss">{{ error }}</p>

    <div v-if="band" class="page__strip">
      <StripTrack
        :band="band"
        :cursor-seconds="cursorSeconds"
        :selected-bin="selectedBin"
        @select="onSelectBin"
      />
    </div>

    <main v-if="band" class="cols">
      <!-- 纪要 -->
      <section class="col col--minutes" aria-label="纪要">
        <h2 class="col__h2">纪要</h2>
        <p v-if="minutes?.summary" class="minutes__summary">{{ minutes.summary }}</p>
        <template v-if="minutes?.key_points?.length">
          <h3 class="col__h3">讨论要点</h3>
          <ul class="minutes__list">
            <li v-for="(p, i) in minutes.key_points" :key="i">{{ p }}</li>
          </ul>
        </template>
        <template v-if="minutes?.decisions?.length">
          <h3 class="col__h3">决议</h3>
          <ul class="minutes__list">
            <li v-for="(d, i) in minutes.decisions" :key="i">{{ d }}</li>
          </ul>
        </template>
        <p v-if="!minutes?.summary && !minutes?.key_points?.length" class="muted">
          这场会还没有纪要。
        </p>
      </section>

      <!-- 转录段列表 -->
      <section class="col col--list" aria-label="转录段">
        <div class="list__head">
          <h2 class="col__h2">转录段</h2>
          <span class="num muted">
            {{ fmt(win.start) }} – {{ fmt(win.end) }} · {{ segments.length }}/{{ segTotal }} 段
          </span>
        </div>

        <ul ref="listEl" class="list">
          <li
            v-for="seg in segments"
            :key="seg.index"
            class="row"
            :class="{ 'row--active': active?.index === seg.index }"
            tabindex="0"
            @click="active = seg"
            @keydown.enter.prevent="active = seg"
          >
            <span class="row__tc num">{{ fmt(seg.start) }}</span>
            <span class="row__text">{{ seg.text }}</span>
            <span class="row__spk">
              <span class="row__name">{{ seg.speaker }}</span>
            </span>
          </li>
        </ul>

        <button
          v-if="segments.length < segTotal"
          class="btn list__more"
          type="button"
          :disabled="loading"
          @click="loadMore"
        >
          {{ loading ? '读取中…' : `再看 ${Math.min(200, segTotal - segments.length)} 段` }}
        </button>
      </section>

      <!-- 段依据 -->
      <section class="col col--evidence" aria-label="段依据">
        <h2 class="col__h2">段依据</h2>
        <template v-if="active">
          <p class="num">段 #{{ active.index }}</p>
          <p class="num muted">{{ fmt(active.start) }} → {{ fmt(active.end) }}</p>
          <dl class="ev">
            <dt>识别出的说话人</dt>
            <dd>{{ active.speaker }}</dd>
          </dl>
          <p class="muted">识别结果原样呈现，不做人工改写。</p>
        </template>
        <p v-else class="muted">在中间选一段，或点纸带上的某一格。</p>
      </section>
    </main>
  </div>
</template>

<script setup>
import { computed, onMounted, ref } from 'vue'
import { useRoute } from 'vue-router'
import axios from 'axios'
import StripTrack from '@/components/meeting/StripTrack.vue'
import { useUiZoom } from '@/composables/useUiZoom'

const route = useRoute()
const id = computed(() => route.params.id)
const { zoom, zoomIn, zoomOut, zoomReset } = useUiZoom()

const band = ref(null)
const minutes = ref(null)
const segments = ref([])
const segTotal = ref(0)
const active = ref(null)
const win = ref({ start: 0, end: 60 })
const selectedBin = ref(0)
const cursorSeconds = ref(0)
const loading = ref(false)
const error = ref('')
const listEl = ref(null)

function fmt(sec) {
  const s = Math.max(0, Math.round(Number(sec) || 0))
  const h = Math.floor(s / 3600)
  const m = Math.floor((s % 3600) / 60)
  const r = s % 60
  const p = (n) => String(n).padStart(2, '0')
  return h > 0 ? `${p(h)}:${p(m)}:${p(r)}` : `${p(m)}:${p(r)}`
}

async function fetchBand() {
  const { data } = await axios.get(`/api/v1/meetings/${id.value}/band`, { params: { bins: 120 } })
  band.value = data
  if (!win.value.end || win.value.end <= win.value.start) {
    win.value = { start: 0, end: Math.max(1, Number(data.duration_seconds) || 60) }
  }
}

async function fetchMinutes() {
  try {
    const { data } = await axios.get(`/api/v1/meetings/${id.value}/minutes`)
    minutes.value = data
  } catch {
    minutes.value = null
  }
}

async function fetchSegments({ append = false } = {}) {
  loading.value = true
  try {
    const { data } = await axios.get(`/api/v1/meetings/${id.value}/band/segments`, {
      params: {
        start: win.value.start,
        end: win.value.end,
        limit: 200,
        offset: append ? segments.value.length : 0,
      },
    })
    segTotal.value = data.total
    segments.value = append ? [...segments.value, ...data.items] : data.items
    if (!append) active.value = segments.value[0] || null
  } finally {
    loading.value = false
  }
}

function loadMore() {
  fetchSegments({ append: true })
}

async function onSelectBin({ bin, start, end }) {
  selectedBin.value = bin
  win.value = { start, end }
  cursorSeconds.value = start
  await fetchSegments()
  if (listEl.value) listEl.value.scrollTop = 0
}

onMounted(async () => {
  try {
    await fetchBand()
    await Promise.all([fetchMinutes(), fetchSegments()])
  } catch (e) {
    error.value = `读取失败：${e?.response?.data?.detail || e.message}`
  }
})
</script>

<style scoped>
.page {
  /* 页面自身是容器：三栏的堆叠判据是**这个容器**的宽度，不是屏幕宽度 ——
     缩放 / 分屏 / 侧栏折叠时两者会脱钩（评审第 9 条的同类问题）。
     没有这一行，下面的 @container 永远不匹配 ⇒ 窄屏下三栏不堆叠，
     而溢出被外层壳裁掉，scrollWidth 看不出来（实测 21 格「确认按钮越界」）。 */
  container-type: inline-size;
  min-height: 100%;
  display: flex;
  flex-direction: column;
}
.page__head {
  display: flex;
  flex-wrap: wrap;
  gap: var(--p-s3);
  align-items: flex-end;
  justify-content: space-between;
  padding: var(--p-s4) clamp(var(--p-s3), 2vw, var(--p-s6)) var(--p-s3);
}
.head__h1 {
  font-size: var(--p-fs-h1);
  font-weight: 600;
  line-height: 1.2;
  margin: var(--p-s1) 0 0;
}
.head__zoom {
  display: inline-flex;
  gap: var(--p-s1);
}
.btn--icon {
  padding: var(--p-s1) var(--p-s3);
  min-height: 2rem;
  min-width: 2.75rem;
}

/* 纸带随滚动钉在顶部 */
.page__strip {
  position: sticky;
  top: 0;
  z-index: 2;
  padding-inline: clamp(var(--p-s3), 2vw, var(--p-s6));
  background: var(--p-paper);
}

.notice {
  margin: 0 clamp(var(--p-s3), 2vw, var(--p-s6)) var(--p-s3);
  padding: var(--p-s2) var(--p-s3);
  border: var(--p-border);
  font-size: var(--p-fs-sm);
}
.notice--loss {
  border-color: var(--p-loss);
  background: var(--p-loss-wash);
  color: var(--p-loss);
}

/* 三栏：无硬编码宽度 —— 窄容器自动堆叠。
   最小宽度之和 = 18+26+15rem（列）+ 2×1.5rem（间距）+ 2×2rem（内边距）= 66rem，
   所以堆叠阈值必须 ≥ 66rem。写 60rem 时，1024@0.8 与 1920@1.5 两格容器正好落在
   60–66rem 之间 ⇒ 不堆叠又放不下 ⇒ 右侧按钮越界（实测）。
   列用 minmax(0, …) 而非 minmax(min(100%, Nrem), …)：后者在临界宽度上会算出
   「每列 100%」⇒ 三列 = 300% 宽，而溢出被外层壳裁掉、scrollWidth 看不出来。 */
.cols {
  display: grid;
  grid-template-columns: minmax(0, 20rem) minmax(0, 1fr) minmax(0, 16rem);
  gap: var(--p-s5);
  padding: var(--p-s5) clamp(var(--p-s3), 2vw, var(--p-s6)) var(--p-s7);
  align-items: start;
}
@container (max-width: 66rem) {
  .cols { grid-template-columns: minmax(0, 1fr); }
}
.col__h2 {
  font-size: var(--p-fs-h2);
  font-weight: 600;
  margin: 0 0 var(--p-s3);
}
.col__h3 {
  font-size: var(--p-fs-sm);
  font-weight: 600;
  color: var(--p-ink-2);
  margin: var(--p-s4) 0 var(--p-s2);
}
.muted { color: var(--p-ink-3); font-size: var(--p-fs-sm); }

.minutes__summary { margin: 0 0 var(--p-s3); }
.minutes__list { margin: 0; padding-left: 1.1em; }
.minutes__list li { margin-bottom: var(--p-s2); }
/* 纪要栏与列表同高、各自滚动：保持「一屏」结构，不让长纪要把页面撑到几屏 */
.col--minutes {
  max-height: min(62vh, 40rem);
  overflow-y: auto;
  padding-right: var(--p-s2);
}

.list__head {
  display: flex;
  flex-wrap: wrap;
  gap: var(--p-s2);
  align-items: baseline;
  justify-content: space-between;
}
.list {
  list-style: none;
  margin: 0;
  padding: 0;
  border-top: var(--p-hair);
  max-height: min(62vh, 40rem);
  overflow-y: auto;
}
.row {
  display: grid;
  grid-template-columns: 4.5rem minmax(0, 1fr) auto;
  gap: var(--p-s3);
  align-items: start;
  padding: var(--p-s3) var(--p-s2);
  border-bottom: var(--p-hair);
  cursor: pointer;
}
.row:hover { background: var(--p-mblue-wash); }
.row--active { background: var(--p-mblue-wash); }
.row:focus-visible { outline: 2px solid var(--p-mblue); outline-offset: -2px; }
.row__tc { font-size: var(--p-fs-xs); color: var(--p-ink-3); padding-top: 0.15em; }
.row__text { line-height: 1.7; overflow-wrap: anywhere; }
.row__spk { display: inline-flex; align-items: center; gap: var(--p-s1); white-space: nowrap; }
.row__name { font-size: var(--p-fs-sm); color: var(--p-ink-2); }
.list__more { margin-top: var(--p-s3); width: 100%; }

.ev { margin: var(--p-s3) 0; display: grid; grid-template-columns: auto 1fr; gap: var(--p-s1) var(--p-s3); }
.ev dt { color: var(--p-ink-3); font-size: var(--p-fs-sm); }
.ev dd { margin: 0; }
</style>
