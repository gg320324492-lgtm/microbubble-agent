/**
 * useMeetingAudioUpload 恢复态收尾测试（2026-12-03 会议 303）
 *
 * 覆盖：页面刷新/跳转恢复后内存 blob 丢失，但服务端 MinIO 分片已完整，
 * finalize 必须查服务端 upload-status 并走 merge-chunks(auto_stop=true)，
 * 不能把空 blob 当一次性上传。
 */
import { describe, it, expect, beforeEach, vi } from 'vitest'
import axios from 'axios'

const { mockPost, mockGet, mockConfirm } = vi.hoisted(() => ({
  mockPost: vi.fn(),
  mockGet: vi.fn(),
  mockConfirm: vi.fn(),
}))

vi.mock('axios', () => ({
  default: { post: mockPost, get: mockGet },
}))

vi.mock('element-plus', () => ({
  ElMessageBox: { confirm: (...a) => mockConfirm(...a) },
  ElMessage: { warning: vi.fn(), error: vi.fn(), info: vi.fn() },
}))

import { finalizeMeetingAudioUpload } from '@/composables/useMeetingAudioUpload'

beforeEach(() => {
  vi.clearAllMocks()
  mockConfirm.mockReset()
  mockPost.mockResolvedValue({ data: { processing_started: true } })
  mockGet.mockResolvedValue({
    data: { last_chunk_index: 5, total_chunks: 6, media_duration_seconds: null },
  })
})

describe('finalizeMeetingAudioUpload 恢复态空 blob 收尾', () => {
  it('空 blob + 本地 stats 全 0 + 服务端分片完整 → 走 merge-chunks(auto_stop)', async () => {
    const result = await finalizeMeetingAudioUpload({
      meetingId: 303,
      blob: new Blob([], { type: 'audio/webm' }),
      liveStats: () => ({ uploadedCount: 0, totalChunks: 0, pendingCount: 0 }),
    })

    expect(mockGet).toHaveBeenCalledWith('/api/v1/meetings/303/upload-status', { timeout: 15000 })
    expect(mockPost).toHaveBeenCalledWith(
      '/api/v1/meetings/303/merge-chunks?mode=auto&auto_stop=true',
      {},
      expect.objectContaining({ timeout: expect.any(Number) }),
    )
    expect(result).toMatchObject({
      mode: 'live-chunks',
      chunks: 6,
      processingStarted: true,
    })
  })
})

// ==========================================================================
// 318: merge 400「分片缺失」兜底
// ==========================================================================
describe('finalizeMeetingAudioUpload merge-400 分片缺失兜底', () => {
  const completeStats = () => ({ uploadedCount: 0, totalChunks: 0, pendingCount: 0 })
  const missingErr = () => ({ response: { status: 400, data: { detail: 'missing chunks 202-210' } } })

  it('merge 400 missing → reconcile(resent>0) → 重试不带 allow_gaps 并成功', async () => {
    mockPost
      .mockRejectedValueOnce(missingErr())
      .mockResolvedValueOnce({ data: { processing_started: true } })
    const reconcile = vi.fn().mockResolvedValue({ resent: 2, gapDetected: true })

    const result = await finalizeMeetingAudioUpload({
      meetingId: 318, blob: new Blob([], { type: 'audio/webm' }), liveStats: completeStats, reconcile,
    })

    expect(reconcile).toHaveBeenCalledWith(318)
    expect(mockPost).toHaveBeenCalledTimes(2)
    expect(mockPost.mock.calls[1][0]).not.toContain('allow_gaps')
    expect(mockConfirm).not.toHaveBeenCalled()
    expect(result).toMatchObject({ mode: 'live-chunks', processingStarted: true })
  })

  it('merge 400 → reconcile 后重试仍 400 → 确认框 → 第三次带 allow_gaps 成功', async () => {
    mockPost
      .mockRejectedValueOnce(missingErr())
      .mockRejectedValueOnce(missingErr())
      .mockResolvedValueOnce({ data: { processing_started: true } })
    mockConfirm.mockResolvedValue('confirm')
    const reconcile = vi.fn().mockResolvedValue({ resent: 2 })

    const result = await finalizeMeetingAudioUpload({
      meetingId: 318, blob: new Blob([], { type: 'audio/webm' }), liveStats: completeStats, reconcile,
    })

    expect(mockConfirm).toHaveBeenCalledTimes(1)
    expect(mockPost).toHaveBeenCalledTimes(3)
    expect(mockPost.mock.calls[2][0]).toContain('allow_gaps=true')
    expect(result).toMatchObject({ mode: 'live-chunks', processingStarted: true })
  })

  it('确认框取消 → 抛出原始 400，不重试 allow_gaps', async () => {
    const original = missingErr()
    mockPost.mockRejectedValueOnce(original)
    mockConfirm.mockRejectedValue('cancel')
    const reconcile = vi.fn().mockResolvedValue({ resent: 0 })

    await expect(
      finalizeMeetingAudioUpload({
        meetingId: 318, blob: new Blob([], { type: 'audio/webm' }), liveStats: completeStats, reconcile,
      })
    ).rejects.toBe(original)
    expect(mockPost).toHaveBeenCalledTimes(1)
  })

  it('merge 400 但 detail 不含 missing → 不 reconcile，直接抛', async () => {
    const err = { response: { status: 400, data: { detail: '录音状态异常' } } }
    mockPost.mockRejectedValueOnce(err)
    const reconcile = vi.fn()

    await expect(
      finalizeMeetingAudioUpload({
        meetingId: 318, blob: new Blob([], { type: 'audio/webm' }), liveStats: completeStats, reconcile,
      })
    ).rejects.toBe(err)
    expect(reconcile).not.toHaveBeenCalled()
    expect(mockConfirm).not.toHaveBeenCalled()
  })
})
