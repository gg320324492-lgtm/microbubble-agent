#!/bin/bash
# monitor-pwa-manifest.sh
# PWA 永久下线监控（判据反转，2026-12-10）
#
# 历史:
# - W73 第 1 批 B-2: 起于「manifest 410 检测」，当时 PWA 仍在用 hashed manifest。
# - W80 第 1 批 A-2: 兼容 `VitePWA({ disable: true })`，hashed manifest 不存在时视为
#   by-design。
# - 2026-12-10: PWA 源码 / 构建插件 / manifest / 离线页 / 图标全部移除，
#   `web/src/sw.js` 与 `vite-plugin-pwa` 依赖都不存在。本脚本随之改判据：
#   **PWA 产物「不存在」才是正常状态**。
#
# 判据 (PWA 永久下线):
#   1. /manifest.webmanifest        必须 410
#   2. /sw.js                       必须 410
#   3. /registerSW.js               必须 410
#   4. web/dist 不得出现 manifest.*.webmanifest / sw.js（回潮检测）
#   5. web/src 不得重新出现 sw.js
#
# webhook payload 键保持兼容（tests/test_hotfix_webhook_e2e.py 静态断言）:
#   hashed_manifest_status / unhashed_manifest_status / detection_method
#
# 退出码: 0=正常（PWA 确实不存在）, 1=异常（PWA 回潮或 410 丢失）, 2=执行错误

set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$SCRIPT_DIR/lib/webhook_payload.sh"

SITE_URL="${SITE_URL:-https://xiaoqi.studio}"
WEB_DIST="${WEB_DIST:-/opt/microbubble-agent/web/dist}"
WEB_SRC="${WEB_SRC:-/opt/microbubble-agent/web/src}"
LOG_FILE="${LOG_FILE:-/var/log/microbubble-agent/pwa-manifest-monitor.log}"
WEBHOOK_URL="${WEBHOOK_URL:-}"
export WEBHOOK_URL
ALERT_LOG_FILE="${ALERT_LOG_FILE:-/var/log/microbubble-agent/alert.log}"
export ALERT_LOG_FILE

log() {
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*" | tee -a "$LOG_FILE"
}

DETECTION_METHOD="http_probe"

# ---- 1. /manifest.webmanifest 必须 410 ----
UNHASHED_CODE=$(curl -sk -o /dev/null -w "%{http_code}" "$SITE_URL/manifest.webmanifest" 2>&1)
log "/manifest.webmanifest: HTTP $UNHASHED_CODE (期望 410, PWA 永久下线)"

if [ "$UNHASHED_CODE" != "410" ]; then
    notify_alert "pwa-manifest-monitor" "critical" "unhashed manifest 应为 410 (PWA 永久下线)" \
        "{\"unhashed_manifest_status\":$UNHASHED_CODE,\"hashed_manifest_status\":410,\"expected\":410,\"detection_method\":\"$DETECTION_METHOD\",\"fix_ref\":\"nginx location = /manifest.webmanifest { return 410; }\"}" || exit 1
    log "  修复: 检查 nginx/cloud/tunnel.conf 与 nginx/conf.d/default-http.conf 的 410 规则"
    exit 1
fi

# ---- 2. /sw.js 必须 410 ----
SW_CODE=$(curl -sk -o /dev/null -w "%{http_code}" "$SITE_URL/sw.js" 2>&1)
log "/sw.js: HTTP $SW_CODE (期望 410)"

if [ "$SW_CODE" != "410" ]; then
    notify_alert "pwa-manifest-monitor" "critical" "sw.js 应为 410 (PWA 永久下线)" \
        "{\"unhashed_manifest_status\":$UNHASHED_CODE,\"hashed_manifest_status\":410,\"sw_status\":$SW_CODE,\"expected\":410,\"detection_method\":\"$DETECTION_METHOD\",\"fix_ref\":\"nginx location = /sw.js { return 410; }\"}" || exit 1
    exit 1
fi

# ---- 3. /registerSW.js 必须 410 ----
REG_CODE=$(curl -sk -o /dev/null -w "%{http_code}" "$SITE_URL/registerSW.js" 2>&1)
log "/registerSW.js: HTTP $REG_CODE (期望 410)"

if [ "$REG_CODE" != "410" ]; then
    notify_alert "pwa-manifest-monitor" "critical" "registerSW.js 应为 410 (PWA 永久下线)" \
        "{\"unhashed_manifest_status\":$UNHASHED_CODE,\"hashed_manifest_status\":410,\"register_sw_status\":$REG_CODE,\"expected\":410,\"detection_method\":\"$DETECTION_METHOD\",\"fix_ref\":\"nginx location = /registerSW.js { return 410; }\"}" || exit 1
    exit 1
fi

# ---- 4. dist 回潮检测: 不得有任何 hashed manifest ----
HASHED_FILE=$(ls "$WEB_DIST"/manifest.*.webmanifest 2>/dev/null | head -1)
if [ -n "$HASHED_FILE" ]; then
    HASHED_NAME=$(basename "$HASHED_FILE")
    HASHED_CODE=$(curl -sk -o /dev/null -w "%{http_code}" "$SITE_URL/$HASHED_NAME" 2>&1)
    log "回归: dist 出现 $HASHED_NAME (HTTP $HASHED_CODE) — PWA 产物回潮"

    notify_alert "pwa-manifest-monitor" "critical" "dist 出现 hashed manifest（PWA 回潮）" \
        "{\"hashed_manifest_status\":$HASHED_CODE,\"hashed_manifest\":\"$HASHED_NAME\",\"unhashed_manifest_status\":$UNHASHED_CODE,\"expected\":\"absent\",\"detection_method\":\"fs_glob\",\"fix_ref\":\"PWA 已永久下线，删除 vite-plugin-pwa 与 dist/manifest.*.webmanifest\"}" || exit 1
    exit 1
fi
HASHED_CODE=410
log "dist 无 hashed manifest — 符合 PWA 永久下线状态"

if [ -f "$WEB_DIST/sw.js" ]; then
    notify_alert "pwa-manifest-monitor" "critical" "dist 出现 sw.js（PWA 回潮）" \
        "{\"hashed_manifest_status\":$HASHED_CODE,\"unhashed_manifest_status\":$UNHASHED_CODE,\"expected\":\"absent\",\"detection_method\":\"fs_stat\",\"fix_ref\":\"PWA 已永久下线，删除 dist/sw.js 与构建插件\"}" || exit 1
    exit 1
fi

# ---- 5. 源码回潮检测: web/src/sw.js 不得重新出现 ----
if [ -f "$WEB_SRC/sw.js" ]; then
    notify_alert "pwa-manifest-monitor" "critical" "web/src/sw.js 重新出现（PWA 回潮）" \
        "{\"hashed_manifest_status\":$HASHED_CODE,\"unhashed_manifest_status\":$UNHASHED_CODE,\"expected\":\"absent\",\"detection_method\":\"fs_stat\",\"fix_ref\":\"PWA 已永久下线，见 CLAUDE.md 与 tests/test_no_pwa.py\"}" || exit 1
    exit 1
fi

log "PWA 永久下线状态正常 (unhashed=$UNHASHED_CODE, sw=$SW_CODE, registerSW=$REG_CODE, dist 无产物)"
exit 0
