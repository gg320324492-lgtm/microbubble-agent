<template>
  <div class="dash-page">
    <!-- ═══ 顶部工具栏：与「课题组网盘」同一套工作台语言 ═══ -->
    <header class="dash-toolbar">
      <div class="dash-toolbar-left">
        <span class="dash-mark" aria-hidden="true">
          <el-icon><HomeFilled /></el-icon>
        </span>
        <div class="dash-title-block">
          <h1 class="dash-title">仪表盘</h1>
          <p class="dash-subtitle">{{ currentDate }} · {{ currentTime }} · {{ greeting }}，{{ username }}</p>
        </div>
      </div>
      <div class="dash-toolbar-right">
        <button class="dash-btn" type="button" @click="$router.push('/meetings')">
          会议管理
        </button>
        <button class="dash-btn" type="button" @click="$router.push('/drive')">
          课题组网盘
        </button>
        <button class="dash-btn dash-btn--cta" type="button" @click="$router.push('/chat')">
          <el-icon><ChatDotRound /></el-icon>
          开始对话
        </button>
      </div>
    </header>

    <div class="dash-body">
      <!-- ═══ 今日概览：与网盘统计条同构 ═══ -->
      <section class="dash-overview" aria-label="今日概览">
        <div class="dash-stat">
          <span class="dash-stat-label">进行中任务</span>
          <span class="dash-stat-value num">{{ inProgressTasks.length }}</span>
          <span class="dash-stat-foot">
            <span :class="{ hot: overdueCount > 0 }">{{ overdueCount }} 逾期</span>
            <span>{{ todayDueCount }} 今日到期</span>
            <span>{{ summary?.done_tasks ?? 0 }} 已完成</span>
          </span>
        </div>
        <div class="dash-stat">
          <span class="dash-stat-label">本周会议</span>
          <span class="dash-stat-value num">{{ weekMeetings }}</span>
          <span class="dash-stat-foot">
            <span v-for="m in upcomingMeetings" :key="m.id" class="dash-stat-meeting">
              {{ fmtMeetingTime(m) }} {{ m.title }}
            </span>
            <span v-if="!upcomingMeetings.length">暂无安排</span>
          </span>
        </div>
        <div class="dash-stat">
          <span class="dash-stat-label">网盘已用</span>
          <span class="dash-stat-value num">{{ driveUsedGB }}<em>GB</em></span>
          <span class="dash-stat-foot">
            <span>{{ driveWeekNew }} 本周新增</span>
            <span>{{ drive24h }} 最近 24h</span>
            <span>{{ driveFileCount }} 全库文件</span>
          </span>
        </div>
        <button
          class="dash-stat dash-stat--action"
          :class="{ 'is-active': overdueOnly }"
          type="button"
          :aria-pressed="overdueOnly"
          @click="toggleOverdueTasks"
        >
          <span class="dash-stat-label">{{ overdueOnly ? '正在筛选逾期' : '需要处理' }}</span>
          <span class="dash-stat-value num" :class="{ hot: overdueCount > 0 }">{{ overdueCount }}</span>
          <span class="dash-stat-foot">{{ overdueOnly ? '点击恢复全部任务' : '点击只看逾期任务' }}</span>
        </button>
      </section>

      <!-- ═══ 任务区（沿用任务组件本身的数据与筛选） ═══ -->
      <section class="dash-section">
        <div class="dash-section-head">
          <h2>任务</h2>
          <span class="dash-section-meta">共 {{ summary?.total_tasks ?? inProgressTasks.length }} 条</span>
        </div>
        <div class="dash-task-embed">
          <TaskView ref="taskViewRef" embedded @filter-change="onTaskFilterChange" />
        </div>
      </section>
    </div>
  </div>
</template>

<script setup>
import { ref, computed, onMounted, onUnmounted } from 'vue'
import { ChatDotRound, HomeFilled } from '@element-plus/icons-vue'
import axios from 'axios'
import dayjs from 'dayjs'
import { parseDbDate } from '@/utils/format'
import { useMemberStore } from '@/stores/member'
import { useUserStore } from '@/stores/user'
import TaskView from './TaskView.vue'
import { GROUP_LEVELS, calcLevel } from '@/components/DashboardPetFacts.js'

const memberStore = useMemberStore()
const userStore = useUserStore()

