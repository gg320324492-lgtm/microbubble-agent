<template>
  <div class="task-view" :class="{ 'task-view--embedded': embedded }">
    <!-- 标题区（非嵌入）：一行标题 + 一行统计
         2026-12-18: 嵌入仪表盘时仪表盘已有页面级标题，这里不再重复「任务管理」大标题，
         只保留一行紧凑统计，避免同一屏出现两级标题。 -->
    <div v-if="!embedded" class="dossier-head">
      <h1 class="dh-title">任务管理</h1>
      <div class="dh-meta">
        <span class="dh-count"><b>{{ activeTasks.length }}</b> 进行中</span>
        <span class="dh-sep">·</span>
        <span class="dh-count"><b class="ok">{{ doneTasks.length }}</b> 已完成</span>
        <span class="dh-sep">·</span>
        <span class="dh-count"><b>{{ total }}</b> 总计</span>
      </div>
    </div>

    <!-- 2026-12-18: 删除重复统计行 —— 进行中/已完成/总计/逾期已在仪表盘概览条显示，
         这里直接给出操作区，避免同屏两遍同样的数字。
         非嵌入模式（单独访问任务页）仍保留自己的标题与统计。 -->

    <!-- 工具条：页签 + 筛选 + 主操作，同一行（原来是 页签条 + 筛选卡 两层）。
         只出现一次，两个面板共用，避免重复 tab 与重复 DOM id。 -->
    <div class="task-toolbar">
      <TabStrip v-model="activeTab" :items="tabItems" aria-label="任务区" class="task-tabs" />
      <el-row v-show="activeTab === 'tasks'" :gutter="12" align="middle" class="task-toolbar-filters">
        <el-col :xs="12" :sm="12" :md="6">
              <el-select v-model="filters.status" name="filters-status" placeholder="任务状态" aria-label="按任务状态筛选" clearable>
                <el-option label="进行中" value="in_progress" />
                <el-option label="阻塞" value="blocked" />
                <el-option label="已完成" value="done" />
              </el-select>
            </el-col>
        <el-col :xs="12" :sm="12" :md="6">
              <el-select v-model="filters.assignee_id" name="filters-assignee_id" placeholder="负责人" aria-label="按负责人筛选" clearable>
                <el-option
                  v-for="member in members"
                  :key="member.id"
                  :label="member.name"
                  :value="member.id"
                />
              </el-select>
            </el-col>
        <el-col :xs="12" :sm="12" :md="6">
              <el-select v-model="filters.priority" name="filters-priority" placeholder="优先级" aria-label="按优先级筛选" clearable>
                <el-option label="高" value="high" />
                <el-option label="中" value="medium" />
                <el-option label="低" value="low" />
              </el-select>
            </el-col>
        <el-col :xs="12" :sm="12" :md="6">
              <el-button type="primary" class="btn btn-primary create-task-btn" @click="openCreateDialog">
                <el-icon><Plus /></el-icon>
                创建任务
              </el-button>
            </el-col>
      </el-row>
    </div>

    <div v-show="activeTab === 'tasks'" class="task-pane">
        <!-- 任务列表 — 按负责人配对：左进行中，右已完成 -->
        <el-card class="task-list-card card fade-slide-up stagger-2">
          <!-- 总表头（sticky） -->
          <div class="paired-header">
            <div class="paired-header-left">
              <span class="section-title">进行中</span>
              <span class="head-cnt">{{ activeTasks.length }}</span>
              <span v-if="overdueCount > 0" class="overdue-seal">逾期 {{ overdueCount }}</span>
            </div>
            <div class="paired-header-right">
              <span class="section-title">已完成</span>
              <span class="head-cnt ok">{{ doneTasks.length }}</span>
              <template v-if="doneTasks.length > 0">
                <el-button v-if="!doneEditMode" size="small" text class="edit-mode-btn" @click="enterDoneEditMode">
                  <el-icon><Edit /></el-icon> 编辑
                </el-button>
                <el-button v-else size="small" text class="edit-mode-btn" @click="exitDoneEditMode">完成</el-button>
              </template>
              <template v-if="doneEditMode">
                <el-button size="small" text @click="toggleSelectAllDone">{{ isAllDoneSelected ? '取消全选' : '全选' }}</el-button>
                <el-button size="small" type="danger" :disabled="selectedDoneIds.size === 0" class="batch-btn" @click="batchDeleteDone">
                  <el-icon><Delete /></el-icon> {{ selectedDoneIds.size > 0 ? `删除(${selectedDoneIds.size})` : '删除' }}
                </el-button>
              </template>
            </div>
          </div>

          <div v-if="pairedGroups.length === 0" class="empty-section">
            <span>暂无任务</span>
          </div>

          <!-- 每人一行：左进行中，右已完成 -->
          <div v-for="(pair, pIdx) in pairedGroups" :key="pair.assignee_id" class="paired-row fade-slide-up" :style="{ animationDelay: `${(pIdx + 2) * 80}ms` }">
            <!-- 负责人头部 -->
            <div class="paired-avatar-col">
              <div class="group-header" @click="toggleGroup(pair.assignee_id)">
                <el-avatar
                  v-if="memberStore.getMemberAvatar(pair.assignee_id)"
                  :src="memberStore.getMemberAvatar(pair.assignee_id)"
                  :alt="`${memberStore.getMemberName(pair.assignee_id)}的头像`"
                  :size="28"
                  class="group-avatar"
                />
                <el-avatar v-else :size="28" style="background: var(--color-primary)" class="group-avatar">
                  {{ memberStore.getMemberName(pair.assignee_id).charAt(0) }}
                </el-avatar>
                <span class="group-name">{{ memberStore.getMemberName(pair.assignee_id) }}</span>
                <span class="group-cnt">{{ pair.activeTasks.length + pair.doneTasks.length }} 项</span>
                <el-icon class="collapse-icon" :class="{ collapsed: collapsedGroups[pair.assignee_id] }"><ArrowDown /></el-icon>
              </div>
            </div>

            <div v-show="!collapsedGroups[pair.assignee_id]" class="paired-content">
              <!-- 左列：进行中 -->
              <div class="paired-col paired-col-left">
                <div v-if="pair.activeTasks.length === 0" class="empty-col">暂无进行中任务</div>
                <div
                  v-for="task in pair.activeTasks"
                  :key="task.id"
                  class="task-row"
                  :class="{ overdue: isOverdue(task) }"
                >
                  <el-button circle size="default" class="complete-btn complete-btn--outline" @click="toggleTaskStatus(task)" title="标记完成">
                    <el-icon size="14"><Check /></el-icon>
                  </el-button>
                  <div class="task-title-cell">
                    <span class="task-title">{{ task.title }}</span>
                    <!-- 2026-12-18: 「进行中」是本列默认态，行行都标等于没信息；只标异常态（阻塞） -->
                    <span v-if="task.status === 'blocked'" class="chip bl">阻塞</span>
                  </div>
                  <div class="task-priority">
                    <span class="chip" :class="prClass(task.priority)">{{ getPriorityLabel(task.priority) }}</span>
                  </div>
                  <div class="task-due-inline" :class="{ overdue: isOverdue(task) }">
                    {{ formatDate(task.due_date) }}
                  </div>
                  <div class="task-actions">
                    <template v-if="isAdmin || task.created_by === currentUserId || task.assignee_id === currentUserId">
                      <el-button circle size="default" class="task-action-btn task-action-btn--edit" aria-label="编辑" @click="editTask(task)">
                        <el-icon size="14"><Edit /></el-icon>
                      </el-button>
                      <el-button circle size="default" class="task-action-btn task-action-btn--delete" aria-label="删除" @click="deleteTask(task)">
                        <el-icon size="14"><Delete /></el-icon>
                      </el-button>
                    </template>
                  </div>
                </div>
              </div>

              <!-- 右列：已完成 -->
              <div class="paired-col paired-col-right">
                <div v-if="pair.doneTasks.length === 0" class="empty-col">暂无已完成任务</div>
                <div
                  v-for="task in pair.doneTasks"
                  :key="task.id"
                  class="task-row done-row"
                  :class="{ 'is-selected': selectedDoneIds.has(task.id), 'has-checkbox': doneEditMode }"
                >
                  <el-checkbox v-if="doneEditMode" :model-value="selectedDoneIds.has(task.id)" class="row-checkbox" @change="toggleSelectDone(task.id)" />
                  <el-button circle size="default" class="complete-btn complete-btn--done" @click="toggleTaskStatus(task)" title="取消完成">
                    <el-icon size="14"><Check /></el-icon>
                  </el-button>
                  <div class="task-title-cell">
                    <!-- 2026-12-18: 本列就是「已完成」，行内再标一次属重复，删除 -->
                    <span class="task-title task-done">{{ task.title }}</span>
                  </div>
                  <div class="task-priority">
                    <span class="chip" :class="prClass(task.priority)">{{ getPriorityLabel(task.priority) }}</span>
                  </div>
                  <div class="task-due-inline task-due-inline--muted">
                    {{ formatDate(task.due_date) }}
                  </div>
                  <div class="task-actions">
                    <template v-if="isAdmin || task.created_by === currentUserId || task.assignee_id === currentUserId">
                      <el-button circle size="default" class="task-action-btn task-action-btn--delete" aria-label="删除" @click="deleteTask(task)">
                        <el-icon size="14"><Delete /></el-icon>
                      </el-button>
                    </template>
                  </div>
                </div>
              </div>
            </div>
          </div>
        </el-card>
    </div>

    <div v-show="activeTab === 'trash'" class="task-pane">
      <!-- 垃圾桶列表 -->
      <TaskTrash
        :trash-tasks="trashTasks"
        :trash-total="trashTotal"
        :trash-page="trashPage"
        :trash-page-size="trashPageSize"
        :loading="loading"
        :is-admin="isAdmin"
        :current-user-id="currentUserId"
        @restore="handleRestore"
        @permanent-delete="handlePermanentDelete"
        @batch-permanent-delete="handleBatchPermanentDelete"
        @page-change="handleTrashPageChange"
        @size-change="handleTrashSizeChange"
      />
    </div>

    <!-- 创建/编辑弹窗 -->
    <TaskCreateDialog
      v-model:visible="showCreateDialog"
      :editing-task="editingTask"
      @success="onTaskSaved"
    />
  </div>
