/**
 * 2026-11-29 回归守卫：useMeetingRecordingStart(meetingId) 必须晚于
 * `const meetingId = ref(...)` 声明。
 *
 * 背景：生产出现 "ReferenceError: Cannot access 't' before initialization"，
 * 整个 /meetings/room setup 崩溃 → 主内容区全空白。
 * 根因是 helper 调用写在 meetingId 声明之前，ES const 处于 TDZ。
 */
import { describe, it, expect } from 'vitest'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'

const FILES = [
  'src/views/MeetingRoomView.vue',
  'src/views/mobile/meeting/MobileMeetingRoom.vue',
  'src/components/MeetingRoom.vue',
]

describe('meeting room setup declaration order', () => {
  it.each(FILES)('%s 中 useMeetingRecordingStart(meetingId) 晚于 meetingId 声明', (rel) => {
    const src = readFileSync(resolve(process.cwd(), rel), 'utf-8')
    const decl = src.indexOf('const meetingId = ref(')
    const call = src.indexOf('useMeetingRecordingStart(meetingId)')

    expect(decl, 'meetingId ref 声明必须存在').toBeGreaterThanOrEqual(0)
    expect(call, '必须使用 useMeetingRecordingStart(meetingId)').toBeGreaterThanOrEqual(0)
    expect(call, 'helper 调用不能早于 meetingId 声明（TDZ）').toBeGreaterThan(decl)
  })
})