const dashboardData = ref({})
// 2026-09-03 修复: 大兔 XP 从全组 done_tasks 推导 (此前 groupPetStats 从未赋值, 恒 Lv.1)
// XP 口径与 DashboardPetFacts XP_RULES.complete_task.group 一致: 每完成 1 任务 = 20 XP
const groupPetStats = ref({ total_xp: 0, level: 1, tasks_completed: 0 })
const summary = computed(() => dashboardData.value.summary)
const inProgressTasks = ref([])
const currentTime = ref('')
const currentDate = ref('')

const loadingStats = ref(true)
const loadingCards = ref(true)

// 批次⑩.79: 会议 / 网盘数据 (方案 A 三模块卡)
const meetings = ref([])
const driveFiles = ref([])
const driveQuota = ref(null)

const updateTime = () => {
  const now = dayjs()
  currentTime.value = now.format('HH:mm:ss')
  currentDate.value = now.format('YYYY-MM-DD ddd').toUpperCase()
}

let clockTimer = null

onUnmounted(() => {
  if (clockTimer) {
    clearInterval(clockTimer)
    clockTimer = null
  }
})

const username = computed(() => userStore.username || '用户')

const greeting = computed(() => {
  const hour = dayjs().hour()
  if (hour < 12) return '早上好'
  if (hour < 18) return '下午好'
  return '晚上好'
})

// ─── 批次⑩.79 方案 A: 三模块派生 ───
const overdueTasks = computed(() => inProgressTasks.value.filter(t => isOverdue(t.due_date)))
const overdueCount = computed(() => overdueTasks.value.length)
// 2026-11-10 时区收口: due_date 是 naive UTC 串, "今天到期"必须按北京语义比
// (parseDbDate 解析后与本地 now 比), 原 dayjs(串) 会把 UTC 00-08 点的日期算成前一天
const todayDueCount = computed(() => inProgressTasks.value.filter(t => {
  if (!t.due_date) return false
  const d = parseDbDate(t.due_date)
  if (!d) return false
  const dj = dayjs(d)
  return !dj.isBefore(dayjs(), 'day') && dj.isBefore(dayjs().add(1, 'day'))
}).length)

// 会议: 今天起的 upcoming, 本周(7 天内)计数 + 最近两场
// 2026-11-10 时区收口: start_time 是 naive UTC 串, 一切比较/显示先过 parseDbDate。
// date_from 过滤取消 —— 后端拿北京日期串与 UTC 列比较, 0-8 点的会议会被漏掉
// (口径错), 这里改为取回后在前端用 parseDbDate 过滤"今天起"(本地语义)。
const fetchMeetings = async () => {
  try {
    const res = await axios.get('/api/v1/meetings', { params: { page_size: 10, ordering: 'start_time' } })
    const items = res.data?.items || res.data || []
    const todayStart = dayjs().startOf('day')
    meetings.value = items
      .map(m => ({ ...m, _start: parseDbDate(m.start_time) }))
      .filter(m => m._start && dayjs(m._start).isAfter(todayStart))
      .sort((a, b) => a._start - b._start)
  } catch (e) { console.error('获取会议失败:', e) }
}
const weekMeetings = computed(() => {
  const limit = dayjs().add(7, 'day')
  return meetings.value.filter(m => m._start && dayjs(m._start).isBefore(limit)).length
})
const upcomingMeetings = computed(() => meetings.value.slice(0, 2))
const fmtMeetingTime = (m) => {
  const d = m && m._start ? dayjs(m._start) : null
  if (!d) return '—'
  const pad = n => String(n).padStart(2, '0')
  return d.isSame(dayjs(), 'day')
    ? `${pad(d.hour())}:${pad(d.minute())}`
    : d.format('ddd')
}

