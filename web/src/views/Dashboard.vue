<template>
  <div class="dashboard dashboard-dossier">
    <!-- ═══ 卷首 · DAILY BRIEF ═══ -->
    <section class="hero slide-down-fade">
      <div class="hero-label">DAILY BRIEF · 卷首语</div>
      <div class="hero-body">
        <div class="hero-main">
          <h1 class="hero-greeting">{{ greeting }}，{{ username }}</h1>
          <div class="hero-meta">
            <span>{{ currentDate }}</span>
            <span class="hero-meta-sep">·</span>
            <span>{{ currentTime }}</span>
          </div>
        </div>

        <div class="hero-side">
          <div class="hero-actions">
            <el-button class="dbtn dbtn--solid" size="large" @click="$router.push('/chat')">
              <el-icon><ChatDotRound /></el-icon>
              开始对话
            </el-button>
          </div>

          <!-- 2026-12-18: 卷首右侧原本只有一颗按钮，整块留白。
               改为「今日速览」提示条，把逾期 / 今日到期 / 本周会议 / 网盘四件事接到卷首，
               用户首屏即可判断今天要先处理什么。
               ⚠️ 只有「逾期」是任务区真实存在的筛选（后端 ?overdue=true）；
               「今日到期」后端没有对应筛选，做成只读展示条，不假装能筛选。 -->
          <div v-if="!loadingCards" class="hero-tips" aria-label="今日速览">
            <button
              class="hero-tip"
              :class="overdueCount > 0 ? 'tip--danger' : 'tip--ok'"
              type="button"
              :aria-pressed="overdueOnly"
              :title="overdueOnly ? '点击恢复显示全部进行中任务' : '点击只看逾期任务'"
              @click="toggleOverdueTasks"
            >
              <span class="tip-mark">{{ overdueCount > 0 ? '!' : '✓' }}</span>
              <span><b>{{ overdueCount }}</b> 逾期任务<em v-if="overdueOnly" class="tip-state">只看</em></span>
            </button>
            <div
              class="hero-tip hero-tip--static"
              :class="todayDueCount > 0 ? 'tip--ok' : 'tip--quiet'"
            >
              <span class="tip-mark">◷</span>
              <span><b>{{ todayDueCount }}</b> 今日到期</span>
            </div>
            <button class="hero-tip tip--quiet" type="button" @click="$router.push('/meetings')">
              <span class="tip-mark">§</span>
              <span><b>{{ weekMeetings }}</b> 本周会议</span>
            </button>
            <button class="hero-tip tip--quiet" type="button" @click="$router.push('/drive')">
              <span class="tip-mark">▤</span>
              <span><b>{{ driveUsedGB }}</b> GB 网盘</span>
            </button>
          </div>

          <!-- 🐰 兔子角: 独立纵向区间, 气泡在按钮下方留出, 不再压到操作区 -->
          <div class="hero-pets">
            <div class="pet-slot">
              <DashboardPet
                type="personal"
                :username="userStore.username"
                :overdue-count="summary?.overdue_tasks ?? 0"
                :in-progress-count="summary?.in_progress_tasks ?? 0"
                :total-tasks="summary?.total_tasks ?? 0"
                :y-min="70"
                :y-max="92"
              />
            </div>
            <div class="pet-slot">
              <DashboardPet
                type="group"
                :username="userStore.username"
                :total-tasks="summary?.done_tasks ?? 0"
                :group-xp="groupPetStats.total_xp"
                :group-level="groupPetStats.level"
                :y-min="70"
                :y-max="92"
              />
            </div>
          </div>
        </div>
      </div>
      <!-- 草地基线 -->
      <div class="hero-ground">
        <span class="grass" v-for="i in 7" :key="i" :style="{ left: (6 + i * 13) + '%' }">🌿</span>
      </div>
    </section>

    <!-- ═══ 三模块卡: 任务 / 会议 / 网盘 (批次⑩.79 方案 A 三列平衡) ═══ -->
    <div class="tri-grid">
      <!-- 任务 -->
      <div class="card tri-card fade-slide-up stagger-1">
        <div class="card-head">
          <h2 class="card-title"><span class="sec-no">§</span> 任务</h2>
          <div class="card-head-right">
            <span class="card-count mono">TASKS</span>
          </div>
        </div>
        <div class="kpi-body">
          <div v-if="loadingCards" class="sk tri-skel-line"></div>
          <template v-else>
            <div class="kpi-big mono">{{ inProgressTasks.length }}<span class="kpi-unit">进行中</span></div>
            <div class="kpi-ring">
              <div class="kr"><div class="n hot">{{ overdueCount }}</div><div class="l">逾期</div></div>
              <div class="kr"><div class="n">{{ todayDueCount }}</div><div class="l">今日到期</div></div>
              <div class="kr"><div class="n">{{ summary?.done_tasks ?? 0 }}</div><div class="l">已完成</div></div>
            </div>
          </template>
        </div>
      </div>
      <!-- 会议 -->
      <div class="card tri-card fade-slide-up stagger-2">
        <div class="card-head">
          <h2 class="card-title"><span class="sec-no">§</span> 会议</h2>
          <div class="card-head-right">
            <span class="card-count mono">MEETINGS</span>
            <button class="view-all" @click="$router.push('/meetings')">会议 →</button>
          </div>
        </div>
        <div class="kpi-body">
          <div v-if="loadingCards" class="sk tri-skel-line"></div>
          <template v-else>
            <div class="kpi-big mono">{{ weekMeetings }}<span class="kpi-unit">本周场次</span></div>
            <div class="kpi-ring">
              <div class="kr" v-for="m in upcomingMeetings" :key="m.id">
                <div class="n">{{ fmtMeetingTime(m) }}</div>
                <div class="l">{{ m.title }}</div>
              </div>
              <div class="kr" v-if="!upcomingMeetings.length"><div class="l">暂无安排</div></div>
            </div>
          </template>
        </div>
      </div>
      <!-- 网盘 -->
      <div class="card tri-card fade-slide-up stagger-3">
        <div class="card-head">
          <h2 class="card-title"><span class="sec-no">§</span> 网盘</h2>
          <div class="card-head-right">
            <span class="card-count mono">DRIVE</span>
            <button class="view-all" @click="$router.push('/drive')">网盘 →</button>
          </div>
        </div>
        <div class="kpi-body">
          <div v-if="loadingCards" class="sk tri-skel-line"></div>
          <template v-else>
            <!-- 2026-11-12 主指挥拍板「去掉配额显示」: 只留真实已用容量, 不再写 / 10GB 上限 -->
            <div class="kpi-big mono">{{ driveUsedGB }}<span class="kpi-unit"> GB 已用</span></div>
            <div class="kpi-ring">
              <div class="kr"><div class="n">{{ driveWeekNew }}</div><div class="l">本周新增</div></div>
              <div class="kr"><div class="n">{{ drive24h }}</div><div class="l">最近 24h</div></div>
              <div class="kr"><div class="n">{{ driveFileCount }}</div><div class="l">全库文件</div></div>
            </div>
          </template>
        </div>
      </div>
    </div>

    <!-- ═══ 任务管理 (批次⑩.80 完整迁入 — 侧栏任务管理入口指向本页) ═══ -->
    <div class="tv-embed">
      <TaskView ref="taskViewRef" embedded @filter-change="onTaskFilterChange" />
    </div>
  </div>