</template>

<script setup>
import { ref, computed, onMounted, watch } from 'vue'
import { useRoute } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import { ArrowDown, Check, Edit, Delete, Plus, Warning } from '@element-plus/icons-vue'
import axios from 'axios'
import dayjs from 'dayjs'
import { formatDate, parseDbDate } from '@/utils/format'
import { getPriorityLabel } from '@/utils/task'
import { groupTasksByAssignee } from '@/utils/taskGroup'  // 2026-06-26: 从本文件抽出，移动端按人分组视图复用
import { useUserStore } from '@/stores/user'
import { useMemberStore } from '@/stores/member'
import { useTask } from '@/composables/useTask'

// 2026-12-18: 嵌入仪表盘时省略重复的大标题，只保留紧凑统计行
const props = defineProps({ embedded: { type: Boolean, default: false } })
const embedded = computed(() => props.embedded)
import TaskCreateDialog from './task/TaskCreateDialog.vue'
import TaskTrash from './task/TaskTrash.vue'
import TabStrip from '@/components/common/TabStrip.vue'

const route = useRoute()
const userStore = useUserStore()
const memberStore = useMemberStore()
const members = computed(() => memberStore.members)
// 2026-09-05 角色扁平化: 全员等权 (userStore.isAdmin = 已登录), 任务操作不再按角色/创建人过滤
const isAdmin = computed(() => userStore.isAdmin)
const currentUserId = computed(() => userStore.userInfo?.id)

