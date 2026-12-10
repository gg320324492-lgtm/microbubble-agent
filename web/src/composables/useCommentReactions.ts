/**
 * useCommentReactions.ts — 评论 / 文件 emoji 表情反应 composable
 *
 * 2026-12-10 重写: 修复「前端三套契约、后端三套契约，功能从未接通」的问题。
 * 统一契约为后端 polymorphic 模型 (target_type + target_id), 前端显式传这两个字段,
 * 不再使用 `comment_ids` / `comment_id` / `file:<id>` 虚拟 key。
 *
 * 后端 API 契约 (见 app/api/v1/drive_reactions.py):
 * - GET    /api/v1/drive/reactions?target_type=comment&target_ids=1,2,3
 *          → { target_type, items: { "<id>": [{ emoji, count, reacted_by_me, members }] } }
 * - POST   /api/v1/drive/reactions  { target_type, target_id, emoji }
 *          → { target_type, target_id, emoji, count, reacted_by_me, members }
 * - DELETE /api/v1/drive/reactions  { target_type, target_id, emoji }
 *          → { target_type, target_id, emoji, count, reacted_by_me, members }
 *
 * 设计:
 * - 内部 store 以 `type:id` 为 key, 避免 comment#5 与 file#5 撞车
 * - 乐观更新 + 失败 rollback (与 useFileComments.toggleResolved 模式对齐)
 * - 12 emoji 白名单 (前端强校验, 后端二次校验)
 * - fetch 失败不抛 (返回 {}), add/remove 失败抛给调用方 (view 层弹 ElMessage)
 */

import { ref, computed } from 'vue'
import axios from 'axios'

const API_BASE = '/api/v1'

export type ReactionTargetType = 'comment' | 'file' | 'note'

export interface ReactionMember {
  id: number
  name: string
  avatar_url?: string | null
}

export interface ReactionSummary {
  emoji: string
  count: number
  reacted_by_me: boolean
  members?: ReactionMember[]
}

/**
 * 12 emoji 白名单 (单一真源, 桌面/移动/e2e 共享)
 * 顺序即工具栏渲染顺序. 修改必须同步后端白名单 (app/models/drive_reaction.py ALLOWED_EMOJIS).
 */
export const EMOJI_WHITELIST = [
  '👍', '❤️', '🎉', '😂', '😮', '😢',
  '🔥', '💯', '✨', '🙏', '🤔', '👀',
]

export function isValidEmoji(emoji: string): boolean {
  return EMOJI_WHITELIST.includes(emoji)
}

function getAuthToken(): string {
  return typeof localStorage !== 'undefined' ? localStorage.getItem('access_token') || '' : ''
}

function authHeaders() {
  return { Authorization: `Bearer ${getAuthToken()}` }
}

/** 内部 store key: `${targetType}:${targetId}` */
function targetKey(targetType: ReactionTargetType, targetId: string | number): string {
  return `${targetType}:${targetId}`
}

/**
 * emoji 反应 composable
 */
