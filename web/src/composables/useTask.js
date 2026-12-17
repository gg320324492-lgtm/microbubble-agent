import { ref, computed } from 'vue'
import axios from 'axios'

export function useTask() {
  // 状态
  const tasks = ref([])
  const total = ref(0)
  const currentPage = ref(1)
  const pageSize = ref(100)
  const loading = ref(false)
  const filters = ref({
    status: '',
    assignee_id: '',
    project_id: '',
    search: '',
    overdue: false,  // 仅显示已逾期任务（Dashboard 跳转过来时启用）
  })


  // API 调用
  const fetchTasks = async (params = {}) => {
    loading.value = true
    try {
      // 过滤掉空值参数（保留 false 等有意义的布尔值）
      const activeFilters = Object.fromEntries(
        Object.entries(filters.value).filter(([k, v]) => {
          if (v === '' || v === null || v === undefined) return false
          // boolean false 保留（如 overdue=false 时不发送参数）
          if (typeof v === 'boolean') return v === true
          return true
        })
      )
      const queryParams = {
        page: currentPage.value,
        page_size: pageSize.value,
        ...activeFilters,
        ...params
      }
      const res = await axios.get('/api/v1/tasks', { params: queryParams })
      tasks.value = res.data.items || []
      total.value = res.data.pagination?.total || res.data.total || 0
    } finally {
      loading.value = false
    }
  }

  const createTask = async (taskData) => {
    const res = await axios.post('/api/v1/tasks', taskData)
    await fetchTasks()
    return res.data
  }

  const updateTask = async (taskId, taskData) => {
    const res = await axios.put(`/api/v1/tasks/${taskId}`, taskData)
    await fetchTasks()
    return res.data
  }

  // 2026-12-18: 删除即物理删除（不再有垃圾桶 / 恢复 / 永久删除）
  const deleteTask = async (taskId) => {
    await axios.delete(`/api/v1/tasks/${taskId}`)
    await fetchTasks()
  }

  // 计算属性
  const activeTasks = computed(() => tasks.value.filter(t => t.status !== 'done'))
  const doneTasks = computed(() => tasks.value.filter(t => t.status === 'done'))

  return {
    // 状态
    tasks, total, currentPage, pageSize, loading, filters,
    // 计算属性
    activeTasks, doneTasks,
    // 方法
    fetchTasks, createTask, updateTask,
    deleteTask
  }
}