// 网盘: 最近上传 + 存储配额 + 本周/24h 计数
const fetchDrive = async () => {
  try {
    const [filesRes, quotaRes] = await Promise.all([
      axios.get('/api/v1/drive/files', { params: { page: 1, page_size: 50 } }),
      axios.get('/api/v1/drive/storage-quota').catch(() => null),
    ])
    const items = (filesRes.data?.items || []).slice()
    // 2026-11-10: created_at 是 naive UTC 串, dayjs(串) 按本地解析做排序——
    // 所有条目同一口径, 排序结果不受影响, 但统一 parseDbDate 消除歧义
    items.sort((a, b) => (parseDbDate(b.created_at) || 0) - (parseDbDate(a.created_at) || 0))
    driveFiles.value = items
    driveQuota.value = quotaRes?.data || null
  } catch (e) { console.error('获取网盘数据失败:', e) }
}
const driveUsedGB = computed(() => {
  const used = driveQuota.value?.used_bytes
  return used ? (used / Math.pow(1024, 3)).toFixed(1) : '—'
})
// 2026-12-18: 卷首速览的跳转 —— 通过 TaskView 暴露的 focusFilter 改筛选，
// 保证「点逾期」看到的就是任务区同一份筛选状态，不另存一份。
// overdueOnly 只镜像 TaskView 回传的真实状态（filter-change），不是独立开关。
const taskViewRef = ref(null)
const overdueOnly = ref(false)
const onTaskFilterChange = ({ overdue }) => { overdueOnly.value = overdue }
const toggleOverdueTasks = () => {
  taskViewRef.value?.focusFilter({ overdue: !overdueOnly.value })
}
const driveFileCount = computed(() => driveQuota.value?.file_count ?? '—')
const driveWeekNew = computed(() =>
  driveFiles.value.filter(f => f.created_at && dayjs(f.created_at).isAfter(dayjs().subtract(7, 'day'))).length
)
const drive24h = computed(() =>
  driveFiles.value.filter(f => f.created_at && dayjs(f.created_at).isAfter(dayjs().subtract(1, 'day'))).length
)


const fetchDashboardStats = async () => {
  try {
    // 2026-09-03 修复: /api/v1/dashboard/summary 返回【平铺】三字段,
    //   而模板一直读 dashboardData.summary.* (嵌套) → 恒 undefined, 统计卡全 0.
    //   (8/28 那次 stats→summary 只改了 URL, 没对齐数据形状)
    const res = await axios.get('/api/v1/dashboard/summary')
    const s = res.data || {}
    dashboardData.value = { summary: s }
    const done = Number(s.done_tasks) || 0
    const xp = done * 20
    groupPetStats.value = { total_xp: xp, level: calcLevel(xp, GROUP_LEVELS).level, tasks_completed: done }
  } catch (e) { console.error('获取仪表盘数据失败:', e) }
  loadingStats.value = false
}

const fetchInProgressTasks = async () => {
  try {
    const res = await axios.get('/api/v1/tasks', { params: { page_size: 100 } })
    const allTasks = (res.data.items || []).filter(t => t.status !== 'done')
    allTasks.sort((a, b) => {
      const aUnassigned = !a.assignee_id ? 0 : 1
      const bUnassigned = !b.assignee_id ? 0 : 1
      if (aUnassigned !== bUnassigned) return aUnassigned - bUnassigned
      const priorityOrder = { high: 3, medium: 2, low: 1 }
      const pDiff = (priorityOrder[b.priority] || 0) - (priorityOrder[a.priority] || 0)
      if (pDiff !== 0) return pDiff
      if (!a.due_date && !b.due_date) return 0
      if (!a.due_date) return 1
      if (!b.due_date) return -1
      return (parseDbDate(a.due_date) || 0) - (parseDbDate(b.due_date) || 0)
    })
    inProgressTasks.value = allTasks
  } catch (e) { console.error('获取进行中任务失败:', e) }
  loadingCards.value = false
}

// 2026-11-10 时区收口: due_date 是 naive UTC 串, 必须显式按 UTC 解析再比本地 now
// (原 dayjs(串) 把 UTC 00-08 点的截止算成前一天已逾期, 多报一天的逾期)
const isOverdue = (date) => {
  if (!date) return false
  const d = parseDbDate(date)
  return d ? dayjs(d).isBefore(dayjs()) : false
}

onMounted(() => {
  updateTime()
  clockTimer = setInterval(updateTime, 1000)
  fetchDashboardStats()
  fetchInProgressTasks()
  fetchMeetings()
  fetchDrive()
  memberStore.refreshMembers()
})
</script>

<style scoped>
/* ==========================================================================
 * 仪表盘 v3（2026-12-18）—— 原生对齐「课题组网盘」工作台语言
 *
 * 不再沿用旧的「报纸档案」皮肤（纸面底 + 硬阴影 + 衬线标题 + 草线装饰）。
 * 底色、卡片、描边、主色、渐变、阴影、圆角全部在根节点定义，
 * 取值直接对齐 DesktopDriveView 的 .drive-workbench token 块：
 *   底 #f4f2ea / 卡 #fbf9f3 / 线 #E5E1D8 / 墨 #151e28 / 主色 #0E766E
 *   CTA 渐变 linear-gradient(135deg,#0E766E,#12897C)，圆角 3px。
 * 任务区（TaskView）吃同一组 --color-* 变量，因此嵌进来即同肤。
 * ========================================================================== */