</template>

<script setup>
import { ref, computed, onMounted, onUnmounted } from 'vue'
import { ChatDotRound } from '@element-plus/icons-vue'
import axios from 'axios'
import dayjs from 'dayjs'
import { parseDbDate } from '@/utils/format'
import { useMemberStore } from '@/stores/member'
import { useUserStore } from '@/stores/user'
import TaskView from './TaskView.vue'
import DashboardPet from '@/components/DashboardPet.vue'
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
/* ═══ A · 档案页首 DASHBOARD DOSSIER — 与设置页/对话页同族 (2026-09) ═══ */
.dashboard-dossier {
  --paper: #f4f6f4;
  --card: #fdfefc;
  --ink: #16232a;
  --teal: #0e766e;
  --teal-soft: #198e83;
  --coral: #ef7256;
  --line: #cdd8d4;
  --line-dash: #b9c9c5;
  --muted: #5f6f6b;
  --shadow-ink: rgba(22, 35, 42, 0.12);
  --font-serif: 'Noto Serif SC', 'Songti SC', 'SimSun', serif;
  --font-mono: Consolas, 'SFMono-Regular', 'Courier New', monospace;

  min-height: 100%;
  background: var(--paper);
  color: var(--ink);
  font-size: 14px;
  line-height: 1.6;
  max-width: 1400px;
  padding: 8px 4px 60px;
}

