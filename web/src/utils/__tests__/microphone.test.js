/**
 * microphone.test.js — 权限感知 getUserMedia 回归（2026-12-10）
 *
 * 核心回归：浏览器权限弹窗期间（state=prompt）不能套用 10s 设备超时，
 * 否则用户看弹窗稍久就被误判「浏览器不支持」并回滚录音（会议 314 实测）。
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import {
  getUserMediaWithTimeout,
  MIC_TIMEOUT_GRANTED_MS,
  MIC_TIMEOUT_PROMPT_MS,
} from '../microphone'

const origPermissions = Object.getOwnPropertyDescriptor(navigator, 'permissions')
const origMediaDevices = Object.getOwnPropertyDescriptor(navigator, 'mediaDevices')
const origSetTimeout = globalThis.setTimeout

function setPermission(state) {
  Object.defineProperty(navigator, 'permissions', {
    configurable: true,
    value: { query: vi.fn(async () => ({ state })) },
  })
}

function setPermissionQuery(impl) {
  Object.defineProperty(navigator, 'permissions', {
    configurable: true,
    value: { query: impl },
  })
}

function setGetUserMedia(impl) {
  Object.defineProperty(navigator, 'mediaDevices', {
    configurable: true,
    value: { getUserMedia: impl },
  })
}

function fakeStream() {
  const stop = vi.fn()
  return { stream: { getTracks: () => [{ stop }] }, stop }
}

beforeEach(() => {
  vi.useFakeTimers()
})

afterEach(() => {
  vi.useRealTimers()
  if (origPermissions) Object.defineProperty(navigator, 'permissions', origPermissions)
  else delete navigator.permissions
  if (origMediaDevices) Object.defineProperty(navigator, 'mediaDevices', origMediaDevices)
  else delete navigator.mediaDevices
  globalThis.setTimeout = origSetTimeout
})

describe('getUserMediaWithTimeout（权限感知）', () => {
  it('granted + 正常返回：透传 stream', async () => {
    setPermission('granted')
    const { stream } = fakeStream()
    setGetUserMedia(vi.fn(async () => stream))

    const p = getUserMediaWithTimeout()
    await vi.advanceTimersByTimeAsync(0)
    await expect(p).resolves.toBe(stream)
  })

  it('granted + 设备卡死：10s 超时（仍保留 WebView 兜底）', async () => {
    setPermission('granted')
    setGetUserMedia(vi.fn(() => new Promise(() => {})))

    const p = getUserMediaWithTimeout()
    p.catch(() => {})
    await vi.advanceTimersByTimeAsync(MIC_TIMEOUT_GRANTED_MS - 1)
    await Promise.resolve()
    let settled = false
    p.then(() => { settled = true }, () => { settled = true })
    await vi.advanceTimersByTimeAsync(0)
    expect(settled).toBe(false)

    await vi.advanceTimersByTimeAsync(1)
    await expect(p).rejects.toMatchObject({ name: 'TimeoutError', code: 'TIMEOUT' })
  })

  it('prompt + 用户看权限弹窗 9s：不得判失败（回归：会议 314）', async () => {
    setPermission('prompt')
    setGetUserMedia(vi.fn(() => new Promise(() => {})))

    const p = getUserMediaWithTimeout()
    p.catch(() => {})
    let settled = false
    p.then(() => { settled = true }, () => { settled = true })

    await vi.advanceTimersByTimeAsync(9_000)
    expect(settled).toBe(false)

    // 用户可以慢慢点；在 5 分钟上限之前都不应失败
    await vi.advanceTimersByTimeAsync(MIC_TIMEOUT_PROMPT_MS - 9_000 - 1)
    expect(settled).toBe(false)

    await vi.advanceTimersByTimeAsync(1)
    await expect(p).rejects.toMatchObject({
      name: 'TimeoutError',
      code: 'TIMEOUT',
    })
    await expect(p).rejects.toThrow(/等待麦克风授权超时/)
  })

  it('denied：立即抛 NotAllowedError，不调用 getUserMedia', async () => {
    setPermission('denied')
    const gum = vi.fn()
    setGetUserMedia(gum)

    const p = getUserMediaWithTimeout()
    await expect(p).rejects.toMatchObject({ name: 'NotAllowedError', code: 'PERMISSION_DENIED' })
    expect(gum).not.toHaveBeenCalled()
  })

  it('Permissions API 不可用：按 prompt 处理（长超时），不误杀', async () => {
    setPermissionQuery(vi.fn(async () => { throw new Error('not supported') }))
    setGetUserMedia(vi.fn(() => new Promise(() => {})))

    const p = getUserMediaWithTimeout()
    p.catch(() => {})
    let settled = false
    p.then(() => { settled = true }, () => { settled = true })

    await vi.advanceTimersByTimeAsync(MIC_TIMEOUT_GRANTED_MS + 1_000)
    expect(settled).toBe(false)

    await vi.advanceTimersByTimeAsync(MIC_TIMEOUT_PROMPT_MS)
    await expect(p).rejects.toMatchObject({ code: 'TIMEOUT' })
  })

  it('getUserMedia 拒绝 NotAllowedError：归一化为可读提示', async () => {
    setPermission('prompt')
    setGetUserMedia(vi.fn(async () => {
      const e = new Error('Permission denied')
      e.name = 'NotAllowedError'
      throw e
    }))

    const p = getUserMediaWithTimeout()
    await expect(p).rejects.toMatchObject({ name: 'NotAllowedError' })
    await expect(p).rejects.toThrow(/麦克风权限被拒绝/)
  })

  it('超时后迟到 resolve：立即 stop 所有 track，避免麦克风常开', async () => {
    setPermission('granted')
    let resolveGum
    const { stream, stop } = fakeStream()
    setGetUserMedia(vi.fn(() => new Promise((resolve) => { resolveGum = resolve })))

    const p = getUserMediaWithTimeout()
    p.catch(() => {})
    await vi.advanceTimersByTimeAsync(MIC_TIMEOUT_GRANTED_MS)
    await expect(p).rejects.toMatchObject({ name: 'TimeoutError' })

    resolveGum(stream)
    await vi.advanceTimersByTimeAsync(0)
    expect(stop).toHaveBeenCalled()
  })
})
