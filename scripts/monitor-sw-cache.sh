#!/bin/bash
# monitor-sw-cache.sh
# Service Worker 永久下线监控（判据反转，2026-12-10）
#
# 历史:
# - W73 第 1 批 B-2: 起于「SW 缓存污染检测」，当时 sw.js 仍在用。
# - 2026-06-13 事故 (08f440f → 747a735): SW 缓存 octet-stream 响应，修复靠 BUMP
#   SW_VERSION + activate 清 cache。
# - 2026-12-10: PWA 源码 (web/src/sw.js) 与 dist/sw.js 全部移除，
#   浏览器端老 SW 只靠 web/src/main.js 顶部的一次性注销兜底。
#
# 判据 (PWA 永久下线):
#   1. 服务器 /sw.js 必须 410（浏览器收到即卸载残留 SW）
#   2. web/dist/sw.js 不得存在
#   3. web/src/sw.js 不得存在
#   4. main.js 顶部必须保留老 SW 注销 + 清 Cache Storage（迁移兜底）
#
# webhook payload 键保持兼容（tests/test_hotfix_webhook_e2e.py 静态断言）:
#   sw_version / cache_keys_count / cache_purge_status
#
# 退出码: 0=正常（SW 确实不存在）, 1=异常（SW 回潮或 410 丢失）, 2=执行错误

set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$SCRIPT_DIR/lib/webhook_payload.sh"

SITE_URL="${SITE_URL:-https://xiaoqi.studio}"
WEB_DIR="${WEB_DIR:-/opt/microbubble-agent/web}"
LOG_FILE="${LOG_FILE:-/var/log/microbubble-agent/sw-cache-monitor.log}"
WEBHOOK_URL="${WEBHOOK_URL:-}"
export WEBHOOK_URL
ALERT_LOG_FILE="${ALERT_LOG_FILE:-/var/log/microbubble-agent/alert.log}"
export ALERT_LOG_FILE

log() {
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*" | tee -a "$LOG_FILE"
}

SW_VERSION="absent"
CACHE_KEYS_COUNT=0

# ---- 1. 服务器 /sw.js 必须 410 ----
SW_CODE=$(curl -sk -o /dev/null -w "%{http_code}" "$SITE_URL/sw.js" 2>&1)
SW_CT=$(curl -sk -o /dev/null -w "%{content_type}" "$SITE_URL/sw.js" 2>&1)
log "/sw.js: HTTP $SW_CODE, Content-Type: $SW_CT (期望 410, PWA 永久下线)"

if [ "$SW_CODE" != "410" ]; then
    notify_alert "sw-cache-monitor" "critical" "sw.js 应为 410 (PWA 永久下线)" \
        "{\"sw_version\":\"$SW_VERSION\",\"cache_keys_count\":$CACHE_KEYS_COUNT,\"cache_purge_status\":\"sw_regression\",\"http_code\":$SW_CODE,\"expected\":410,\"fix_ref\":\"nginx location = /sw.js { return 410; }\"}" || exit 1
    log "  修复: 检查 nginx/cloud/tunnel.conf 与 nginx/conf.d/default-http.conf 的 /sw.js 410 规则"
    exit 1
fi

# ---- 2. dist/sw.js 不得存在 ----
if [ -f "$WEB_DIR/dist/sw.js" ]; then
    notify_alert "sw-cache-monitor" "critical" "dist/sw.js 重新出现（PWA 回潮）" \
        "{\"sw_version\":\"$SW_VERSION\",\"cache_keys_count\":$CACHE_KEYS_COUNT,\"cache_purge_status\":\"dist_regression\",\"expected\":\"absent\",\"fix_ref\":\"PWA 已永久下线，删除构建产物中的 sw.js\"}" || exit 1
    log "  修复: 删除 web/dist/sw.js，确认 vite.config.js 不含 VitePWA"
    exit 1
fi
log "dist/sw.js 不存在 — 符合 PWA 永久下线状态"

# ---- 3. src/sw.js 不得存在 ----
if [ -f "$WEB_DIR/src/sw.js" ]; then
    notify_alert "sw-cache-monitor" "critical" "src/sw.js 重新出现（PWA 回潮）" \
        "{\"sw_version\":\"$SW_VERSION\",\"cache_keys_count\":$CACHE_KEYS_COUNT,\"cache_purge_status\":\"src_regression\",\"expected\":\"absent\",\"fix_ref\":\"PWA 已永久下线，见 CLAUDE.md 与 tests/test_no_pwa.py\"}" || exit 1
    log "  修复: 删除 web/src/sw.js"
    exit 1
fi
log "src/sw.js 不存在 — 符合 PWA 永久下线状态"

# ---- 4. 迁移兜底必须保留: main.js 注销老 SW + 清 Cache Storage ----
MAIN_JS="$WEB_DIR/src/main.js"
if [ ! -f "$MAIN_JS" ]; then
    notify_alert "sw-cache-monitor" "critical" "main.js 不存在" \
        "{\"sw_version\":\"$SW_VERSION\",\"cache_keys_count\":$CACHE_KEYS_COUNT,\"cache_purge_status\":\"main_js_missing\",\"expected\":\"present\",\"fix_ref\":\"web/src/main.js 顶部必须保留老 SW 注销 + 清 Cache Storage\"}" || exit 1
    exit 1
fi

if ! grep -q "getRegistrations()" "$MAIN_JS" || ! grep -q "caches.delete(k)" "$MAIN_JS"; then
    notify_alert "sw-cache-monitor" "critical" "main.js 缺少老 SW 注销 / 清 Cache Storage 兜底" \
        "{\"sw_version\":\"$SW_VERSION\",\"cache_keys_count\":$CACHE_KEYS_COUNT,\"cache_purge_status\":\"unregister_hook_missing\",\"expected\":\"present\",\"fix_ref\":\"恢复 web/src/main.js 顶部的迁移兜底\"}" || exit 1
    exit 1
fi
log "main.js 迁移兜底在位 (getRegistrations + caches.delete)"

log "SW 永久下线状态正常 (no sw.js in dist/src, /sw.js=$SW_CODE, 兜底在位)"
exit 0