.mono { font-family: var(--font-mono); }

/* ── 卷首卡 ─────────────────────────────── */
.hero {
  position: relative;
  background: var(--card);
  border: 1.5px solid var(--ink);
  border-radius: 6px;
  box-shadow: 5px 5px 0 var(--shadow-ink);
  padding: 30px 34px 34px;
  margin-bottom: 26px;
  overflow: visible;
}
.hero-label {
  position: absolute; top: -10px; left: 26px;
  background: var(--paper); padding: 0 10px;
  font-family: var(--font-mono); font-size: 9.5px; letter-spacing: 0.3em;
  color: var(--teal);
}
.hero-body { display: flex; justify-content: space-between; align-items: flex-start; gap: 28px; }
.hero-main { max-width: 580px; }
.hero-greeting {
  font-family: var(--font-serif);
  font-size: clamp(26px, 2.8vw, 34px); font-weight: 900;
  letter-spacing: 0.02em; margin: 0 0 6px;
}
.hero-meta {
  font-family: var(--font-mono); font-size: 12px; letter-spacing: 0.12em;
  color: var(--muted); margin-bottom: 14px;
}
.hero-meta-sep { margin: 0 8px; color: var(--line-dash); }
/* 2026-12-18: 卷首右侧速览 —— 2×2 网格，宽度与按钮组对齐，填补原空白 */
.hero-tips {
  display: grid;
  grid-template-columns: repeat(2, minmax(148px, 1fr));
  gap: 8px;
  margin-top: 14px;
  width: 100%;
}
.hero-tip {
  display: inline-flex; align-items: center; gap: 8px;
  font-size: 13px; color: var(--muted);
  border: 1px dashed var(--line-dash); border-radius: 3px;
  padding: 7px 12px; background: transparent;
  cursor: pointer;
  font-family: inherit;
  text-align: left;
  transition: background 0.15s ease, border-color 0.15s ease;
}
.hero-tip:hover { background: rgba(14, 118, 110, 0.06); border-color: var(--teal); }
/* 只读提示条：没有可执行动作，不显示 hover / 手型，避免让人以为能点 */
.hero-tip--static { cursor: default; }
.hero-tip--static:hover { background: transparent; border-color: var(--line-dash); }
.tip-state {
  margin-left: 6px; padding: 0 5px;
  font-style: normal; font-size: 10px;
  border: 1px solid currentColor; border-radius: 2px;
  opacity: 0.85;
}
.hero-tip b { font-family: var(--font-mono); font-size: 14px; }
.tip-mark {
  display: inline-grid; place-items: center;
  width: 16px; height: 16px; border-radius: 50%;
  font-family: var(--font-mono); font-size: 10px; font-weight: 700;
}
.tip--danger { color: var(--coral); border-color: var(--coral); }
.tip--danger b { color: var(--coral); }
.tip--danger .tip-mark { background: var(--coral); color: var(--card); }
.tip--ok { color: var(--teal); border-color: rgba(14, 118, 110, 0.5); }
.tip--ok b { color: var(--teal); }
.tip--ok .tip-mark { background: var(--teal); color: var(--card); }
.tip--quiet .tip-mark { background: var(--muted); color: var(--card); }

