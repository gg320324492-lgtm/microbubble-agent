/**
 * 边录边传录音器 — 包装 useGlobalRecorder，每个 chunk 自动写 IndexedDB
 *
 * v2 (2026-07-02 修复): 支持 lazy meetingId
 *   之前 meetingId 在 setup() 时强制传入, 但 AudioRecorder 实际时序是:
 *     - 用户点"开始听会" → start() + emit('recording-start')
 *     - 父组件 MeetingRoomView.onRecordingStart 调 POST /start-recording 异步拿 meetingId
 *     - 1s 后 ondataavailable 触发 chunk → 这时 useChunkedRecorder 还没创建 (meetingId=null)
 *     → chunk 永远不被上传
 *   修复: meetingId 改用 ref 传入, setup() 时立即注册 onChunk 钩子
 *     meetingId 未到时 chunk 缓存到内存, meetingId 到了 flush.
 *     同时兼容 resumePending 恢复路径 (meetingId 持久化在 IDB).
 *
 * 核心：每 1s MediaRecorder 触发 ondataavailable → useGlobalRecorder.onChunk 回调
 *      → 本 composable 同步写 IDB + 触发上传（失败不阻塞，标记 uploaded=false）
 *
 * 解决问题：2026-06-12 #84 案例 — 录音全内存累积，刷新/断网即丢失。
 * 现在：即使网络断开、刷新页面、关闭浏览器，chunks 仍在 IDB，可恢复。
 */

import { ref, readonly, onUnmounted, watch, isRef, unref } from 'vue'
import axios from 'axios'
import { ElMessage } from 'element-plus'
import { useGlobalRecorder } from '@/composables/useGlobalRecorder'
import { useChunkedUploader } from '@/composables/useChunkedUploader'
import { useRecordingState } from '@/composables/useRecordingState'
import * as idbStore from '@/utils/idbStore'

/**
 * 计算「需要补传的分片」—— 供 reconcileFromServer 使用。
 * @param {Array<{index:number, uploaded:boolean}>} localChunks  IDB 中本会议的分片
 * @param {{lastChunkIndex:number, totalChunks:number}} serverStatus  服务端 upload-status
 * @returns {number[]} 需要重新分配序号并重传的本地分片 index 列表（空数组 = 无缺口）
 */
export function computeResendPlan(localChunks, serverStatus) {
  const last = Number(serverStatus?.lastChunkIndex)
  const total = Number(serverStatus?.totalChunks)
  const chunks = Array.isArray(localChunks) ? localChunks : []
  // 服务端没有任何分片：本地所有未上传的都值得补传
  if (!Number.isFinite(last) || last < 0) {
    return chunks.filter((c) => !c.uploaded).map((c) => c.chunk_index).sort((a, b) => a - b)
  }
  // 缺口存在 ⇔ 收到的分片不连续：totalChunks < lastChunkIndex + 1
  if (!Number.isFinite(total) || total >= last + 1) return []
  return chunks
    .filter((c) => !c.uploaded && c.chunk_index <= last)
    .map((c) => c.chunk_index)
    .sort((a, b) => a - b)
}

/**
 * @param {number|import('vue').Ref<number|null>} meetingIdRef  当前录音关联的会议 ID（可传 ref，初始为 null 时 buffer）
 * @param {object} [opts]
 * @param {string} [opts.title]  会议标题（写入 IDB meta, 仅 setup 时一次, 兼容旧调用）
 * @param {import('vue').Ref<string>} [opts.titleRef]  会议标题 ref (P1-5 fix 2026-07-08),
 *   内部 watch 变化时实时更新 IDB meta.title (不影响 started_at). 优先于 title.
 * @returns {{
 *   uploadedCount: import('vue').Ref<number>,
 *   pendingCount: import('vue').Ref<number>,
 *   lastChunkIndex: import('vue').Ref<number>,
 *   totalChunks: import('vue').Ref<number>,
 *   status: import('vue').Ref<'idle'|'recording'|'paused'|'stopped'>,
 *   stop: () => Promise<void>,
 * }}
 */