// 使用 composable
const {
  tasks, total, currentPage, pageSize, loading, filters,
  trashTasks, trashTotal, trashPage, trashPageSize, trashCount,
  activeTasks, doneTasks,
  fetchTasks, fetchTrashTasks, createTask, updateTask,
  deleteTask: deleteTaskApi, restoreTask: restoreTaskApi, permanentlyDeleteTask, batchPermanentDelete
} = useTask()

const isMobile = ref(window.innerWidth <= 768)

// G 稿档案皮肤: 优先级 chip 色 class + 卷首 mono 日期行
const prClass = (p) => ({ high: 'hi', medium: 'md', low: 'lo' }[p] || 'lo')
const dossierDate = dayjs().format('YYYY-MM-DD · HH:mm')
const overdueCount = computed(() => activeTasks.value.filter(isOverdue).length)
const activeTab = ref('tasks')
// 批次⑩.78: TabStrip 分段药丸 — 垃圾桶计数 >0 时展示 mono chip
const tabItems = computed(() => [
  { key: 'tasks', label: '任务列表' },
  { key: 'trash', label: '垃圾桶', count: trashCount.value > 0 ? trashCount.value : 0, countHot: true },
])
const showCreateDialog = ref(false)
const editingTask = ref(null)

// 2026-06-03：实时倒计时驱动器（autoDeleteTimer + now 是为兼容未来 TaskTrash 嵌入扩展保留）
// 注：垃圾桶 UI 已在 task/TaskTrash.vue 内独立实现（line 288+ helpers）
// 此处 onMounted 只读 URL query 筛选
onMounted(() => {
  // 从 URL query 读取筛选条件（从成员管理或 Dashboard 跳转过来）
  if (route.query.assignee_id) {
    filters.value.assignee_id = Number(route.query.assignee_id)
  }
  if (route.query.overdue === 'true') {
    filters.value.overdue = true
  }
})

// 分组折叠状态
const collapsedGroups = ref({})
const toggleGroup = (assigneeId) => {
  collapsedGroups.value[assigneeId] = !collapsedGroups.value[assigneeId]
}

// 2026-06-26: groupTasksByAssignee 已抽到 utils/taskGroup.js，这里直接 import

// 2026-12-18: 仪表盘卷首的「逾期 / 今日到期」速览需要把任务区切到对应筛选。
// 这里只暴露一个入口，筛选状态仍然只有 useTask 一份，不在仪表盘另存一份。
const focusFilter = (patch) => {
  Object.assign(filters.value, patch)
  activeTab.value = 'tasks'
  document.querySelector('.tv-embed')?.scrollIntoView({ behavior: 'smooth', block: 'start' })
}
defineExpose({ focusFilter })

// 2026-12-18: 把「当前是否只看逾期」回传给宿主（仪表盘卷首），
// 让卷首的速览条显示真实状态，而不是各自记一份开关。
const emit = defineEmits(['filter-change'])
watch(() => filters.value.overdue, (v) => emit('filter-change', { overdue: !!v }), { immediate: true })

const groupedActiveTasks = computed(() => groupTasksByAssignee(activeTasks.value))
const groupedDoneTasks = computed(() => groupTasksByAssignee(doneTasks.value))

// 统一配对：按负责人合并进行中+已完成，左右对齐
const pairedGroups = computed(() => {
  const activeMap = {}
  for (const g of groupedActiveTasks.value) activeMap[g.assignee_id] = g.tasks
  const doneMap = {}
  for (const g of groupedDoneTasks.value) doneMap[g.assignee_id] = g.tasks
  // 所有负责人（进行中优先排序）
  const allIds = [...new Set([...Object.keys(activeMap), ...Object.keys(doneMap)])]
  // 按进行中任务数排序，无进行中的排后面
  allIds.sort((a, b) => (activeMap[b]?.length || 0) - (activeMap[a]?.length || 0))
  return allIds.map(id => ({
    assignee_id: id,
    activeTasks: activeMap[id] || [],
    doneTasks: doneMap[id] || []
  }))
})

// 打开创建弹窗
const openCreateDialog = () => {
  editingTask.value = null
  showCreateDialog.value = true
}

// 编辑任务
const editTask = (task) => {
  editingTask.value = task
  showCreateDialog.value = true
}

// 任务保存成功回调
const onTaskSaved = () => {
  editingTask.value = null
  fetchTasks()
}