.hero-side { display: flex; flex-direction: column; align-items: flex-end; gap: 0; flex: 0 0 340px; max-width: 340px; }
.hero-actions { display: flex; gap: 12px; z-index: 5; position: relative; }

/* ── 兔子角 ─────────────────────────────── */
.hero-pets {
  position: relative;
  display: flex; justify-content: flex-end;
  width: 100%;
  margin-top: 40px;      /* 预留气泡上升空间, 气泡不撞按钮 */
  min-height: 112px;
}
.pet-slot { position: relative; width: 128px; height: 112px; transform: scale(0.82); transform-origin: bottom center; }
.hero-ground {
  position: absolute; left: 0; right: 0; bottom: 0; height: 20px;
  background: linear-gradient(to top, rgba(129, 199, 132, 0.28), transparent);
  border-radius: 0 0 5px 5px;
  pointer-events: none; overflow: hidden;
}
.grass { position: absolute; bottom: 2px; font-size: 11px; opacity: 0.75; animation: pet-grass-sway 3s var(--ease-in-out) infinite; }

@media (max-width: 900px) {
  .hero { padding: 24px 20px 30px; }
  .hero-body { flex-direction: column; align-items: stretch; }
  .hero-side { align-items: flex-start; }
  .hero-pets { justify-content: center; min-height: 130px; }
  .pet-slot { width: 110px; height: 130px; }
}

/* ── 统计三卡 ───────────────────────────── */
.stat-grid { display: grid; grid-template-columns: repeat(3, 1fr); gap: 18px; margin-bottom: 26px; }
@media (max-width: 720px) { .stat-grid { grid-template-columns: 1fr; } }

.stat-card {
  position: relative;
  background: var(--card);
  border: 1.5px solid var(--ink);
  border-radius: 6px;
  box-shadow: 4px 4px 0 var(--shadow-ink);
  padding: 20px 22px 16px;
  transition: transform 0.18s ease, box-shadow 0.18s ease;
}
.stat-card.clickable { cursor: pointer; }
.stat-card:hover { transform: translate(-1px, -2px); box-shadow: 6px 6px 0 var(--shadow-ink); }
.stat-label {
  position: absolute; top: -9px; left: 18px;
  background: var(--paper); padding: 0 8px;
  font-family: var(--font-mono); font-size: 9px; letter-spacing: 0.28em; color: var(--muted);
}
.stat-name { font-family: var(--font-serif); font-size: 14px; font-weight: 700; color: var(--muted); margin-bottom: 2px; }
.stat-value {
  font-family: var(--font-mono); font-size: 46px; font-weight: 700; line-height: 1.15;
  font-variant-numeric: tabular-nums;
}
.stat-value--teal { color: var(--teal); }
.stat-value--green { color: var(--raw-3d7a3d); }
.stat-value--coral { color: var(--coral); }
.stat-rule { border-top: 1px dashed var(--line-dash); margin: 10px 0 8px; }
.stat-hint { font-size: 12px; color: var(--muted); }
.stat-card--danger { border-style: dashed; }
.stat-card--danger.has-danger { border: 1.5px solid var(--coral); }
.stamp {
  position: absolute; right: 16px; top: 34px;
  border: 2px solid var(--coral); color: var(--coral);
  font-family: var(--font-serif); font-weight: 900; font-size: 13px; letter-spacing: 0.14em;
  padding: 4px 10px; border-radius: 3px;
  transform: rotate(8deg);
  opacity: 0.85;
}

