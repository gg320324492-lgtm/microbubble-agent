/**
 * resolveMobileComponent — 路由级响应式桌面/移动双栈
 *
 * ⚠️ 契约变更（2026-11-30，commit 4c87fd6ae）：
 *   旧：resolveMobileComponent(d, m) 返回 **loader 函数** `() => Promise<Component>`，
 *       在调用时才按当时的 window.innerWidth 选一次。
 *   新：返回**稳定的适配器组件** `AdaptiveRoute:<desktopPath>`，内部用
 *       useViewport().isMobile 响应式切换桌面/移动异步组件。
 *
 *   改的原因（写在同一 commit 的注释里）：旧实现只在路由首次解析时选一次，
 *   而 MainLayout 按 <1024 实时切换 ⇒ 768–1023 出现「桌面页面 + 移动底栏」
 *   混合界面；跨断点依赖 router.replace 也不可靠（同路径 replace 不会重新
 *   解析 component）。
 *
 * 本测试文件原本停在旧契约上（断言返回的组件名就是 MobileDriveView /
 * DesktopDriveView），实现改了之后 4 例全红。**是测试过期，不是实现回归。**
 * 现按新契约重写：断言适配器在移动/桌面宽度下分别渲染出正确的子组件。
 *
 * ⚠️ 2026-11-30 二次修正（本次）：首版等待逻辑只轮询 40×15ms = 600ms，
 * 而 DesktopDriveView 是 2300 行的巨型组件，**首次动态 import 实测 2177ms**
 * ⇒ 桌面用例永远拿到 null（移动端组件较小所以侥幸通过）。
 * 现改用 vi.waitFor（默认 15s 上限，轮询直到成功），不再自己数 tick。
 * 同时给挂载注入 memory router —— MobileDriveView 的 setup 里有
 * `watch(() => route.query.tab, ...)`，无 router 会抛未处理异常（噪声会干扰
 * 其他用例的判定）。
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { mount } from '@vue/test-utils'
import { nextTick } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'

import { resolveMobileComponent } from '@/utils/resolveMobile'
import { useViewportRef } from '@/composables/useViewport'

function setViewport(width) {
  Object.defineProperty(window, 'innerWidth', {
    value: width,
    writable: true,
    configurable: true,
  })
  // 适配器读的是 useViewport() 的 isMobile = width < 1024，
  // 直接改全局 viewport ref 即可驱动它。
  useViewportRef().value = { width, height: 800, dpr: 1 }
}

function makeRouter() {
  return createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/:all(.*)', component: { template: '<div />' } }],
  })
}

/** 适配器 → AsyncComponentWrapper → 真正的组件，逐层下钻取组件名。 */
function drillName(vnode) {
  let v = vnode
  let guard = 0
  while (v && guard++ < 8) {
    const t = v.component && v.component.type
    const n = t && (t.name || t.__name)
    // AsyncComponentWrapper 是壳，继续往里找
    if (n && n !== 'AsyncComponentWrapper' && !n.startsWith('AsyncComponent')) {
      return n
    }
    v = v && v.component ? v.component.subTree : null
  }
  return null
}

/**
 * 挂载适配器并等异步子组件真正渲染出来，返回实际渲染的组件名。
 *
 * ⚠️ 不能用固定次数 tick 等待：桌面组件首次 import 实测 ~2.2s。
 * vi.waitFor 会一直轮询到成功或超时（15s）。
 */
async function settledName(wrapper) {
  let name = null
  await vi.waitFor(
    async () => {
      await nextTick()
      name = drillName(wrapper.vm.$.subTree)
      if (!name) throw new Error('async component not settled yet')
    },
    { timeout: 15000, interval: 30 },
  )
  return name
}

async function renderAdapter(desktopPath, mobilePath, width) {
  setViewport(width)
  const Adapter = resolveMobileComponent(desktopPath, mobilePath)
  const router = makeRouter()
  await router.push('/')
  await router.isReady()
  const wrapper = mount(Adapter, { global: { plugins: [router] } })
  try {
    return await settledName(wrapper)
  } finally {
    wrapper.unmount()
  }
}

beforeEach(() => {
  setViewport(1280)
})

describe('resolveMobileComponent 响应式适配器', () => {
  it('适配器组件名标识桌面路径（稳定，不随断点变化）', () => {
    setViewport(375)
    const a = resolveMobileComponent('DesktopDriveView', 'MobileDriveView')
    setViewport(1280)
    const b = resolveMobileComponent('DesktopDriveView', 'MobileDriveView')

    // 同一个桌面路径 ⇒ 同一个名字（这是「稳定适配器」的定义）
    expect(a.name).toBe('AdaptiveRoute:DesktopDriveView')
    expect(b.name).toBe('AdaptiveRoute:DesktopDriveView')
  })

  it('移动宽度（375）下渲染 MobileDriveView', async () => {
    const name = await renderAdapter('DesktopDriveView', 'MobileDriveView', 375)
    expect(name).toBe('MobileDriveView')
  })

  it('桌面宽度（1280）下渲染 DesktopDriveView', async () => {
    const name = await renderAdapter('DesktopDriveView', 'MobileDriveView', 1280)
    expect(name).toBe('DesktopDriveView')
  })

  it('平板宽度（900）也走移动版（断点 <1024）', async () => {
    // 这条守的是当初修 bug 的核心场景：768–1023 不能出现桌面页面 + 移动底栏
    const name = await renderAdapter('DesktopDriveView', 'MobileDriveView', 900)
    expect(name).toBe('MobileDriveView')
  })

  it('移动文件缺失时回退到桌面版', async () => {
    const name = await renderAdapter('DesktopDriveView', 'MissingDriveView', 375)
    expect(name).toBe('DesktopDriveView')
  })

  it('跨断点切换时组件跟着换（无需重建适配器）', async () => {
    setViewport(1280)
    const Adapter = resolveMobileComponent('DesktopDriveView', 'MobileDriveView')
    const router = makeRouter()
    await router.push('/')
    await router.isReady()
    const wrapper = mount(Adapter, { global: { plugins: [router] } })

    try {
      expect(await settledName(wrapper)).toBe('DesktopDriveView')

      // 切到移动宽度 —— 适配器内部是响应式的，应自动换组件
      setViewport(375)
      await nextTick()
      expect(await settledName(wrapper)).toBe('MobileDriveView')
    } finally {
      wrapper.unmount()
    }
  })
})
