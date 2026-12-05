/**
 * 应用内缩放（2026-12-05）。
 *
 * ## 为什么改根字号而不是 transform: scale
 *
 * `transform` 不触发重排：文字仍在原布局宽度里换行，缩小时必然溢出/错位。
 * 改根字号让**全部 rem 尺寸同比例变化且一起重排** —— 这是「缩小后不错位」的唯一
 * 正确做法。地基在 `assets/paper-foundation.css`：根字号 = `--ui-zoom` × 视口连续函数。
 *
 * ## 丝滑：JS 逐帧补间，不是 CSS transition
 *
 * 实测（逐帧采样 21 帧）：`html { transition: --ui-zoom 180ms }` 声明生效，但
 * **依赖该自定义属性的 `font-size` 在点击后第 0 帧就已到终值** —— 画面是跳变。
 * 故改用 `requestAnimationFrame` 逐帧写同一个变量，跨浏览器确定，不引入动效库。
 *
 * ## 不劫持浏览器缩放
 *
 * `Ctrl +/-` 是浏览器自己的缩放，劫持它等于剥夺用户的能力。本 composable 只用
 * `Alt +` / `Alt -` / `Alt 0`，浏览器缩放照常可用 —— 而我们的布局对**视口宽度连续
 * 适应**，所以浏览器缩放同样不会错位。
 */
import { ref, watch } from 'vue'

const KEY = 'mnb:ui-zoom'
export const ZOOM_MIN = 0.8
export const ZOOM_MAX = 1.5
export const ZOOM_STEP = 0.1
export const ZOOM_DURATION_MS = 180

const zoom = ref(1)       // 目标值（界面显示用）
const applied = ref(1)    // 当前真正写进 CSS 的值（补间过程中落后于目标）
let initialized = false
let rafId = 0

function clamp(v: number): number {
  return Math.min(ZOOM_MAX, Math.max(ZOOM_MIN, Math.round(v * 100) / 100))
}

function write(v: number): void {
  applied.value = v
  if (typeof document === 'undefined') return
  document.documentElement.style.setProperty('--ui-zoom', v.toFixed(4))
}

function prefersReducedMotion(): boolean {
  return typeof window !== 'undefined'
    && window.matchMedia?.('(prefers-reduced-motion: reduce)').matches === true
}

/** easeOutCubic —— 与方向的「零回弹、只向上」纪律一致：起步快、收尾稳、不回弹。 */
function easeOutCubic(t: number): number {
  return 1 - Math.pow(1 - t, 3)
}

function tweenTo(target: number): void {
  if (typeof window === 'undefined') {
    write(target)
    return
  }
  if (rafId) {
    cancelAnimationFrame(rafId)
    rafId = 0
  }
  if (prefersReducedMotion() || Math.abs(target - applied.value) < 0.001) {
    write(target)
    return
  }
  const from = applied.value
  // 计时起点取在**第一帧回调里**，不是点击那一刻：
  // 主线程正忙时（实测：页面刚渲染完 200 行列表）首帧可能晚到 180ms 以上，
  // 从点击时刻起算会让补间直接跳到终值 —— 那就又变成「跳变」了。
  let t0: number | null = null
  const step = (now: number) => {
    if (t0 === null) t0 = now
    const k = Math.min(1, (now - t0) / ZOOM_DURATION_MS)
    write(from + (target - from) * easeOutCubic(k))
    if (k < 1) {
      rafId = requestAnimationFrame(step)
    } else {
      rafId = 0
      write(target)
    }
  }
  rafId = requestAnimationFrame(step)
}

function read(): number {
  try {
    const raw = localStorage.getItem(KEY)
    if (!raw) return 1
    const n = Number(raw)
    return Number.isFinite(n) ? clamp(n) : 1
  } catch {
    return 1
  }
}

function persist(v: number): void {
  try {
    localStorage.setItem(KEY, String(v))
  } catch {
    /* 隐私模式下 localStorage 不可写：缩放仍然生效，只是不持久 */
  }
}

export function zoomIn(): void {
  zoom.value = clamp(zoom.value + ZOOM_STEP)
}
export function zoomOut(): void {
  zoom.value = clamp(zoom.value - ZOOM_STEP)
}
export function zoomReset(): void {
  zoom.value = 1
}

export function useUiZoom() {
  if (!initialized && typeof window !== 'undefined') {
    initialized = true
    zoom.value = read()
    write(zoom.value)          // 初始化不补间：首屏不该有缩放动画
    watch(zoom, (v) => {
      tweenTo(v)
      persist(v)
    })
    window.addEventListener('keydown', (e) => {
      if (!e.altKey || e.ctrlKey || e.metaKey) return
      if (e.key === '=' || e.key === '+') {
        e.preventDefault()
        zoomIn()
      } else if (e.key === '-' || e.key === '_') {
        e.preventDefault()
        zoomOut()
      } else if (e.key === '0') {
        e.preventDefault()
        zoomReset()
      }
    })
  }
  return { zoom, applied, zoomIn, zoomOut, zoomReset, ZOOM_MIN, ZOOM_MAX, ZOOM_STEP }
}