/* 骨架 */
.stat-card.is-skeleton { border-style: dashed; box-shadow: none; }
.sk { background: linear-gradient(90deg, var(--line) 25%, var(--paper) 50%, var(--line) 75%); background-size: 200% 100%; animation: dossier-shimmer 1.2s infinite; border-radius: 3px; }
.sk-label { width: 46%; height: 14px; margin-bottom: 16px; }
.sk-num { width: 40%; height: 40px; }
.sk-hint { width: 60%; height: 10px; margin-top: 16px; }
.sk-avatar { width: 30px; height: 30px; border-radius: 50%; }
.sk-line { height: 14px; }
@keyframes dossier-shimmer { 0% { background-position: 200% 0; } 100% { background-position: -200% 0; } }

/* ── 任务卡 ─────────────────────────────── */
.card {
  background: var(--card);
  border: 1.5px solid var(--ink);
  border-radius: 6px;
  box-shadow: 5px 5px 0 var(--shadow-ink);
  padding: 0 0 14px;
}
.card-head {
  display: flex; justify-content: space-between; align-items: baseline; gap: 14px;
  padding: 18px 24px 12px;
  border-bottom: 1.5px solid var(--ink);
  margin-bottom: 6px;
  flex-wrap: wrap;
}
.card-title { font-family: var(--font-serif); font-size: 17px; font-weight: 900; letter-spacing: 0.04em; margin: 0; }
.sec-no { color: var(--teal); font-weight: 900; margin-right: 4px; }
.card-head-right { display: flex; align-items: baseline; gap: 14px; }
.card-count { font-size: 10px; letter-spacing: 0.16em; color: var(--muted); }
.view-all {
  background: none; border: none; cursor: pointer; padding: 0;
  font-family: var(--font-mono); font-size: 12px; letter-spacing: 0.06em;
  color: var(--teal);
  border-bottom: 1px dashed transparent;
  transition: border-color 0.15s ease;
}
.view-all:hover { border-bottom-color: var(--teal); }

.task-groups { display: flex; flex-direction: column; gap: 14px; padding: 8px 24px 8px; }

.task-group { border: 1px solid var(--line); border-radius: 4px; background: transparent; overflow: hidden; }
.group-head {
  display: flex; align-items: center; gap: 12px;
  padding: 10px 14px;
  background: linear-gradient(to right, rgba(14, 118, 110, 0.05), transparent 70%);
  border-bottom: 1px dashed var(--line-dash);
  cursor: pointer; user-select: none;
}
.group-head:hover { background: rgba(14, 118, 110, 0.09); }
.monogram {
  display: inline-grid; place-items: center; flex-shrink: 0;
  width: 30px; height: 30px; border-radius: 50%;
  background: var(--teal); color: var(--card);
  font-family: var(--font-serif); font-size: 13px; font-weight: 900;
  overflow: hidden;
}
.monogram img { width: 100%; height: 100%; object-fit: cover; }
.group-name { font-weight: 600; font-size: 14px; }
.group-count { font-size: 10.5px; letter-spacing: 0.12em; color: var(--muted); margin-left: 2px; }
.collapse-icon { margin-left: auto; transition: transform 0.2s ease; color: var(--muted); }
.collapse-icon.collapsed { transform: rotate(-90deg); }
.unassigned-group .monogram { background: var(--coral); }

.group-body { display: flex; flex-direction: column; }
.task-row {
  display: flex; align-items: center; gap: 14px;
  padding: 11px 14px;
  border-bottom: 1px dashed var(--line);
  transition: background 0.12s ease;
}
.task-row:last-child { border-bottom: none; }
.task-row:hover { background: rgba(14, 118, 110, 0.04); }
.task-row.overdue { background: rgba(239, 114, 86, 0.05); }
.task-main { flex: 1; min-width: 0; }
.task-title {
  font-size: 14px; color: var(--ink); margin-bottom: 4px;
  white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
}
.task-chips { display: flex; gap: 6px; flex-wrap: wrap; }
.chip {
  font-family: var(--font-mono); font-size: 10px; letter-spacing: 0.08em;
  border: 1px solid var(--line-dash); border-radius: 2px;
  padding: 1px 7px; color: var(--muted); background: transparent;
}
.chip--p-high { border-color: var(--coral); color: var(--coral); }
.chip--p-medium { border-color: var(--teal); color: var(--teal); }
.chip--p-low { color: var(--muted); }
.chip--status { border-color: var(--teal-soft); color: var(--teal-soft); }
.chip--meeting { border-style: dashed; border-color: var(--coral); color: var(--coral); }

