import { defineAsyncComponent, defineComponent, h } from 'vue'
import { useViewport } from '@/composables/useViewport'

/**
 * 路由级响应式桌面/移动双栈。
 *
 * 2026-11-30 深度修复：
 * - 旧实现只在路由首次解析时按 window 宽度选一次组件；MainLayout 却按
 *   `<1024` 实时切换，导致 768–1023 出现「桌面页面 + 移动底栏」混合界面。
 * - 旧实现跨断点依赖 router.replace，但同一路径的 replace 不会重新解析
 *   route component，切换不可靠。
 *
 * 新实现：路由 component 是一个稳定的响应式适配器，内部按 useViewport().isMobile
 * 直接切换桌面/移动异步组件。断点统一由 useViewport 的 isMobile（<1024）决定。
 */

// Vite 静态分析：glob 会让所有匹配文件都被打包
const desktopModules = import.meta.glob('@/views/**/*.vue')
const mobileModules = import.meta.glob('@/views/mobile/**/*.vue')

function resolveKey(prefix, path) {
  // 把 'chat/ChatViewSSE' 转成 '/src/views/chat/ChatViewSSE.vue'
  return `/src/views/${prefix}${path}.vue`
}

function asyncOf(loader) {
  return loader ? defineAsyncComponent(loader) : null
}

/**
 * 动态加载桌面版或移动版组件。
 *
 * 返回的是普通组件（不是 async loader），所以 Vue Router 不会报
 * "Component defined using defineAsyncComponent()"；真正的异步加载发生在
 * 适配器内部，并且会随 isMobile 变化自动换组件。
 *
 * @param {string} desktopPath 相对 @/views/ 的路径
 * @param {string} mobilePath 相对 @/views/mobile/ 的路径
 * @returns {import('vue').Component}
 */
export function resolveMobileComponent(desktopPath, mobilePath) {
  const desktopLoader = desktopModules[resolveKey('', desktopPath)]
  const mobileLoader = mobilePath
    ? mobileModules[resolveKey('mobile/', mobilePath)]
    : null

  if (!desktopLoader && !mobileLoader) {
    console.warn(`[resolveMobile] 未找到组件: ${desktopPath} / ${mobilePath}`)
    return defineComponent({
      name: `MissingRoute:${desktopPath}`,
      render: () => null,
    })
  }

  const DesktopView = asyncOf(desktopLoader)
  const MobileView = asyncOf(mobileLoader)

  return defineComponent({
    name: `AdaptiveRoute:${desktopPath}`,
    inheritAttrs: false,
    setup(_, { attrs, slots }) {
      const { isMobile } = useViewport()
      return () => {
        const target = isMobile.value && MobileView ? MobileView : (DesktopView || MobileView)
        return target ? h(target, { ...attrs }, slots) : null
      }
    },
  })
}

/**
 * 仅桌面端组件。
 */
export function resolveComponent(desktopPath) {
  const loader = desktopModules[resolveKey('', desktopPath)]
  return defineAsyncComponent(loader)
}

/**
 * 仅移动端组件（桌面版缺失时显示占位）。
 */
export function resolveMobileOnly(mobilePath) {
  const loader = mobileModules[resolveKey('mobile/', mobilePath)]
  return loader ? defineAsyncComponent(loader) : defineComponent({
    name: `MissingMobileRoute:${mobilePath}`,
    render: () => null,
  })
}

export default resolveMobileComponent