// 删除任务
const deleteTask = async (task) => {
  try {
    await ElMessageBox.confirm('确定要删除这个任务吗？删除后可从垃圾桶恢复。', '确认删除', {
      type: 'warning'
    })
    await deleteTaskApi(task.id)
    ElMessage.success('任务已移入垃圾桶')
  } catch (e) {
    if (e !== 'cancel') {
      ElMessage.error('删除失败')
    }
  }
}

// 已完成任务多选状态 + 编辑模式
const doneEditMode = ref(false)
const selectedDoneIds = ref(new Set())
const isAllDoneSelected = computed(
  () => doneTasks.value.length > 0 && selectedDoneIds.value.size === doneTasks.value.length
)

const enterDoneEditMode = () => {
  doneEditMode.value = true
}

const exitDoneEditMode = () => {
  doneEditMode.value = false
  selectedDoneIds.value = new Set()  // 退出编辑模式时清空选择
}

const toggleSelectDone = (taskId) => {
  // 重新构造 Set 触发 ref 响应式（Set 的 add/delete 在 ref 包中也能触发，但赋值最稳）
  const next = new Set(selectedDoneIds.value)
  if (next.has(taskId)) {
    next.delete(taskId)
  } else {
    next.add(taskId)
  }
  selectedDoneIds.value = next
}

const toggleSelectAllDone = () => {
  if (isAllDoneSelected.value) {
    selectedDoneIds.value = new Set()
  } else {
    selectedDoneIds.value = new Set(doneTasks.value.map(t => t.id))
  }
}

const clearDoneSelection = () => {
  selectedDoneIds.value = new Set()
}

