/**
 * useCommentReactions.test.js — 2026-12-10 统一契约回归
 *
 * 覆盖:
 * 1. fetchReactions: GET URL + params {target_type, target_ids}, 按 type:id 分组
 * 2. comment 与 file 同 id 不撞车
 * 3. addReaction: POST body {target_type,target_id,emoji} + 乐观更新 + 服务端校准
 * 4. removeReaction: DELETE body (data) + 乐观更新 + 服务端校准
 * 5. add 失败 → 乐观值回滚
 * 6. remove 失败 → 乐观值回滚
 *
 * Mock 策略: 全局 mock axios (与 useFileComments.test.js 一致).
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { useCommentReactions } from '@/composables/useCommentReactions'

vi.mock('axios', () => ({
  default: {
    get: vi.fn(),
    post: vi.fn(),
    delete: vi.fn(),
  },
}))

import axios from 'axios'

const localStorageMock = (() => {
  let store = {}
  return {
    getItem: vi.fn((k) => store[k] ?? null),
    setItem: vi.fn((k, v) => { store[k] = String(v) }),
    removeItem: vi.fn((k) => { delete store[k] }),
    clear: vi.fn(() => { store = {} }),
  }
})()
Object.defineProperty(globalThis, 'localStorage', { value: localStorageMock, writable: true })

describe('useCommentReactions 统一契约', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    localStorageMock.setItem('access_token', 'test-token')
  })

  it('fetchReactions 用 target_type + target_ids 请求并按 target 分组', async () => {
    axios.get.mockResolvedValue({
      data: {
        target_type: 'comment',
        items: {
          '1': [{ emoji: '👍', count: 2, reacted_by_me: true, members: [] }],
          '2': [],
        },
      },
    })

    const c = useCommentReactions()
    const items = await c.fetchReactions('comment', [1, 2])

    expect(axios.get).toHaveBeenCalledTimes(1)
    const [url, cfg] = axios.get.mock.calls[0]
    expect(url).toBe('/api/v1/drive/reactions')
    expect(cfg.params).toEqual({ target_type: 'comment', target_ids: '1,2' })
    expect(items['1'][0].emoji).toBe('👍')
    expect(c.reactionsFor('comment', 1)[0].reacted_by_me).toBe(true)
    expect(c.reactionsFor('comment', 2)).toEqual([])
  })

  it('comment#1 与 file#1 不共用同一槽位', async () => {
    axios.get
      .mockResolvedValueOnce({
        data: { target_type: 'comment', items: { '1': [{ emoji: '👍', count: 1, reacted_by_me: false }] } },
      })
      .mockResolvedValueOnce({
        data: { target_type: 'file', items: { '1': [{ emoji: '🎉', count: 3, reacted_by_me: true }] } },
      })

    const c = useCommentReactions()
    await c.fetchReactions('comment', [1])
    await c.fetchReactions('file', [1])

    expect(c.reactionsFor('comment', 1)[0].emoji).toBe('👍')
    expect(c.reactionsFor('file', 1)[0].emoji).toBe('🎉')
  })

  it('addReaction POST body 正确且用服务端 count 校准', async () => {
    axios.post.mockResolvedValue({
      data: { target_type: 'comment', target_id: 7, emoji: '👍', count: 5, reacted_by_me: true, members: [] },
    })

    const c = useCommentReactions()
    await c.addReaction('comment', 7, '👍')

    expect(axios.post).toHaveBeenCalledTimes(1)
    const [url, body] = axios.post.mock.calls[0]
    expect(url).toBe('/api/v1/drive/reactions')
    expect(body).toEqual({ target_type: 'comment', target_id: 7, emoji: '👍' })
    const list = c.reactionsFor('comment', 7)
    expect(list[0]).toMatchObject({ emoji: '👍', count: 5, reacted_by_me: true })
  })

  it('removeReaction DELETE 用 data 携带 body 且校准', async () => {
    // 先放一个本人已 react 的状态
    axios.get.mockResolvedValue({
      data: { target_type: 'comment', items: { '7': [{ emoji: '👍', count: 2, reacted_by_me: true }] } },
    })
    axios.delete.mockResolvedValue({
      data: { target_type: 'comment', target_id: 7, emoji: '👍', count: 1, reacted_by_me: false, members: [] },
    })

    const c = useCommentReactions()
    await c.fetchReactions('comment', [7])
    await c.removeReaction('comment', 7, '👍')

    expect(axios.delete).toHaveBeenCalledTimes(1)
    const [url, cfg] = axios.delete.mock.calls[0]
    expect(url).toBe('/api/v1/drive/reactions')
    expect(cfg.data).toEqual({ target_type: 'comment', target_id: 7, emoji: '👍' })
    expect(c.reactionsFor('comment', 7)[0]).toMatchObject({ count: 1, reacted_by_me: false })
  })

  it('addReaction 失败回滚乐观值', async () => {
    axios.post.mockRejectedValue({ response: { data: { error: { message: 'boom' } } } })

    const c = useCommentReactions()
    await expect(c.addReaction('comment', 7, '👍')).rejects.toBeTruthy()

    expect(c.reactionsFor('comment', 7)).toEqual([])
    expect(c.error.value).toBe('boom')
  })

  it('removeReaction 失败回滚到已 react', async () => {
    axios.get.mockResolvedValue({
      data: { target_type: 'comment', items: { '7': [{ emoji: '👍', count: 2, reacted_by_me: true }] } },
    })
    axios.delete.mockRejectedValue(new Error('nope'))

    const c = useCommentReactions()
    await c.fetchReactions('comment', [7])
    await expect(c.removeReaction('comment', 7, '👍')).rejects.toBeTruthy()

    const list = c.reactionsFor('comment', 7)
    expect(list[0]).toMatchObject({ emoji: '👍', count: 2, reacted_by_me: true })
  })
})
