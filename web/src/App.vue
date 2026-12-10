<template>
  <el-config-provider :locale="zhCn">
    <router-view v-slot="{ Component, route }">
      <Suspense>
        <component
          :is="Component"
          v-if="Component"
          :key="routeViewKey"
        />

        <template #fallback>
          <RouterFallbackSkeleton />
        </template>
      </Suspense>
    </router-view>

    <!-- 离线检测提示横幅 -->
    <Transition name="offline-banner">
      <div v-if="showOfflineBanner" class="offline-banner">
        <span class="offline-icon">📡</span>
        <span class="offline-text">网络已断开，部分功能可能不可用</span>
        <button
          type="button"
          class="offline-retry"
          @click="checkOnline"
        >重试</button>
      </div>
    </Transition>

    <!-- PWA 安装提示（beforeinstallprompt 事件触发） -->
    <InstallPrompt :deferred-prompt="deferredInstallPrompt" />

    <!-- PWA 更新提示（SW_UPDATED 事件，全局挂载不受路由切换影响） -->
    <PwaUpdateToast />
  </el-config-provider>
</template>

<script setup>
/**
 * App.vue — 全局应用壳
 *
 * PR #1 基建：
 * - useAdaptiveRoute 监听 resize → router.replace 重选组件
 *
 * PR #9 新增：
 * - Suspense + RouterFallbackSkeleton 路由级骨架屏
 * - 离线检测横幅（online/offline 事件 + 手动重试）
 */
import { ref, computed, onMounted, onUnmounted } from 'vue'
import { buildRouteViewKey } from '@/utils/routeViewKey'
import { useRoute } from 'vue-router'
import zhCn from 'element-plus/dist/locale/zh-cn.mjs'
import { useAdaptiveRoute } from '@/composables/useAdaptiveRoute'
import { useUiZoom } from '@/composables/useUiZoom'
import RouterFallbackSkeleton from '@/components/common/RouterFallbackSkeleton.vue'
import InstallPrompt from '@/components/InstallPrompt.vue'
import PwaUpdateToast from '@/components/PwaUpdateToast.vue'

const route = useRoute()

// 2026-11-09: 路由视图 key 不能再用 `route.fullPath`。
// 会议/知识库/项目统计等页面用 `?tab=` 同步 TabStrip（router.replace），
// fullPath 一变 ⇒ 整棵路由组件被 Vue 强制卸载重建 ⇒ `<audio>` 元素随之销毁，
// 播放中的录音被直接打断（用户截图：切「会议纪要 / 转录记录 / 发言统计」就停）。
// query 只是视图内部状态，不是另一份资源；path + params 才是资源身份。
// 桌面/移动双栈由 resolveMobileComponent 在首次解析时选定具体组件并缓存，
// 跨断点时 useAdaptiveRoute 仍会 router.replace；见 utils/routeViewKey.js 的
// 「仅忽略 tab、其它 query/hash 变化仍重建」契约 —— 不把全部 query 都从 key 里删掉，
// 避免 resume/search/id/list 这类深链初始化语义被悄悄改掉。
const routeViewKey = computed(() => buildRouteViewKey(route))

// PR #1：启动路由级响应式
useAdaptiveRoute()

// 应用内缩放（Alt +/-/0）：模块级单例 + 幂等守卫，挂在外壳让全站生效。
// 根字号地见 assets/paper-foundation.css（rem 同步缩放，缩小不错位）。
useUiZoom()

// PR #10：PWA beforeinstallprompt 事件捕获（传给 InstallPrompt 组件）
const deferredInstallPrompt = ref(null)
let beforeInstallHandler = null

// PR #9：离线检测
const showOfflineBanner = ref(false)
let onlineHandler = null
let offlineHandler = null

function setOnline() {
  showOfflineBanner.value = false
}

function setOffline() {
  showOfflineBanner.value = true
}

function checkOnline() {
  if (typeof navigator !== 'undefined' && navigator.onLine) {
    setOnline()
    // 可选：window.location.reload() 重新尝试请求
  } else {
    setOffline()
  }
}

onMounted(() => {
  if (typeof navigator !== 'undefined') {
    onlineHandler = setOnline
    offlineHandler = setOffline
    window.addEventListener('online', onlineHandler)
    window.addEventListener('offline', offlineHandler)
    if (!navigator.onLine) setOffline()
  }

  // PR #10：捕获 beforeinstallprompt，阻止浏览器默认 mini-infobar
  // App.vue 顶层捕获后注入 InstallPrompt 组件，让用户在我们自定义 UI 中决定
  beforeInstallHandler = (e) => {
    e.preventDefault()
    deferredInstallPrompt.value = e
  }
  window.addEventListener('beforeinstallprompt', beforeInstallHandler)
})

onUnmounted(() => {
  if (typeof window !== 'undefined') {
    if (onlineHandler) window.removeEventListener('online', onlineHandler)
    if (offlineHandler) window.removeEventListener('offline', offlineHandler)
    if (beforeInstallHandler) window.removeEventListener('beforeinstallprompt', beforeInstallHandler)
  }
})
</script>

<style>
/* 全局 body 字体（保持与原 App.vue 一致） */
body {
  font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, 'Helvetica Neue', Arial, sans-serif;
  background-color: var(--color-bg-page);
}

#app {
  /* PR #1：移动端用 dvh 修复 */
  height: var(--vh, 100vh);
  min-height: 100vh;
}

/* PR #9: 离线检测横幅 */
.offline-banner {
  position: fixed;
  bottom: calc(var(--tabbar-height, 56px) + 12px + var(--sab, 0px));
  left: 12px;
  right: 12px;
  z-index: 5000;
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 10px 14px;
  background: var(--color-warning, #E6A23C);
  /* stylelint-disable-next-line color-named */
  color: white;
  border-radius: var(--radius-md);
  font-size: 13px;
  box-shadow: 0 4px 12px rgba(230, 162, 60, 0.3);
}
.offline-icon { font-size: 18px; flex-shrink: 0; }
.offline-text { flex: 1; }
.offline-retry {
  background: rgba(255, 255, 255, 0.25);
  border: none;
  /* stylelint-disable-next-line color-named */
  color: white;
  padding: 4px 12px;
  border-radius: var(--radius-sm);
  font-size: 12px;
  cursor: pointer;
  font-weight: var(--font-weight-medium, 500);
}
.offline-retry:active { background: rgba(255, 255, 255, 0.4); }

.offline-banner-enter-active, .offline-banner-leave-active {
  transition: transform 0.3s var(--ease-bounce), opacity 0.3s;
}
.offline-banner-enter-from, .offline-banner-leave-to {
  transform: translateY(100%);
  opacity: 0;
}
</style>