.task-due {
  font-size: 11.5px; color: var(--muted); letter-spacing: 0.04em;
  flex-shrink: 0; min-width: 78px; text-align: right;
  display: flex; align-items: center; justify-content: flex-end; gap: 4px;
}
.task-due.overdue { color: var(--coral); font-weight: 700; }
.due-mark {
  display: inline-grid; place-items: center; width: 14px; height: 14px;
  border-radius: 50%; background: var(--coral); color: var(--card); font-size: 9px;
}
.task-actions { display: flex; gap: 8px; flex-shrink: 0; align-items: center; }
.act {
  cursor: pointer; font-size: 12px; letter-spacing: 0.05em;
  border-radius: 12px; padding: 4px 12px;
  transition: background 0.14s ease, color 0.14s ease;
}
.act--done {
  background: transparent; border: 1.5px solid var(--teal); color: var(--teal);
  font-weight: 600;
}
.act--done:hover { background: var(--teal); color: var(--card); }
.act--edit { background: none; border: none; color: var(--muted); font-family: var(--font-mono); font-size: 11px; }
.act--edit:hover { color: var(--ink); }

.empty-state { display: flex; justify-content: center; align-items: center; padding: 40px 0; }
.task-group.is-skeleton { border: 1px dashed var(--line-dash); box-shadow: none; }
.task-group.is-skeleton .group-head { display: flex; }

/* 对话框: 档案风按钮覆盖 (对齐全站 :root 按钮覆盖优先级) */
.dashboard.dashboard-dossier .dossier-dialog .el-button--primary,
.dashboard.dashboard-dossier .hero-actions .el-button--primary.dbtn--solid {
  background: var(--teal) !important;
  border-color: var(--teal) !important;
  color: var(--card) !important;
  font-family: var(--font-serif);
  letter-spacing: 0.06em;
  box-shadow: 3px 3px 0 var(--shadow-ink);
}
.dashboard.dashboard-dossier .hero-actions .dbtn--solid:hover { background: var(--teal-soft) !important; border-color: var(--teal-soft) !important; }
.dashboard.dashboard-dossier .hero-actions .dbtn--line {
  background: transparent !important;
  border: 1.5px dashed var(--ink) !important;
  color: var(--ink) !important;
  font-family: var(--font-serif);
  letter-spacing: 0.06em;
}
.dashboard.dashboard-dossier .hero-actions .dbtn--line:hover { border-style: solid !important; background: rgba(14, 118, 110, 0.06) !important; }
.dashboard.dashboard-dossier .hero-actions .dbtn { border-radius: 3px; height: 44px; }

/* ── 批次⑩.79 方案 A: 三模块卡 ─────────────── */
.tri-grid { display: grid; grid-template-columns: repeat(3, 1fr); gap: 18px; margin-bottom: 26px; }
@media (max-width: 900px) { .tri-grid { grid-template-columns: 1fr; } }
/* 2026-12-18: 三卡原为 42px 大数字 + 三等分环形，空卡（会议 0 / 网盘 0.0GB）
   也被等宽硬撑成 221px 高，视觉很空。改为「主数字一行 + 辅助一行」的紧凑卡：
   主数字降到 32px，辅助项改为左对齐一行文字，卡高随内容收缩。 */