export function useCommentReactions() {
  // reactionsByTarget: { "comment:1": [{ emoji, count, reacted_by_me }] }
  const reactionsByTarget = ref<Record<string, ReactionSummary[]>>({})
  const loading = ref(false)
  const error = ref<string | null>(null)

  /**
   * 拉取一批 target 的反应汇总
   * @param targetType 'comment' / 'file' / 'note'
   * @param targetIds  target id 数组
   */
  async function fetchReactions(
    targetType: ReactionTargetType,
    targetIds: Array<string | number>,
  ) {
    const ids = (targetIds || []).filter((x) => x != null && x !== '')
    if (ids.length === 0) return {}
    loading.value = true
    error.value = null
    try {
      const resp = await axios.get(`${API_BASE}/drive/reactions`, {
        headers: authHeaders(),
        params: { target_type: targetType, target_ids: ids.join(',') },
      })
      const items = resp.data?.items || {}
      // merge (不覆盖其他 target 的反应)
      const merged: Record<string, ReactionSummary[]> = { ...reactionsByTarget.value }
      for (const [id, list] of Object.entries(items as Record<string, ReactionSummary[]>)) {
        merged[targetKey(targetType, id)] = Array.isArray(list) ? list : []
      }
      reactionsByTarget.value = merged
      return items
    } catch (e: any) {
      error.value = e?.response?.data?.error?.message || e?.message || '加载表情反应失败'
      return {}
    } finally {
      loading.value = false
    }
  }

  /**
   * 读取某 target 的反应汇总 (本地)
   */
  function reactionsFor(
    targetType: ReactionTargetType,
    targetId: string | number,
  ): ReactionSummary[] {
    return reactionsByTarget.value[targetKey(targetType, targetId)] || []
  }

  /**
   * 读取某 target 某 emoji 的当前汇总 (本地)
   */
  function _summaryFor(
    targetType: ReactionTargetType,
    targetId: string | number,
    emoji: string,
  ): ReactionSummary | null {
    return reactionsFor(targetType, targetId).find((r) => r.emoji === emoji) || null
  }

  /**
   * 本地乐观写入 (delta = +1 添加 / -1 移除)
   */
  function _applyLocal(
    targetType: ReactionTargetType,
    targetId: string | number,
    emoji: string,
    reacted: boolean,
  ) {
    const key = targetKey(targetType, targetId)
    const list = (reactionsByTarget.value[key] || []).slice()
    const idx = list.findIndex((r) => r.emoji === emoji)
    if (idx >= 0) {
      const cur = list[idx]
      const nextCount = Math.max(0, cur.count + (reacted ? 1 : -1))
      if (nextCount === 0) {
        list.splice(idx, 1) // count 归零 → 移除该 emoji 条目
      } else {
        list[idx] = { ...cur, count: nextCount, reacted_by_me: reacted }
      }
    } else if (reacted) {
      list.push({ emoji, count: 1, reacted_by_me: true })
    }
    reactionsByTarget.value = { ...reactionsByTarget.value, [key]: list }
  }

  /**
   * 用服务端权威值校准某 target 某 emoji (count + reacted_by_me)
   */
  function _reconcile(
    targetType: ReactionTargetType,
    targetId: string | number,
    emoji: string,
    payload: any,
  ) {
    if (!payload) return
    const key = targetKey(targetType, targetId)
    const list = (reactionsByTarget.value[key] || []).slice()
    const idx = list.findIndex((r) => r.emoji === emoji)
    const count = typeof payload.count === 'number' ? payload.count : 0
    if (count <= 0) {
      if (idx >= 0) list.splice(idx, 1)
    } else if (idx >= 0) {
      list[idx] = { ...list[idx], emoji, count, reacted_by_me: !!payload.reacted_by_me }
    } else {
      list.push({ emoji, count, reacted_by_me: !!payload.reacted_by_me })
    }
    reactionsByTarget.value = { ...reactionsByTarget.value, [key]: list }
  }

  /**
   * 添加反应 (乐观 + rollback)
   */
  async function addReaction(
    targetType: ReactionTargetType,
    targetId: string | number,
    emoji: string,
  ) {
    if (!isValidEmoji(emoji)) throw new Error(`不支持的 emoji: ${emoji}`)
    const before = _summaryFor(targetType, targetId, emoji)
    if (before?.reacted_by_me) return before // 已 react 幂等
    _applyLocal(targetType, targetId, emoji, true)
    try {
      const resp = await axios.post(
        `${API_BASE}/drive/reactions`,
        { target_type: targetType, target_id: targetId, emoji },
        { headers: authHeaders() },
      )
      _reconcile(targetType, targetId, emoji, resp.data)
      return resp.data
    } catch (e: any) {
      _applyLocal(targetType, targetId, emoji, false) // rollback
      error.value = e?.response?.data?.error?.message || e?.message || '添加表情失败'
      throw e
    }
  }

  /**
   * 移除反应 (乐观 + rollback)
   */
  async function removeReaction(
    targetType: ReactionTargetType,
    targetId: string | number,
    emoji: string,
  ) {
    if (!isValidEmoji(emoji)) throw new Error(`不支持的 emoji: ${emoji}`)
    const before = _summaryFor(targetType, targetId, emoji)
    if (!before?.reacted_by_me) return before // 未 react 幂等
    _applyLocal(targetType, targetId, emoji, false)
    try {
      const resp = await axios.delete(`${API_BASE}/drive/reactions`, {
        headers: authHeaders(),
        data: { target_type: targetType, target_id: targetId, emoji },
      })
      _reconcile(targetType, targetId, emoji, resp.data)
      return resp.data
    } catch (e: any) {
      _applyLocal(targetType, targetId, emoji, true) // rollback
      error.value = e?.response?.data?.error?.message || e?.message || '移除表情失败'
      throw e
    }
  }

  /**
   * 切换反应 — 已 react 则移除, 否则添加
   */
  async function toggleReaction(
    targetType: ReactionTargetType,
    targetId: string | number,
    emoji: string,
  ) {
    const cur = _summaryFor(targetType, targetId, emoji)
    if (cur?.reacted_by_me) return removeReaction(targetType, targetId, emoji)
    return addReaction(targetType, targetId, emoji)
  }

  /**
   * 全部 target 的反应总数 (跨 emoji 求和)
   */
  const totalReactions = computed(() => {
    let sum = 0
    for (const list of Object.values(reactionsByTarget.value)) {
      for (const r of list) sum += r.count
    }
    return sum
  })

  return {
    // state
    reactionsByTarget,
    loading,
    error,
    // computed / getters
    totalReactions,
    reactionsFor,
    // actions
    fetchReactions,
    addReaction,
    removeReaction,
    toggleReaction,
    // constants / helpers
    EMOJI_WHITELIST,
    isValidEmoji,
  }
}

export default useCommentReactions