// 批量删除选中任务
const batchDeleteDone = async () => {
  const ids = Array.from(selectedDoneIds.value)
  if (ids.length === 0) return

  // 准备预览：最多列 5 条标题，超出显示「等」
  const previewMap = new Map(doneTasks.value.map(t => [t.id, t.title]))
  const previewLines = ids.slice(0, 5).map(id => `· ${previewMap.get(id) || `#${id}`}`)
  const more = ids.length > 5 ? `\n…等共 ${ids.length} 条` : ''
  const confirmMsg = `确定要删除以下 ${ids.length} 条已完成任务吗？\n删除后可从垃圾桶恢复。\n\n${previewLines.join('\n')}${more}`

  try {
    await ElMessageBox.confirm(confirmMsg, '批量删除（选择性）', {
      type: 'warning',
      confirmButtonText: `删除 ${ids.length} 条`,
      cancelButtonText: '取消',
      customStyle: { maxWidth: '480px', whiteSpace: 'pre-line' }
    })
    let success = 0
    let failed = 0
    const BATCH_DELAY_MS = 2500  // 每个请求间隔 2.5s，避免触发 write 限流（30次/分钟）
    for (let i = 0; i < ids.length; i++) {
      // 非首个请求加延迟，避免 429 Too Many Requests
      if (i > 0) {
        await new Promise(r => setTimeout(r, BATCH_DELAY_MS))
      }
      try {
        await deleteTaskApi(ids[i])
        success++
      } catch (e) {
        // 429 限流时提前终止，避免无意义重试
        if (e?.response?.status === 429) {
          failed += ids.length - i  // 剩余全部算失败
          ElMessage.warning(`触发限流，已暂停。成功删除 ${success} 条，剩余 ${ids.length - i} 条未删除`)
          break
        }
        failed++
      }
    }
    if (failed === 0) {
      ElMessage.success(`已删除 ${success} 条任务到垃圾桶`)
    } else if (failed > 0 && success > 0 && !ids.length) {
      // 已在 429 分支提示过，不再重复
    } else if (failed > 0) {
      ElMessage.warning(`已删除 ${success} 条，${failed} 条失败`)
    }
    selectedDoneIds.value = new Set()  // 清空选择
    doneEditMode.value = false  // 删除完成后退出编辑模式
    fetchTasks()
  } catch (e) {
    if (e !== 'cancel') {
      ElMessage.error('批量删除失败')
    }
  }
}

// 恢复任务
const handleRestore = async (taskId) => {
  try {
    await ElMessageBox.confirm('确定要恢复这个任务吗？', '确认恢复', {
      type: 'warning'
    })
    await restoreTaskApi(taskId)
    ElMessage.success('任务已恢复')
  } catch (e) {
    if (e !== 'cancel') {
      ElMessage.error('恢复失败')
    }
  }
}

// 永久删除任务
const handlePermanentDelete = async (taskId) => {
  try {
    await ElMessageBox.confirm('确定要永久删除这个任务吗？此操作不可恢复！', '永久删除', {
      type: 'error',
      confirmButtonText: '永久删除',
      cancelButtonText: '取消'
    })
    await permanentlyDeleteTask(taskId)
    ElMessage.success('任务已永久删除')
  } catch (e) {
    if (e !== 'cancel') {
      ElMessage.error('永久删除失败')
    }
  }
}

const handleBatchPermanentDelete = async (ids) => {
  if (!ids.length) return
  try {
    await ElMessageBox.confirm(`确定要永久删除 ${ids.length} 个任务吗？此操作不可恢复！`, '批量永久删除', {
      type: 'error',
      confirmButtonText: `永久删除 ${ids.length} 个`,
      cancelButtonText: '取消'
    })
    const deleted = await batchPermanentDelete(ids)
    ElMessage.success(`已永久删除 ${deleted} 个任务`)
    fetchTrashTasks()
  } catch (e) {
    if (e !== 'cancel') {
      ElMessage.error('批量永久删除失败')
    }
  }
}

// 垃圾桶分页
const handleTrashPageChange = (page) => {
  trashPage.value = page
  fetchTrashTasks()
}

const handleTrashSizeChange = (size) => {
  trashPageSize.value = size
  trashPage.value = 1
  fetchTrashTasks()
}

// 切换任务状态
const toggleTaskStatus = async (task) => {
  const newStatus = task.status === 'done' ? 'in_progress' : 'done'
  try {
    await updateTask(task.id, { status: newStatus })
  } catch (e) {
    const msg = e.response?.data?.error?.message || '更新失败'
    ElMessage.error(msg)
  }
}

// 辅助函数
// 2026-11-10 时区收口: due_date 是 naive UTC 串, 必须显式按 UTC 解析再比本地 now
// (原 dayjs(串) 把 UTC 00-08 点的截止算成前一天, 多报一天逾期)
const isOverdue = (task) => {
  if (!task.due_date || task.status === 'done') return false
  const d = parseDbDate(task.due_date)
  return d ? dayjs(d).isBefore(dayjs()) : false
}

// 监听 Tab 切换
watch(activeTab, (newTab) => {
  if (newTab === 'tasks') {
    currentPage.value = 1
    fetchTasks()
  } else if (newTab === 'trash') {
    trashPage.value = 1
    fetchTrashTasks()
  }
})

watch(filters, () => {
  currentPage.value = 1
  fetchTasks()
}, { deep: true })

onMounted(() => {
  fetchTasks()
  fetchTrashTasks()
  memberStore.fetchMembers()
})
</script>

<style scoped>
/* ==========================================================================
 * 任务区 v2（2026-12-18）—— 原生对齐「课题组网盘」工作台语言
 *
 * 不再沿用旧的「报纸档案」皮肤（段落符号 / 全大写英文标签 / 衬线标题 / 虚线 / 草线色）。
 * 令牌全部在根节点 .task-view 原生定义（不依赖 Dashboard 的覆盖层）：
 *   底 #f4f2ea / 卡 #fbf9f3 / 线 #e5e1d8 / 浅线 #ece9e0
 *   墨 #151e28 / 正文 #333d49 / 次要 #4a5563
 *   主色墨绿 #0e766e（深 #0b5d56）、危险 #c0562f、圆角 3px。
 * 列表形态照网盘表格：整块一张白卡，表头 sticky，行按同一套 grid 列定义对齐。
 * ========================================================================== */

.task-view {
  /* ---- 工作台令牌（与网盘页 / 仪表盘同源，原生定义） ---- */
  --tv-paper: #f4f2ea;
  --tv-card: #fbf9f3;
  --tv-line: #e5e1d8;
  --tv-line-soft: #ece9e0;
  --tv-ink: #151e28;
  --tv-ink-regular: #333d49;
  --tv-ink-secondary: #4a5563;
  --tv-primary: #0e766e;
  --tv-primary-dark: #0b5d56;
  --tv-primary-bg: rgba(14, 118, 110, 0.09);
  --tv-primary-border: rgba(14, 118, 110, 0.35);
  --tv-danger: #c0562f;
  --tv-danger-bg: rgba(192, 86, 47, 0.09);
  --tv-danger-border: rgba(192, 86, 47, 0.3);
  --tv-amber: #8a5a12;
  --tv-amber-bg: #f4e8d3;
  --tv-neutral: #4a5563;
  --tv-neutral-bg: #ece9e0;
  --tv-on-primary: var(--el-color-white, #fff);
  --tv-radius: 3px;
  --tv-mono: ui-monospace, 'SF Mono', 'Cascadia Mono', Consolas, monospace;
  --tv-font: -apple-system, BlinkMacSystemFont, 'Segoe UI', 'PingFang SC', 'Hiragino Sans GB', 'Microsoft YaHei', sans-serif;

  /* ---- 作用域重映射：让子组件 / Element Plus 同肤 ---- */
  --color-primary: var(--tv-primary);
  --color-primary-dark: var(--tv-primary-dark);
  --color-primary-strong: var(--tv-primary);
  --color-primary-bg: var(--tv-primary-bg);
  --color-primary-border: var(--tv-primary-border);
  --color-primary-rgb: 14, 118, 110;
  --color-bg-page: var(--tv-paper);
  --color-bg-card: var(--tv-card);
  --color-border: var(--tv-line);
  --color-border-light: var(--tv-line-soft);
  --color-text-primary: var(--tv-ink);
  --color-text-secondary: var(--tv-ink-secondary);
  --color-text-placeholder: var(--tv-ink-secondary);
  --color-danger: var(--tv-danger);
  --color-danger-rgb: 192, 86, 47;
  --el-color-primary: var(--tv-primary);
  --el-color-danger: var(--tv-danger);
  --el-border-color: var(--tv-line);
  --el-border-color-light: var(--tv-line-soft);
  --el-border-radius-base: var(--tv-radius);

  height: 100%;
  overflow-y: auto;
  display: flex;
  flex-direction: column;
  gap: 12px;
  background: var(--tv-paper);
  border-radius: 14px;
  padding: 4px;
  font-family: var(--tv-font);
  font-size: 13px;
  line-height: 1.5;
  color: var(--tv-ink-regular);
}

/* ---- 标题区（非嵌入）---- */
.dossier-head {
  background: var(--tv-card);
  border: 1px solid var(--tv-line);
  border-radius: var(--tv-radius);
  padding: 16px 18px;
}
.dh-title {
  font-family: var(--tv-font);
  font-size: 18px;
  font-weight: 600;
  letter-spacing: 0;
  color: var(--tv-ink);
  margin: 0;
}
.dh-meta {
  margin-top: 6px;
  display: flex;
  align-items: baseline;
  gap: 8px;
  font-size: 12px;
  color: var(--tv-ink-secondary);
}
.dh-count b {
  font-family: var(--tv-mono);
  font-size: 13px;
  font-weight: 600;
  color: var(--tv-ink);
}
.dh-count b.ok { color: var(--tv-primary); }
.dh-sep { color: var(--tv-line); }

/* ---- 紧凑统计行（嵌入仪表盘）---- */
/* 2026-12-18: 页签条与筛选并排成一行工具条；页签不再显示 01/02 编号
   （与网盘页一致：编号只用于内容分区，不用于切换控件）。 */
.task-toolbar {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 0 2px;
  flex-wrap: wrap;
}
.task-toolbar-filters { flex: 1; min-width: 420px; }
.task-toolbar-filters :deep(.el-select) { width: 100%; }
.task-toolbar-filters :deep(.create-task-btn) { width: 100%; }
.task-tabs { margin: 0; flex-shrink: 0; }
.task-tabs :deep(.tab-strip__no) { display: none; }
.task-tabs :deep(.tab-strip) { gap: 4px; }
.task-tabs :deep(.tab-strip) {
  --ts-ink: var(--tv-ink);
  --ts-steel: var(--tv-ink-secondary);
  --ts-fog: var(--tv-ink-secondary);
  --ts-hair: var(--tv-line);
  --ts-teal: var(--tv-primary);
  --ts-mono: var(--tv-mono);
  border-radius: var(--tv-radius);
  background: var(--tv-card);
}
.task-tabs :deep(.tab-strip__item) {
  border-radius: var(--tv-radius);
  font-family: var(--tv-font);
  font-size: 13px;
  letter-spacing: 0;
  padding: 6px 14px;
}
.task-tabs :deep(.tab-strip__item.is-active) {
  background: var(--tv-primary-bg);
  color: var(--tv-primary-dark);
  font-weight: 600;
}
.task-tabs :deep(.tab-strip__item.is-active .tab-strip__no) {
  color: var(--tv-primary);
}

/* ===== 卡片（筛选栏 / 列表）===== */
.filter-card,
.task-list-card {
  margin-bottom: 0;
  border-radius: var(--tv-radius) !important;
  border: 1px solid var(--tv-line) !important;
  box-shadow: none !important;
  background: var(--tv-card) !important;
}
.filter-card :deep(.el-card__body),
.task-list-card :deep(.el-card__body) {
  padding: 12px 16px;
}
.task-list-card :deep(.el-card__body) { padding: 0; }

.filter-card .create-task-btn {
  width: 100%;
}
.filter-card :deep(.el-button--primary:not(.is-text):not(.is-link)) {
  background-color: var(--tv-primary) !important;
  border-color: var(--tv-primary) !important;
  color: var(--tv-on-primary) !important;
  border-radius: var(--tv-radius) !important;
  font-weight: 600;
}
.filter-card :deep(.el-button--primary:not(.is-text):not(.is-link):hover),
.filter-card :deep(.el-button--primary:not(.is-text):not(.is-link):focus) {
  background-color: var(--tv-primary-dark) !important;
  border-color: var(--tv-primary-dark) !important;
}

/* ===== 总表头（sticky，压在分组行之上）===== */
.paired-header {
  position: sticky;
  top: 0;
  z-index: 3;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  min-height: 40px;
  padding: 0 16px;
  background: var(--tv-card);
  border-bottom: 1px solid var(--tv-line);
}
.paired-header-left,
.paired-header-right {
  display: flex;
  align-items: center;
  gap: 8px;
}
.section-title {
  font-size: 12px;
  font-weight: 600;
  color: var(--tv-ink-secondary);
  letter-spacing: 0;
}
.head-cnt {
  font-family: var(--tv-mono);
  font-size: 12px;
  font-weight: 600;
  color: var(--tv-primary);
  background: var(--tv-primary-bg);
  border-radius: var(--tv-radius);
  padding: 0 6px;
  line-height: 18px;
}
.head-cnt.ok {
  color: var(--tv-neutral);
  background: var(--tv-neutral-bg);
}
.overdue-seal {
  font-size: 12px;
  color: var(--tv-danger);
  background: var(--tv-danger-bg);
  border: 1px solid var(--tv-danger-border);
  border-radius: var(--tv-radius);
  padding: 0 6px;
  line-height: 18px;
}
.edit-mode-btn { margin-left: 4px !important; }
.batch-btn { margin-left: 4px !important; }

/* ===== 负责人分组 ===== */
.paired-row {
  border-bottom: 1px solid var(--tv-line);
}
.paired-row:last-child { border-bottom: none; }
.paired-avatar-col { flex-shrink: 0; }
/* 与 .task-row 同一套列定义 ⇒ 头像对齐完成按钮列、姓名对齐标题列、计数落到日期列 */
.group-header {
  display: grid;
  grid-template-columns: 28px minmax(0, 1fr) 72px 96px 64px;
  align-items: center;
  gap: 8px;
  padding: 8px 16px;
  cursor: pointer;
  background: var(--tv-card);
  transition: background-color 0.15s ease;
}
.group-header:hover { background: var(--tv-paper); }
.group-header :deep(.el-avatar) {
  border-radius: 50% !important;
  border: 1px solid var(--tv-line);
  flex-shrink: 0;
}
.group-name {
  font-size: 14px;
  font-weight: 600;
  color: var(--tv-ink);
}
.group-cnt {
  font-family: var(--tv-mono);
  font-size: 12px;
  color: var(--tv-ink-secondary);
  white-space: nowrap;
}
.group-header .collapse-icon { justify-self: end; }
.collapse-icon {
  color: var(--tv-ink-secondary);
  transition: transform 0.2s;
}
.collapse-icon.collapsed { transform: rotate(-90deg); }

.paired-content {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
  gap: 0;
  background: var(--tv-card);
}
.paired-col { min-width: 0; }
.paired-col-left { border-right: 1px solid var(--tv-line-soft); }

/* 两栏共用同一套列定义，左右逐行对齐
   [状态按钮 28px] [标题 1fr] [优先级 72px] [截止日期 96px] [操作 64px] */
.paired-col .task-row {
  display: grid;
  grid-template-columns: 28px minmax(0, 1fr) 72px 96px 64px;
  align-items: center;
  gap: 8px;
  min-height: 38px;
  padding: 0 16px;
  border-bottom: 1px solid var(--tv-line-soft);
  transition: background-color 0.15s ease;
}
.paired-col .task-row:last-child { border-bottom: none; }
.paired-col .task-row:hover { background: var(--tv-paper); }
.paired-col .task-row.has-checkbox {
  grid-template-columns: 16px 28px minmax(0, 1fr) 72px 96px 64px;
}
.paired-col .task-row.overdue { background: var(--tv-danger-bg); }

/* ---- 标题 + 状态 chip（同一行，标题过长省略）---- */
.task-title-cell {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}
.task-title {
  font-size: 14px;
  font-weight: 500;
  color: var(--tv-ink);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  min-width: 0;
}
.task-title.task-done {
  color: var(--tv-ink-secondary);
  font-weight: 400;
  text-decoration: line-through;
  text-decoration-color: var(--tv-line);
}

/* ---- 完成态行 ---- */
.task-row.done-row { background: var(--tv-card); }
.task-row.done-row.is-selected { background: var(--tv-primary-bg); }

/* ---- 优先级 chip：高 / 中 / 低 ---- */
.task-priority { display: flex; justify-content: flex-start; }
.chip {
  display: inline-flex;
  align-items: center;
  height: 20px;
  padding: 0 6px;
  border-radius: var(--tv-radius);
  font-size: 12px;
  line-height: 1;
  white-space: nowrap;
  color: var(--tv-neutral);
  background: var(--tv-neutral-bg);
}
.chip.hi {
  color: var(--tv-danger);
  background: var(--tv-danger-bg);
}
.chip.md {
  color: var(--tv-amber);
  background: var(--tv-amber-bg);
}
.chip.lo {
  color: var(--tv-neutral);
  background: var(--tv-neutral-bg);
}
.chip.st {
  color: var(--tv-primary);
  background: var(--tv-primary-bg);
}
.chip.bl {
  color: var(--tv-danger);
  background: var(--tv-danger-bg);
}
.chip.dn {
  color: var(--tv-neutral);
  background: var(--tv-neutral-bg);
}

/* ---- 截止日期：等宽数字，逾期为红色 + 前置实心圆点（CSS 画）---- */
.task-due-inline {
  font-family: var(--tv-mono);
  font-size: 12px;
  color: var(--tv-ink-secondary);
  white-space: nowrap;
}
.task-due-inline--muted { color: var(--tv-ink-secondary); }
.task-due-inline.overdue {
  color: var(--tv-danger);
  font-weight: 600;
}
.task-due-inline.overdue::before {
  content: '';
  display: inline-block;
  width: 6px;
  height: 6px;
  margin-right: 6px;
  border-radius: 50%;
  background: var(--tv-danger);
  vertical-align: 1px;
}

/* ---- 操作按钮：默认隐藏，行 hover / focus-within 出现 ---- */
.task-actions {
  display: flex;
  justify-content: flex-end;
  gap: 4px;
  opacity: 0;
  transition: opacity 0.15s ease;
}
.task-row:hover .task-actions,
.task-row:focus-within .task-actions { opacity: 1; }
@media (hover: none) {
  .task-actions { opacity: 1; }
}

/* 圆钮几何：全局触控规则给 .el-button 加了 min-height:44px，
   min-height 永远钳制 height，必须 min-* 一并钉死才能成真圆。 */
.complete-btn,
.task-action-btn {
  flex-shrink: 0;
  width: 28px !important;
  height: 28px !important;
  min-width: 28px !important;
  min-height: 28px !important;
  padding: 0 !important;
  display: inline-flex !important;
  align-items: center;
  justify-content: center;
  border-radius: 50% !important;
  box-shadow: none !important;
}

/* 状态按钮：未完成 = 空心圆，悬停时勾号浮现 */
.complete-btn--outline {
  /* 2026-12-18: 原来每行一个大墨绿圆圈，和「进行中」列语义重复、视觉噪声重。
     改为：平时几乎不可见（淡描边），行 hover / 聚焦时才明确可点。 */
  border: 1.5px solid var(--tv-line) !important;
  background: transparent !important;
  color: var(--tv-ink-secondary) !important;
}
.task-row:hover .complete-btn--outline,
.complete-btn--outline:focus {
  border-color: var(--tv-primary) !important;
  color: var(--tv-primary) !important;
}
.complete-btn--outline :deep(.el-icon) {
  opacity: 0;
  transition: opacity 0.15s ease;
}
.complete-btn--outline:hover {
  background: var(--tv-primary-bg) !important;
}
.complete-btn--outline:hover :deep(.el-icon),
.complete-btn--outline:focus :deep(.el-icon) {
  opacity: 1;
}

/* 已完成：小号实心对勾（原为整列大绿圆，重复且抢眼）。
   仍可点击取消完成，hover 时显示浅底。 */
.complete-btn--done {
  border: 1.5px solid transparent !important;
  background: var(--tv-primary-bg) !important;
  color: var(--tv-primary) !important;
  width: 20px !important;
  height: 20px !important;
  min-width: 20px !important;
  min-height: 20px !important;
}
.complete-btn--done:hover {
  background: var(--tv-primary) !important;
  color: var(--tv-on-primary) !important;
}

/* 行操作图标按钮 */
.task-action-btn {
  border: 1px solid transparent !important;
  background: transparent !important;
  color: var(--tv-ink-secondary) !important;
  transition: background-color 0.15s ease, color 0.15s ease, border-color 0.15s ease;
}
.task-action-btn--edit:hover {
  border-color: var(--tv-primary-border) !important;
  background: var(--tv-primary-bg) !important;
  color: var(--tv-primary-dark) !important;
}
.task-action-btn--delete:hover {
  border-color: var(--tv-danger-border) !important;
  background: var(--tv-danger-bg) !important;
  color: var(--tv-danger) !important;
}

.row-checkbox {
  margin-right: 0;
  height: 16px;
}
.row-checkbox :deep(.el-checkbox__inner) {
  border-radius: var(--tv-radius);
}

/* ---- 空态 ---- */
.empty-section,
.empty-col {
  display: flex;
  align-items: center;
  justify-content: center;
  min-height: 40px;
  padding: 4px 16px;
  color: var(--tv-ink-secondary);
  font-size: 13px;
}
.empty-section { min-height: 96px; }
.empty-col { border-bottom: 1px solid var(--tv-line-soft); }

/* ===== 响应式：窄屏两栏改上下堆叠 ===== */
@media (max-width: 900px) {
  .paired-content { grid-template-columns: minmax(0, 1fr); }
  .paired-col-left { border-right: none; }
  .paired-col .task-row {
    grid-template-columns: 28px minmax(0, 1fr) 64px 88px;
  }
  .paired-col .task-row.has-checkbox {
    grid-template-columns: 16px 28px minmax(0, 1fr) 64px 88px;
  }
  .task-priority { display: none; }
}
@media (max-width: 600px) {
  .task-view { padding: 0; border-radius: 0; }
  .paired-col .task-row {
    grid-template-columns: 28px minmax(0, 1fr) 88px;
  }
  .paired-col .task-row.has-checkbox {
    grid-template-columns: 16px 28px minmax(0, 1fr) 88px;
  }
  .task-due-inline { display: none; }
  .task-actions { opacity: 1; }
}
</style>

<style>
/* v69 P1b: dark mode 覆盖（v60-v67 教训：必须非 scoped）
   —— 只保留新令牌的暗色版本，旧「档案皮肤」规则全部删除。 */
[data-theme="dark"] .task-view {
  --tv-paper: #12191d;
  --tv-card: #172126;
  --tv-line: #263740;
  --tv-line-soft: #1f2c33;
  --tv-ink: #e2ecea;
  --tv-ink-regular: #c3d0cd;
  --tv-ink-secondary: #93a5a3;
  --tv-primary: #35c2a4;
  --tv-primary-dark: #58d6bb;
  --tv-primary-bg: rgba(53, 194, 164, 0.12);
  --tv-primary-border: rgba(53, 194, 164, 0.35);
  --tv-danger: #ff8a6b;
  --tv-danger-bg: rgba(255, 138, 107, 0.12);
  --tv-danger-border: rgba(255, 138, 107, 0.35);
  --tv-amber: #e3b06a;
  --tv-amber-bg: rgba(227, 176, 106, 0.14);
  --tv-neutral: #9fb0ae;
  --tv-neutral-bg: #22323a;
  --tv-on-primary: var(--raw-0c1215);
  --color-primary: var(--tv-primary);
  --color-primary-dark: var(--tv-primary-dark);
  --color-primary-strong: var(--tv-primary);
  --color-primary-bg: var(--tv-primary-bg);
  --color-primary-border: var(--tv-primary-border);
  --color-bg-page: var(--tv-paper);
  --color-bg-card: var(--tv-card);
  --color-border: var(--tv-line);
  --color-border-light: var(--tv-line-soft);
  --color-text-primary: var(--tv-ink);
  --color-text-secondary: var(--tv-ink-secondary);
  --color-text-placeholder: var(--tv-ink-secondary);
  --color-danger: var(--tv-danger);
  --el-color-primary: var(--tv-primary);
  --el-color-danger: var(--tv-danger);
  --el-border-color: var(--tv-line);
  --el-border-color-light: var(--tv-line-soft);
}
</style>