.tri-card { padding-bottom: 0; }
.tri-card .card-head { padding: 12px 18px 8px; border-bottom-width: 1px; margin-bottom: 0; }
.kpi-body { padding: 12px 18px 14px; display: flex; align-items: baseline; gap: 14px; flex-wrap: wrap; }
.kpi-big {
  font-family: var(--font-mono); font-size: 32px; font-weight: 700; line-height: 1;
  font-variant-numeric: tabular-nums; color: var(--teal);
}
.kpi-unit { font-family: var(--font-serif); font-size: 12px; color: var(--muted); margin-left: 6px; }
.kpi-ring {
  display: flex; align-items: baseline; gap: 16px;
  margin: 0; padding: 0; border: 0;
  flex-wrap: wrap;
}
.kr { display: flex; align-items: baseline; gap: 5px; text-align: left; min-width: 0; }
.kr .n { font-family: var(--font-mono); font-size: 14px; font-weight: 700; color: var(--ink); }
.kr .n.hot { color: var(--coral); }
.kr .l { font-size: 11px; color: var(--muted); letter-spacing: .04em; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; max-width: 160px; }
.tri-skel-line { height: 30px; }

/* ── 批次⑩.80 任务管理完整迁入 (tv-embed) ─────────────── */
.tv-embed :deep(.page-container) { padding: 0; max-width: none; }
.tv-embed :deep(.task-view) { --dg-shadow: rgba(22, 35, 42, 0.1); }

/* ── 批次⑩.81 创建任务按钮 — 用户选型 C 墨黑实心 (墨线印章) ── */
/* !important 压制 variables.css 的 :root AA 规则; dark 模式沿用全站 primary 变墨青的既有约定 */
.tv-embed :deep(.create-task-btn) {
  background: var(--ink) !important;
  border: 1.5px solid var(--ink) !important;
  color: var(--paper) !important;
  border-radius: 3px;
  font-family: var(--font-serif);
  font-weight: 600;
  letter-spacing: 0.08em;
  box-shadow: 3px 3px 0 var(--shadow-ink);
  transition: all 0.15s ease-out;
}
.tv-embed :deep(.create-task-btn:hover) {
  background: var(--raw-24363f) !important;
  border-color: #24363f !important;
  transform: translate(-1px, -1px);
  box-shadow: 4px 4px 0 var(--shadow-ink);
}
.tv-embed :deep(.create-task-btn:active) {
  transform: translate(1px, 1px);
  box-shadow: 1px 1px 0 var(--shadow-ink);
}
</style>

<!-- dark 换墨盘 (与 SettingsView 同变量族) -->
<style>
[data-theme="dark"] .dashboard-dossier {
  --paper: #12191d;
  --card: #172126;
  --ink: #e2ecea;
  --teal: #35c2a4;
  --teal-soft: #4ad0b4;
  --coral: #ff8a6b;
  --line: #263740;
  --line-dash: #31454f;
  --muted: #8ba4a0;
  --shadow-ink: rgba(0, 0, 0, 0.45);
}
[data-theme="dark"] .dashboard-dossier .stat-value--green { color: var(--raw-7ac07a); }
[data-theme="dark"] .dashboard-dossier .hero-ground { background: linear-gradient(to top, rgba(53, 194, 164, 0.12), transparent); }
[data-theme="dark"] .dashboard-dossier .group-head { background: linear-gradient(to right, rgba(53, 194, 164, 0.06), transparent 70%); }
[data-theme="dark"] .dashboard-dossier .group-head:hover { background: rgba(53, 194, 164, 0.1); }
[data-theme="dark"] .dashboard-dossier .task-row.overdue { background: rgba(255, 138, 107, 0.06); }
[data-theme="dark"] .dashboard-dossier .monogram { color: var(--raw-101a16); }
[data-theme="dark"] .dashboard-dossier .tip--ok .tip-mark,
[data-theme="dark"] .dashboard-dossier .tip--danger .tip-mark { color: var(--raw-101a16); }
[data-theme="dark"] .dashboard-dossier .stamp { color: var(--coral); border-color: var(--coral); }
[data-theme="dark"] .dashboard.dashboard-dossier .el-button--primary { background: var(--teal) !important; border-color: var(--teal) !important; color: var(--raw-101a16) !important; }
</style>
