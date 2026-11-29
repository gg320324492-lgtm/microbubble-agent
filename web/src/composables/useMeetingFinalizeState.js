/**
 * 会议“正在收尾/进入后台处理”的即时 UI 状态。
 *
 * 2026-11-29：点击结束后，分片合并（merge-chunks）可能还要 10-20 秒，
 * 此时后端状态仍是 recording。会议列表若只看 status 会短暂显示“录制中”。
 * 结束动作开始时把会议 id 放进本模块，列表渲染时映射为“处理中”；
 * 收尾成功/失败后清掉。
 */
import { reactive } from 'vue'

const finalizingIds = reactive(new Set())

export function markMeetingFinalizing(meetingId) {
  const id = Number(meetingId)
  if (Number.isFinite(id) && id > 0) finalizingIds.add(id)
}

export function clearMeetingFinalizing(meetingId) {
  const id = Number(meetingId)
  if (Number.isFinite(id)) finalizingIds.delete(id)
}

export function isMeetingFinalizing(meetingId) {
  return finalizingIds.has(Number(meetingId))
}