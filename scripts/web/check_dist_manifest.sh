#!/usr/bin/env bash
# scripts/web/check_dist_manifest.sh
# W86 第 1 批 D-1 — pre-commit Hook 5（2026-12-10 判据反转）
#
# 目的:
#     PWA 已于 2026-07-27 永久禁用 (commit 36b0b2ec9 VitePWA disable: true)，
#     2026-12-10 彻底移除源码 / 构建插件 / 静态资源。
#     本 hook 现在检查 **web/dist/ 不得再出现任何 PWA 产物**：
#       - sw.js（service worker）
#       - manifest.webmanifest / manifest.<hash>.webmanifest
#       - offline.html
#       - pwa-*.png 图标
#     命中 → exit 1（说明有人把旧 PWA 产物或旧构建链路带了回来）
#
# 为什么保留这个 hook（而不是删除）:
#     vite-plugin-pwa 已被移除，但 `web/dist/` 是入库目录。若有人误用旧分支/旧
#     node_modules 重新 build，PWA 产物会悄悄回到 dist 里，nginx 对
#     /manifest.webmanifest 返回 410 → SW install 失败 → 污染浏览器 cache。
#     这个 hook 拦住“PWA 产物重新出现在 dist”的回归。
#
# 退出码:
#     0 = dist 干净（无 PWA 产物）
#     1 = 发现 PWA 产物（违规）
#
# 用法:
#     bash scripts/web/check_dist_manifest.sh
#
# 集成:
#     .pre-commit-config.yaml → hook: dist-manifest-hash
#     files: ^web/dist/

set -uo pipefail

REPO_ROOT="$(git rev-parse --show-toplevel 2>/dev/null)"
if [ -z "$REPO_ROOT" ]; then
    echo "❌ [pre-commit] 不在 git 仓库里"
    exit 1
fi

cd "$REPO_ROOT"

# ---- 1. 检查 web/dist/ 是否存在 ----
if [ ! -d "web/dist" ]; then
    echo "INFO: web/dist/ 不存在 (first build?), 跳过 (空仓库不阻断)"
    exit 0
fi

VIOLATIONS=0

# ---- 2. PWA 已永久下线：dist 里不得出现任何 PWA 产物 ----
PWA_FILES=0
for f in sw.js manifest.webmanifest registerSW.js offline.html pwa-192.png pwa-512.png pwa-512-maskable.png; do
    if [ -e "web/dist/$f" ]; then
        echo "❌ [pre-commit] web/dist/$f 存在 —— PWA 已于 2026-12-10 永久下线，dist 不得含 PWA 产物"
        VIOLATIONS=$((VIOLATIONS + 1))
    fi
done

# 也检查 hashed manifest 残留 (manifest.<hex>.webmanifest)
while IFS= read -r mf; do
    [ -n "$mf" ] || continue
    echo "❌ [pre-commit] web/dist/$mf 存在 —— hashed manifest 同样属 PWA 产物，不得入库"
    VIOLATIONS=$((VIOLATIONS + 1))
done < <(ls web/dist/ 2>/dev/null | grep -E '^manifest\.[a-f0-9]+\.webmanifest$' || true)

# 检查 index.html 是否仍引用 manifest / registerSW
if [ -f "web/dist/index.html" ]; then
    if grep -qE 'rel="manifest"|registerSW\.js' web/dist/index.html 2>/dev/null; then
        echo "❌ [pre-commit] web/dist/index.html 仍引用 manifest / registerSW"
        grep -nE 'rel="manifest"|registerSW\.js' web/dist/index.html | sed 's/^/   /'
        VIOLATIONS=$((VIOLATIONS + 1))
    fi
fi

# ---- 3. 汇总 ----
if [ "$VIOLATIONS" -gt 0 ]; then
    echo ""
    echo "🚫 PWA 已永久下线：dist 不得包含任何 PWA 产物。"
    echo "   修复: 确认 web/vite.config.js 无 VitePWA，cd web && npm run build 重新构建。"
    exit 1
fi

echo "✅ [pre-commit] web/dist 无 PWA 产物 (合规)"
exit 0