.dash-page {
  /* ---- 工作台令牌（与网盘页同源，原生定义而非覆盖层） ---- */
  --dash-paper: #f4f2ea;
  --dash-card: #fbf9f3;
  --dash-line: #e5e1d8;
  --dash-line-soft: #ece9e0;
  --dash-ink: #151e28;
  --dash-ink-regular: #333d49;
  --dash-ink-secondary: #4a5563;
  --dash-primary: #0e766e;
  --dash-primary-dark: #0b5d56;
  --dash-primary-bg: rgba(14, 118, 110, 0.09);
  --dash-primary-border: rgba(14, 118, 110, 0.35);
  --dash-cta: linear-gradient(135deg, #0e766e 0%, #12897c 100%);
  --dash-shadow-cta: 0 4px 20px rgba(14, 118, 110, 0.24);
  --dash-danger: #c0562f;
  --dash-on-primary: var(--el-color-white, #fff);
  --dash-radius: 3px;
  --dash-gap: 16px;
  --dash-mono: ui-monospace, 'SF Mono', 'Cascadia Mono', Consolas, monospace;

  /* ---- 作用域重映射：让嵌入的任务区 / Element Plus 同肤 ---- */
  --color-primary: var(--dash-primary);
  --color-primary-dark: var(--dash-primary-dark);
  --color-primary-bg: var(--dash-primary-bg);
  --color-primary-border: var(--dash-primary-border);
  --el-color-primary: var(--dash-primary);
  --color-bg-page: var(--dash-paper);
  --color-bg-card: var(--dash-card);
  --color-border: var(--dash-line);
  --color-border-light: var(--dash-line-soft);
  --color-text-primary: var(--dash-ink);
  --color-text-regular: var(--dash-ink-regular);
  --color-text-secondary: var(--dash-ink-secondary);

  min-height: 100%;
  background: var(--dash-paper);
  color: var(--dash-ink);
  padding: 0 0 48px;
  font-size: 14px;
  line-height: 1.6;
}

/* ── 顶部工具栏（对齐网盘 .drive-toolbar：单行、10px 上下、细线分隔） ── */
.dash-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  padding: 10px 24px;
  background: var(--dash-card);
  border-bottom: 1px solid var(--dash-line);
}
.dash-toolbar-left { display: flex; align-items: center; gap: 12px; min-width: 0; }
.dash-mark {
  display: grid;
  place-items: center;
  width: 28px;
  height: 28px;
  border-radius: var(--dash-radius);
  background: var(--dash-primary-bg);
  color: var(--dash-primary);
  flex-shrink: 0;
}
.dash-title-block { min-width: 0; }
.dash-title {
  margin: 0;
  font-size: 17px;
  font-weight: 600;
  line-height: 1.3;
  color: var(--dash-ink);
}
.dash-subtitle {
  margin: 2px 0 0;
  font-size: 12px;
  color: var(--dash-ink-secondary);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.dash-toolbar-right { display: flex; align-items: center; gap: 8px; flex-shrink: 0; }

/* ── 按钮：次级为纸卡描边，主操作为墨绿渐变 ── */
.dash-btn {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  height: 34px;
  padding: 0 14px;
  border: 1px solid var(--dash-line);
  border-radius: var(--dash-radius);
  background: var(--dash-card);
  color: var(--dash-ink-regular);
  font-size: 13px;
  font-family: inherit;
  cursor: pointer;
  transition: background 0.15s ease, border-color 0.15s ease, color 0.15s ease;
}
.dash-btn:hover {
  background: var(--dash-primary-bg);
  border-color: var(--dash-primary-border);
  color: var(--dash-primary);
}
.dash-btn--cta {
  border-color: transparent;
  background: var(--dash-cta);
  color: var(--dash-on-primary);
  box-shadow: var(--dash-shadow-cta);
}
.dash-btn--cta:hover {
  background: var(--dash-cta);
  border-color: transparent;
  color: var(--dash-on-primary);
  filter: brightness(1.05);
}

/* ── 主体容器 ── */
.dash-body { padding: 20px 24px 0; display: flex; flex-direction: column; gap: 20px; }

/* ── 概览统计条：白卡 + 1px 描边 + 分隔线，与网盘详情条同构 ── */
.dash-overview {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 12px;
}
.dash-stat {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 14px 16px;
  background: var(--dash-card);
  border: 1px solid var(--dash-line);
  border-radius: var(--dash-radius);
  text-align: left;
  font: inherit;
  color: inherit;
}
.dash-stat-label {
  font-size: 12px;
  color: var(--dash-ink-secondary);
  letter-spacing: 0.02em;
}
.dash-stat-value {
  font-family: var(--dash-mono);
  font-size: 28px;
  font-weight: 600;
  line-height: 1.1;
  font-variant-numeric: tabular-nums;
  color: var(--dash-ink);
}
.dash-stat-value em {
  margin-left: 4px;
  font-family: inherit;
  font-style: normal;
  font-size: 12px;
  font-weight: 400;
  color: var(--dash-ink-secondary);
}
.dash-stat-value.hot { color: var(--dash-danger); }
.dash-stat-foot {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 12px;
  font-size: 12px;
  color: var(--dash-ink-secondary);
  border-top: 1px dashed var(--dash-line);
  padding-top: 8px;
}
.dash-stat-foot .hot { color: var(--dash-danger); font-weight: 600; }
.dash-stat-meeting {
  max-width: 100%;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.dash-stat--action { cursor: pointer; transition: border-color 0.15s ease, background 0.15s ease; }
.dash-stat--action:hover { border-color: var(--dash-primary-border); background: var(--dash-primary-bg); }
.dash-stat--action.is-active {
  border-color: var(--dash-primary);
  background: var(--dash-primary-bg);
}
.dash-stat--action.is-active .dash-stat-label { color: var(--dash-primary-dark); font-weight: 600; }

/* ── 区块标题 ── */
.dash-section { display: flex; flex-direction: column; gap: 10px; }
.dash-section-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 12px;
  padding-bottom: 8px;
  border-bottom: 1px solid var(--dash-line);
}
.dash-section-head h2 {
  margin: 0;
  font-size: 15px;
  font-weight: 600;
  color: var(--dash-ink);
}
.dash-section-meta { font-size: 12px; color: var(--dash-ink-secondary); }

/* 任务区：去掉其自带的大标题与内边距，直接融进当前卡片体系 */
.dash-task-embed :deep(.page-container) { padding: 0; max-width: none; }
.dash-task-embed :deep(.task-view) { background: transparent; padding: 0; border-radius: 0; }
/* 全局 paper-theme 用写死的 #174a9e 压 primary 按钮，绕过了页面级主色。
   这里只在仪表盘作用域内把它拉回本页的墨绿，影响面严格限于这一页。 */
/* 必须带 !important：全局规则是 `html .el-button--primary:not(...){...!important}`，
   不加则优先级输给全局，仪表盘里的主按钮仍是蓝色。 */
.dash-page :deep(.el-button--primary:not(.is-text):not(.is-link):not(.is-plain)) {
  background-color: var(--dash-primary) !important;
  border-color: var(--dash-primary) !important;
}
.dash-page :deep(.el-button--primary:not(.is-text):not(.is-link):not(.is-plain):hover) {
  background-color: var(--dash-primary-dark) !important;
  border-color: var(--dash-primary-dark) !important;
}
.dash-task-embed :deep(.filter-card),
.dash-task-embed :deep(.task-list-card) {
  border-radius: var(--dash-radius);
  border: 1px solid var(--dash-line);
  box-shadow: none;
  background: var(--dash-card);
}

@media (max-width: 1100px) {
  .dash-overview { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
@media (max-width: 720px) {
  .dash-toolbar { flex-direction: column; align-items: stretch; padding: 12px 16px; }
  .dash-toolbar-right { flex-wrap: wrap; }
  .dash-body { padding: 16px 16px 0; }
  .dash-overview { grid-template-columns: 1fr; }
}
</style>

<style>
/* 暗色：同一套工作台令牌换成夜间纸（与网盘页暗色同族） */
[data-theme="dark"] .dash-page {
  --dash-paper: #12191d;
  --dash-card: #172126;
  --dash-line: #263740;
  --dash-line-soft: #2c3f49;
  --dash-ink: #e2ecea;
  --dash-ink-regular: #c3cdc7;
  --dash-ink-secondary: #8ba4a0;
  --dash-primary: #35c2a4;
  --dash-primary-dark: #4ad0b4;
  --dash-primary-bg: rgba(53, 194, 164, 0.1);
  --dash-primary-border: rgba(53, 194, 164, 0.35);
  --dash-cta: linear-gradient(135deg, #198e83 0%, #23a795 100%);
  --dash-shadow-cta: 0 4px 20px rgba(0, 0, 0, 0.4);
  --dash-danger: #ff8a6b;
}
</style>
