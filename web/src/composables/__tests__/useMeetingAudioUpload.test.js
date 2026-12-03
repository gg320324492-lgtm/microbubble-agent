/**
 * useMeetingAudioUpload 恢复态收尾测试（2026-12-03 会议 303）
 *
 * 覆盖：页面刷新/跳转恢复后内存 blob 丢失，但服务端 MinIO 分片已完整，
 * finalize 必须查服务端 upload-status 并走 merge-chunks(auto_stop=true)，
 * 不能把空 blob 当一次性上传。
 */
import { describe, it, expect, beforeEach, vi } from 'vitest'
import axios from 'axios'

const { mockPost, mockGet } = vi.hoisted(() => ({
  mockPost: vi.fn(),
  mockGet: vi.fn(),
}))

vi.mock('axios', () => ({
  default: { post: mockPost, get: mockGet },
}))

import { finalizeMeetingAudioUpload } from '@/composables/useMeetingAudioUpload'

beforeEach(() => {
  vi.clearAllMocks()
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
