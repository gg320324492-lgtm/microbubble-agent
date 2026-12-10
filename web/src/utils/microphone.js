/**
 * 麦克风采集封装（2026-12-10）
 *
 * 背景：旧实现 `Promise.race([getUserMedia, 5s timeout])` 把「用户在浏览器
 * 权限弹窗上的思考时间」也算进超时 —— 实测用户看弹窗约 5 秒后正要点击，
 * 前端已判定失败并回滚会议。超时兜底本来只该覆盖「WebView 既不 resolve
 * 也不 reject」的卡死场景，不应覆盖等待授权。
 *
 * 本模块按 Permissions API 的麦克风状态选择超时：
 * - granted：设备打开应很快，10s 兜底（防 WebView 卡死）
 * - prompt / unknown：用户正在选择（或浏览器不支持查询），给 5 分钟
 * - denied：直接抛 NotAllowedError，不弹无意义的设备请求
 *
 * 超时后若底层 getUserMedia 迟到 resolve，会 stop 掉 tracks，避免麦克风常开。
 */

export const MIC_TIMEOUT_GRANTED_MS = 10_000
export const MIC_TIMEOUT_PROMPT_MS = 300_000

export class MicrophoneError extends Error {
  constructor(message, code, name = 'MicrophoneError') {
    super(message)
    this.name = name
    this.code = code
  }
}

/** 查询麦克风权限状态；不支持（Firefox 等）或异常时返回 'unknown'。 */
export async function getMicrophonePermissionState() {
  try {
    if (typeof navigator === 'undefined' || !navigator.permissions?.query) return 'unknown'
    const status = await navigator.permissions.query({ name: 'microphone' })
    return status?.state || 'unknown'
  } catch {
    return 'unknown'
  }
}

const GUM_ERROR_HINTS = {
  NotAllowedError: '麦克风权限被拒绝, 请在浏览器设置中允许麦克风访问。',
  PermissionDeniedError: '麦克风权限被拒绝, 请在浏览器设置中允许麦克风访问。',
  NotFoundError: '未检测到麦克风设备, 请检查硬件连接。',
  NotReadableError: '麦克风被其他程序占用, 请关闭后重试。',
  NotSupportedError: '当前浏览器不支持录音, 请使用 Chrome / Edge / Safari 14+ 浏览器。',
  SecurityError: '当前页面不安全, 请使用 HTTPS 或 localhost 访问。',
  AbortError: '录音启动被中断, 请重试。',
}

function normalizeGumError(err) {
  if (err instanceof MicrophoneError) return err
  const name = err?.name || 'Error'
  return new MicrophoneError(
    GUM_ERROR_HINTS[name] || err?.message || '麦克风启动失败',
    name,
    name,
  )
}

/**
 * 权限感知的 getUserMedia。
 * @param {MediaStreamConstraints} constraints
 * @returns {Promise<MediaStream>}
 */
export async function getUserMediaWithTimeout(constraints = { audio: true }) {
  if (typeof navigator === 'undefined' || !navigator.mediaDevices?.getUserMedia) {
    throw new MicrophoneError(
      GUM_ERROR_HINTS.NotSupportedError,
      'NOT_SUPPORTED',
      'NotSupportedError',
    )
  }

  const permState = await getMicrophonePermissionState()
  if (permState === 'denied') {
    throw new MicrophoneError(
      GUM_ERROR_HINTS.NotAllowedError,
      'PERMISSION_DENIED',
      'NotAllowedError',
    )
  }

  // granted ⇒ 不会再有弹窗，超时只兜设备卡死；prompt/unknown ⇒ 等用户决定。
  const timeoutMs = permState === 'granted'
    ? MIC_TIMEOUT_GRANTED_MS
    : MIC_TIMEOUT_PROMPT_MS

  const gumPromise = navigator.mediaDevices.getUserMedia(constraints)

  return new Promise((resolve, reject) => {
    let settled = false
    const timer = setTimeout(() => {
      if (settled) return
      settled = true
      reject(new MicrophoneError(
        permState === 'prompt'
          ? '等待麦克风授权超时, 请在浏览器地址栏允许麦克风后重试。'
          : `麦克风启动超时 (${Math.round(timeoutMs / 1000)}s), 浏览器可能不支持 (HarmonyOS ArkWeb / 企业微信 X5)。`,
        'TIMEOUT',
        'TimeoutError',
      ))
      // 迟到 resolve 的流必须关闭，否则麦克风会一直开着。
      gumPromise
        .then((stream) => stream?.getTracks?.().forEach((t) => t.stop()))
        .catch(() => {})
    }, timeoutMs)

    gumPromise.then(
      (stream) => {
        if (settled) {
          stream.getTracks().forEach((t) => t.stop())
          return
        }
        settled = true
        clearTimeout(timer)
        resolve(stream)
      },
      (err) => {
        if (settled) return
        settled = true
        clearTimeout(timer)
        reject(normalizeGumError(err))
      },
    )
  })
}
