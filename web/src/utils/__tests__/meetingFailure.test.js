/**
 * meetingFailure 回归测试 (2026-10-25, 2026-12-01 契约收紧)
 *
 * 背景: 会议 258 的失败态在前端只显示裸技术串
 *   「录音超过 30min 未 stop, (last_chunk_index=-1, total_chunks=None), [UA: Mozilla/5.0 (iPhone...)]」
 * ⇒ 用户既看不懂。
 *
 * ⚠️ 2026-12-01 契约变更（主指挥拍板）：**一个会议结束就是结束了**。
 *   失败（status=error）也是终态，不再提供任何补救入口
 *   （重新处理 / 补传录音 / 重新录制）。本模块只把技术串翻译成可读原因，
 *   不再判定补救动作 —— 下面的用例同时守住「不得重新引入 action/hint 字段」。
 *
 * 用例覆盖:
 * ① 258 真实 error_reason → 归类 recording_interrupted
 * ② 「未收到任何音频」→ no_audio
 * ③ 「merge failed: ...」→ merge_failed
 * ④ 未知错误 → pipeline_failed
 * ⑤ 规则顺序: no_audio 的判据里含 last_chunk_index=-1, 不得被 interrupted 规则抢先
 * ⑥ error_reason 缺失 ⇒ unknown, 但仍给出可读标题
 * ⑦ null meeting 不抛异常
 * ⑧ shouldShowFailure 认 error/failed, 不认 completed/recording
 * ⑨ 终态契约: 返回对象里不得再出现 action / actionLabel / hint / recoverable
 */
import { describe, expect, it } from 'vitest'
import { FAILURE_CODE, describeMeetingFailure, shouldShowFailure } from '../meetingFailure'

/** 会议 258 的真实 error_reason (2026-10-19, iPhone Safari) */
const REASON_258 =
  '录音超过 30min 未 stop, (last_chunk_index=-1, total_chunks=None), ' +
  '[UA: Mozilla/5.0 (iPhone; CPU iPhone OS 18_7 like Mac OS X) AppleWebKit/605.1.15 ' +
  '(KHTML, like Gecko) Version/26.6 Mobile/15E148 Safari/604.1]'

describe('describeMeetingFailure 失败态可读化', () => {
  it('① 258 真实 error_reason → recording_interrupted', () => {
    const info = describeMeetingFailure({
      status: 'error',
      error_reason: REASON_258,
      audio_url: null,
      last_chunk_index: -1,
    })
    expect(info.code).toBe(FAILURE_CODE.RECORDING_INTERRUPTED)
    expect(info.title).toBe('录音没有正常结束')
    // technical 保留原文供排查, 但不作为主文案
    expect(info.technical).toBe(REASON_258)
    expect(info.detail).not.toContain('last_chunk_index')
    expect(info.detail).not.toContain('未 stop')
  })

  it('② 「未收到任何音频」→ no_audio', () => {
    const info = describeMeetingFailure({
      status: 'error',
      error_reason: '录音结束但未收到任何音频（last_chunk_index=-1）',
      last_chunk_index: -1,
    })
    expect(info.code).toBe(FAILURE_CODE.NO_AUDIO)
  })

  it('③ 「merge failed: ...」→ merge_failed', () => {
    const info = describeMeetingFailure({
      status: 'error',
      error_reason: 'merge failed: ffmpeg exited 1',
      audio_url: 'recordings/259/merged.m4a',
      last_chunk_index: 2,
      media_duration_seconds: 120,
    })
    expect(info.code).toBe(FAILURE_CODE.MERGE_FAILED)
    expect(info.title).toBe('音频合并失败')
  })

  it('④ 未知错误 → pipeline_failed, 仍给出可读标题', () => {
    const info = describeMeetingFailure({
      status: 'error',
      error_reason: 'something went sideways',
      last_chunk_index: -1,
    })
    expect(info.code).toBe(FAILURE_CODE.PIPELINE_FAILED)
    expect(info.title).toBe('会议处理失败')
    expect(info.detail.length).toBeGreaterThan(0)
  })

  it('⑤ 规则顺序: 含 last_chunk_index=-1 的 no_audio 不得被 interrupted 规则抢先', () => {
    const info = describeMeetingFailure({
      status: 'error',
      error_reason: '录音结束但未收到任何音频（last_chunk_index=-1）',
      last_chunk_index: -1,
    })
    expect(info.code).toBe(FAILURE_CODE.NO_AUDIO)
  })

  it('⑥ error_reason 缺失 ⇒ unknown, 但仍给出可读标题', () => {
    const info = describeMeetingFailure({ status: 'error', last_chunk_index: -1 })
    expect(info.code).toBe(FAILURE_CODE.UNKNOWN)
    expect(info.title).toBe('会议处理失败')
    expect(info.technical).toBe('')
  })

  it('⑦ null meeting 不抛异常', () => {
    const info = describeMeetingFailure(null)
    expect(info).toBeTruthy()
    expect(info.code).toBe(FAILURE_CODE.UNKNOWN)
  })

  it('⑨ 终态契约: 不再返回 action / actionLabel / hint / recoverable', () => {
    const info = describeMeetingFailure({
      status: 'error',
      error_reason: 'merge failed',
      audio_url: 'recordings/278/merged.m4a',
      last_chunk_index: 2,
      media_duration_seconds: 3424,
    })
    // 这些字段的存在会诱导 UI 重新长回「补传 / 重新处理」按钮
    expect(info.action).toBeUndefined()
    expect(info.actionLabel).toBeUndefined()
    expect(info.hint).toBeUndefined()
    expect(info.recoverable).toBeUndefined()
    // 文案里也不得再引导用户去补传/重录
    const text = `${info.detail}`
    expect(text).not.toContain('补传')
    expect(text).not.toContain('重新上传')
    expect(text).not.toContain('重新录制')
  })
})

describe('shouldShowFailure', () => {
  it('⑧ 认 error/failed, 不认 completed/recording', () => {
    expect(shouldShowFailure({ status: 'error' })).toBe(true)
    expect(shouldShowFailure({ status: 'failed' })).toBe(true)
    expect(shouldShowFailure({ status: 'completed' })).toBe(false)
    expect(shouldShowFailure({ status: 'recording' })).toBe(false)
    expect(shouldShowFailure(null)).toBe(false)
  })
})