export function useChunkedRecorder(meetingIdRef, opts = {}) {
  const { onChunk } = useGlobalRecorder()
  const uploader = useChunkedUploader()

  const uploadedCount = ref(0)
  const pendingCount = ref(0)
  const lastChunkIndex = ref(-1)
  const totalChunks = ref(0)
  const status = ref('idle')  // 镜像 useGlobalRecorder.state

  // P1 修复 (2026-07-03): 守卫会议状态变化
  // 真实场景：会议被 stop-recording 或后处理触发后 status→processing，
  // 但浏览器录音器仍持续发送 chunk → 全部 400 业务错。
  // 修复：catch 4xx + detail 含"录音状态"时立即 stop 录音器 + 提示用户。
  // 一次录音会话只触发一次（flag 防止后续 chunk 重复 stop 噪声）。
  let meetingClosedDetected = false

  let unsubscribe = null
  let writeQueue = Promise.resolve()  // 串行化 IDB 写入，避免并发

  // 兼容 meetingIdRef 是 ref 或 number
  const getMid = () => {
    const v = isRef(meetingIdRef) ? meetingIdRef.value : meetingIdRef
    return v && v > 0 ? v : null
  }

  // v2: meetingId 还没回来时, 缓存 chunks 到内存
  // {index, blob, size}[]
  const chunkBuffer = []

  // 启动时：只恢复【当前会议】的 pending chunks（不只依赖 online 事件）
  // 2026-11-16 审核：禁止扫描/入队所有历史会议 —— completed 会议的 stale pending
  // 会被永久重试并留在 uploadQueue 内存里；历史会议由用户明确进入该会议时再恢复。
  async function resumePending() {
    try {
      const mid = getMid()
      if (!mid) return
      const pending = await idbStore.getPendingChunks(mid)
      pendingCount.value = pending.length
      uploadedCount.value = await idbStore.countUploaded(mid)
      lastChunkIndex.value = await idbStore.getLastChunkIndex(mid)
      if (!pending.length) return
      // enqueue(mid, pending) 内部已按 mid 调 drainQueue；原实现只 drainQueue() 无 id，
      // 队列键是 mid，无 id 永远取不到刚入队的队列 ⇒ 首屏恢复实际从不上传。
      console.log(`[useChunkedRecorder] 恢复当前会议 ${mid} ${pending.length} 个未上传 chunk`)
      uploader.enqueue(mid, pending)
    } catch (err) {
      console.error('[useChunkedRecorder] 恢复 pending 失败:', err)
    }
  }

  // 处理单个 chunk：写 IDB + 触发上传
  function handleChunk({ index, blob, size }) {
    status.value = 'recording'
    lastChunkIndex.value = index
    totalChunks.value = index + 1

    const mid = getMid()
    if (!mid) {
      // v2: meetingId 还没回来, 缓存
      chunkBuffer.push({ index, blob, size })
      pendingCount.value = chunkBuffer.length
      console.log(`[useChunkedRecorder] chunk ${index} 缓存 (meetingId 未就绪, buffer=${chunkBuffer.length})`)
      return
    }

    // 串行化 IDB 写入（避免并发事务）
    writeQueue = writeQueue
      .then(() => idbStore.putChunk(mid, index, blob, { uploaded: false }))
      .then(() => {
        // IDB 写完后立即尝试上传
        return uploader.uploadOne(mid, index, blob).then(() => {
          uploadedCount.value++
          pendingCount.value = Math.max(0, pendingCount.value - 1)
          return idbStore.markChunkUploaded(mid, index)
        }).catch((err) => {
          // v2.1 修复: 4xx 业务错 (401/403/404) 不算"待重传"
          // 401 = token 过期, 需要重新登录 (不是网络问题, 不该累积 pending)
          // 403 = 无权, 重试无用
          // 404 = 端点不存在, 重试无用
          // 只 5xx + !status (网络错) 才累积到 pendingCount
          const status = err?.response?.status
          if (status && status >= 400 && status < 500 && status !== 408 && status !== 429) {
            console.warn(`[useChunkedRecorder] chunk ${index} 4xx 业务错 ${status}, 不累积 pending:`, err?.message || err)
            // 4xx 不需要重传, 不动 pendingCount
            // 同时不调用 markChunkUploaded (chunk 留在 IDB 但不算 pending)
            // P1: 400 "会议不在录音状态" = 后端会议已 stop/后处理触发, 立即停浏览器录音器
            if (status === 400 && !meetingClosedDetected) {
              const detail = err?.response?.data?.detail || ''
              if (typeof detail === 'string' && (detail.includes('录音状态') || detail.includes('recording'))) {
                meetingClosedDetected = true
                console.warn('[useChunkedRecorder] 检测到会议已不在录音状态, 主动停止浏览器录音器')
                ElMessage.warning('会议已结束，录音已自动停止')
                // fire-and-forget: useGlobalRecorder.stop() 是 Promise 但当前不是 async 上下文
                try {
                  const { stop } = useGlobalRecorder()
                  stop().catch(e => console.warn('[useChunkedRecorder] 停止录音器失败:', e))
                } catch (e) {
                  console.warn('[useChunkedRecorder] 调 useGlobalRecorder.stop() 失败:', e)
                }
                try {
                  const { stopRecording } = useRecordingState()
                  stopRecording()
                } catch (e) {
                  console.warn('[useChunkedRecorder] 清录音状态失败:', e)
                }
              }
            }
            return
          }
          // 5xx / 网络错: 保留在 IDB pending 队列, 等待 online 重传
          // v2.2 修复 (2026-07-03): 主动入队 uploadQueue, onOnline 事件能扫描到
          // 之前: 只 pendingCount++ 标 UI, uploadQueue 不知道有这 chunk
          //       → onOnline 触发时 drainQueue 不会扫它
          //       → 必须刷新页面靠 resumePending 才能恢复
          console.warn(`[useChunkedRecorder] chunk ${index} 上传失败 (网络/5xx):`, err?.message || err)
          try {
            uploader.enqueue(mid, [{ chunk_index: index, blob }])
          } catch (enqErr) {
            console.warn(`[useChunkedRecorder] enqueue failed, 将由 IDB 兜底扫到:`, enqErr?.message || enqErr)
          }
          pendingCount.value++
        })
      })
      .catch((err) => {
        // IDB 写失败也要可见 + 进待上传队列，否则 refresh 后无本地副本可补传
        console.error(`[useChunkedRecorder] chunk ${index} IDB 写入失败:`, err)
        pendingCount.value++
        try {
          uploader.enqueue(mid, [{ chunk_index: index, blob }])
        } catch (enqErr) {
          console.warn('[useChunkedRecorder] IDB 失败后 enqueue 也失败:', enqErr?.message || enqErr)
        }
        ElMessage.warning(`录音分片 ${index} 本地保存失败，已加入重试队列`)
      })
  }

  // 手动重试：把 IDB 中未上传的分片重新入队（徽章按钮已禁用，保留供后续调用）
  function drain() {
    const mid = getMid()
    if (!mid) return
    idbStore.getPendingChunks(mid).then((pending) => {
      if (!pending.length) return
      uploader.enqueue(mid, pending)
      pendingCount.value = pending.length
    }).catch((err) => {
      console.warn('[useChunkedRecorder] 手动重传扫描失败:', err?.message || err)
    })
  }

  // v2: watch meetingId 变化, meetingId 回来时 flush buffer
  // isRef 才 watch, 否则 setup 时已有 meetingId 直接走正常路径
  if (isRef(meetingIdRef)) {
    watch(meetingIdRef, (newMid, oldMid) => {
      if (newMid && newMid > 0 && newMid !== oldMid && chunkBuffer.length > 0) {
        const mid = newMid
        const toFlush = chunkBuffer.splice(0)  // 清空 buffer
        pendingCount.value = 0
        console.log(`[useChunkedRecorder] meetingId ${mid} 就绪, flush ${toFlush.length} 个 buffered chunk`)
        // 串行处理, 保持 index 顺序
        for (const c of toFlush) {
          writeQueue = writeQueue
            .then(() => idbStore.putChunk(mid, c.index, c.blob, { uploaded: false }))
            .then(() => uploader.uploadOne(mid, c.index, c.blob).then(() => {
              uploadedCount.value++
              return idbStore.markChunkUploaded(mid, c.index)
            }).catch((err) => {
              console.warn(`[useChunkedRecorder] flush chunk ${c.index} 上传失败:`, err?.message || err)
              pendingCount.value++
            }))
            .catch((err) => {
              console.error(`[useChunkedRecorder] flush chunk ${c.index} IDB 写入失败:`, err)
            })
        }
        // 同时启动 resumePending (可能从 IDB 恢复历史 chunks)
        resumePending()
      }
    }, { immediate: false })
  }

  // 注册回调（不管 meetingId 是否就绪, 都立即注册, 否则会丢早期 chunks）
  unsubscribe = onChunk(handleChunk)

  // 写入元数据（仅在 meetingId 就绪时）
  // P1-5 fix (2026-07-08): 优先用 titleRef.value (reactive), fallback opts.title (旧调用兼容)
  const initialMid = getMid()
  const initialTitle = isRef(opts.titleRef)
    ? opts.titleRef.value
    : opts.title
  // 缓存 started_at 给后续 watch 复用 (避免每次 title 变化都 Date.now() 重置)
  const initialStartedAt = Date.now()
  if (initialMid && initialTitle) {
    idbStore.putMeta(initialMid, { title: initialTitle, started_at: initialStartedAt })
      .catch(err => console.warn('[useChunkedRecorder] 写 meta 失败:', err))
  }

  // P1-5 fix: watch titleRef 变化, 实时更新 IDB meta.title (不影响 started_at)
  // 避免父组件 pageTitle 从 "开始听会" → "正在录音 #N" 后 IDB meta.title 仍是旧值.
  if (isRef(opts.titleRef) && initialMid) {
    const fixedMid = initialMid  // closure 锁定 meetingId (recording 期间不变)
    const fixedStartedAt = initialStartedAt  // closure 锁定 started_at
    watch(opts.titleRef, (newTitle) => {
      if (!newTitle) return
      // upsert: title 变化时只更新 title 字段, 保留首次写入的 started_at
      // 用 closure 锁定的 started_at, 不读 getMeta (避免 IDB 读延迟 + race)
      idbStore.putMeta(fixedMid, { title: newTitle, started_at: fixedStartedAt })
        .catch(err => console.warn('[useChunkedRecorder] 更新 meta.title 失败:', err))
    })
  }

  // 启动时只恢复当前会议的 pending（历史会议由用户进入该会议时再明确恢复）
  resumePending()

  onUnmounted(() => {
    if (unsubscribe) {
      unsubscribe()
      unsubscribe = null
    }
  })

  /**
   * 主动停止：等待所有 in-flight 写入/上传完成，返回最终状态
   * @returns {Promise<void>}
   */
  async function stop() {
    status.value = 'stopped'
    // 等待队列排空
    await writeQueue.catch(() => {})
    // 触发最后一次补传
    const mid = getMid()
    if (mid) {
      const pending = await idbStore.getPendingChunks(mid).catch(() => [])
      if (pending.length > 0) {
        await uploader.uploadAll(mid, pending).catch(err => {
          console.warn('[useChunkedRecorder] 最终补传失败:', err)
        })
      }
    } else if (chunkBuffer.length > 0) {
      // meetingId 一直未到, 但有 buffered chunks → 警告
      console.warn(`[useChunkedRecorder] 停止时 meetingId 仍为 null, ${chunkBuffer.length} 个 chunk 未上传 (会随 stop-recording 一次性 upload-audio 兜底)`)
    }
    if (unsubscribe) {
      unsubscribe()
      unsubscribe = null
    }
  }

  // 2026-11-02 会议 265 事故：分片未传完就关页面 ⇒ 录音只剩浏览器内存/IDB，
  // 而结束阶段的整段重传一旦中断就再也补不上。pending 未清空或仍在录音时，
  // 关闭/刷新页面必须给出浏览器原生确认（浏览器只显示通用文案）。
  function handleBeforeUnload(e) {
    if (pendingCount.value > 0 || status.value === 'recording') {
      e.preventDefault()
      e.returnValue = '录音还有未上传的分片，关闭页面可能丢失录音。'
      return e.returnValue
    }
  }
  if (typeof window !== 'undefined') {
    window.addEventListener('beforeunload', handleBeforeUnload)
    onUnmounted(() => window.removeEventListener('beforeunload', handleBeforeUnload))
  }

  /**
   * 以服务端 upload-status 为准做一次缺口对齐：
   *  - 若 total_chunks < last_chunk_index+1（存在空洞），把本地 index<=last 且未上传的分片重传；
   *  - 把全局起始序号强制设为 max(server.last+1, 本地最大+1)，允许回退去填补空洞。
   */
  async function reconcileFromServer(meetingId) {
    const mid = meetingId || getMid()
    if (!mid) return { gapDetected: false, resent: 0, serverLast: -1 }
    let lastChunkIndex = -1
    let totalChunks = 0
    try {
      const res = await axios.get(`/api/v1/meetings/${mid}/upload-status`, { timeout: 15000 })
      lastChunkIndex = Number(res.data?.last_chunk_index)
      totalChunks = Number(res.data?.total_chunks)
    } catch (err) {
      console.warn('[useChunkedRecorder] reconcile 读 upload-status 失败:', err?.message || err)
      return { gapDetected: false, resent: 0, serverLast: -1 }
    }
    const local = await idbStore.getAllChunks(mid)
    const plan = computeResendPlan(local, { lastChunkIndex, totalChunks })
    const gapDetected = !(Number.isFinite(totalChunks) && totalChunks >= lastChunkIndex + 1)
    if (plan.length) {
      const byIndex = new Map(local.map((c) => [c.chunk_index, c]))
      const items = plan
        .map((i) => ({ chunk_index: i, blob: byIndex.get(i)?.blob }))
        .filter((x) => x.blob)
      if (items.length) {
        console.log(`[useChunkedRecorder] reconcile 补传 ${items.length} 个缺口分片 (server last=${lastChunkIndex}, total=${totalChunks})`)
        uploader.enqueue(mid, items)
      }
    }
    const maxLocal = local.reduce((m, c) => Math.max(m, Number(c.chunk_index)), -1)
    const next = Math.max(lastChunkIndex + 1, maxLocal + 1, 0)
    try {
      useGlobalRecorder().forceChunkStartIndex(next)
    } catch (err) {
      console.warn('[useChunkedRecorder] forceChunkStartIndex 失败:', err?.message || err)
    }
    return { gapDetected, resent: plan.length, serverLast: lastChunkIndex }
  }

  return {
    drain,
    uploadedCount: readonly(uploadedCount),
    pendingCount: readonly(pendingCount),
    lastChunkIndex: readonly(lastChunkIndex),
    totalChunks: readonly(totalChunks),
    status: readonly(status),
    stop,
    reconcileFromServer,
  }
}
