#!/bin/bash
# 自动部署脚本 — 由 webhook 触发
# 拉取代码 → 重载 Nginx（前端在本地构建，dist 由 git 提交）
# 容错策略：关键步骤手动 exit，非关键步骤允许失败继续
#
# ============================ 部署拓扑（2026-10-25 补正） ============================
# 本脚本在**云端服务器**执行，但**云端不跑 MicroBubble 的任何容器**：
#     nginx(云端) → SSH 反向隧道 → frpc(本地 PC) → Docker app / celery(本地 PC)
#     数据库与 MinIO 同在本地 PC 的 Docker 里
# ⇒ 因此本脚本里凡是「docker ps / docker exec」的操作，在云端**必然找不到容器**；
#    它们只能作为「请到本地 PC 执行」的提示来源，不能当成云端自己会跑通的步骤。
#    历史上这两处写成了「云端去找容器」，于是每次部署都静默跳过，还打出
#    「未找到 postgres 容器」这类让人误以为云端该有容器的日志（2026-10-25 订正）。
# ============================================================================
# 2026-10-25 exec-guard 自检标记 v1: 本行存在的意义是**故意让本文件内容再变一次**,
# 以便验证「脚本被 git 改写后是否会自动 exec 新版本」这条自检链路真的通。

PROJECT_DIR="/opt/microbubble-agent"
# 2026-06-13 加固：LOG_FILE 允许环境变量覆盖（deploy 用户调试时可指定可写路径）
LOG_FILE="${LOG_FILE:-/var/log/webhook-deploy.log}"

# 2026-06-02 修复：阿里云→GitHub HTTPS 出口网络持续 130s 超时
# 改用 SSH 拉取（走 22 端口，绕开 HTTPS 链路问题）
# 但用户专用 SSH key 在 ~/.ssh/github_deploy（非默认名 id_*），
# 所以需要显式设 GIT_SSH_COMMAND 让 git 用这个 key
export GIT_SSH_COMMAND="ssh -i /root/.ssh/github_deploy -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null"
# 注：StrictHostKeyChecking=no + UserKnownHostsFile=/dev/null 防止 "host key verification failed"
#      阻塞（首次 SSH 连接时）。生产环境如果想更安全，可以预先生成 known_hosts。

log() {
    echo "$(date '+%Y-%m-%d %H:%M:%S') [DEPLOY] $1" >> "$LOG_FILE"
}

log "========== 开始部署 =========="

cd "$PROJECT_DIR"

# ---- 2026-11-10 P0: gc OOM 事故前置闸门 (必须在任何 git 操作之前) ----
# 事故: 1.6G 内存的小机器上 `git gc --aggressive --prune=now` 榨干内存 ⇒ nginx 被 OOM 杀、
# sshd 无法 fork 新会话、webhook 超时 ⇒ 全站宕机, 只能从阿里云控制台重启恢复。
# 三条不变量: ①部署链路绝不主动发起任何 gc (含 git 自动 gc); ②可用内存 < 400MB 直接中止,
# 因为连 fetch/reset 都可能压垮机器; ③残留 gc 进程与 tmp_pack_* 一律清理。
AVAIL_MB=$(awk '/MemAvailable/ {printf "%d", $2/1024}' /proc/meminfo 2>/dev/null || echo 9999)
if [ "$AVAIL_MB" -lt 400 ]; then
    log "ERROR: 可用内存仅 ${AVAIL_MB}MB (<400MB), 中止部署 (gc OOM 事故防线)"
    log "========== 部署中止 =========="
    exit 1
fi
export GIT_CONFIG_COUNT=1
export GIT_CONFIG_KEY_0=gc.auto
export GIT_CONFIG_VALUE_0=0
pkill -f "git.*gc --aggressive" 2>/dev/null && log "止损: 已终止残留的 git gc 进程" || true
pkill -f "git.*pack-objects" 2>/dev/null && log "止损: 已终止残留的 pack-objects 进程" || true
rm -f "$PROJECT_DIR/.git/objects/pack/tmp_pack_"* 2>/dev/null || true

# 2026-10-25: 记录**执行前**的自身 sha（防「执行中改写自己」的自检用，详见下面 PY_CHANGED 后的说明）
DEPLOY_SELF_SHA_BEFORE="${DEPLOY_SELF_SHA_BEFORE:-$(sha256sum "$0" 2>/dev/null | cut -d' ' -f1)}"

# 2026-09-12 自愈回滚机制 (index-Dm-g8UdN.js 404 事故沉淀, commit 9bf09f01b)
# 背景: 下面的 dist 校验在 `git reset --hard origin/main` 之后执行。旧版校验
# 失败只 `exit 1`, 但坏状态已经落地, nginx 继续服务损坏目录 → 线上 404。
# 修复: 记录部署前 commit, 校验失败时回滚工作区到该 commit, 线上继续服务旧版。
PREV_HEAD="${DEPLOY_PREV_HEAD:-$(git rev-parse HEAD 2>/dev/null || true)}"

# dist 资产完整性: index.html 引用的每一个 assets/*.{js,css} 都必须存在
dist_refs_ok() {
    [ -f "$PROJECT_DIR/web/dist/index.html" ] || return 1
    local ref
    for ref in $(grep -oE 'assets/[A-Za-z0-9_.-]+\.(js|css)' "$PROJECT_DIR/web/dist/index.html" 2>/dev/null | sort -u); do
        [ -f "$PROJECT_DIR/web/dist/$ref" ] || return 1
    done
    return 0
}

deploy_fail() {
    log "ERROR: $1"
    if [ -z "$PREV_HEAD" ]; then
        log "CRITICAL: 无部署前 commit 记录, 无法回滚, 需人工介入"
    elif ! git cat-file -e "$PREV_HEAD" 2>/dev/null; then
        log "CRITICAL: PREV_HEAD $PREV_HEAD 不可用, 无法回滚, 需人工介入"
    else
        log "自愈: 回滚工作区到部署前 commit ${PREV_HEAD}..."
        if git reset --hard "$PREV_HEAD" >> "$LOG_FILE" 2>&1; then
            if dist_refs_ok; then
                log "✅ 自愈成功: 线上继续服务回滚版本 (${PREV_HEAD})。修复 commit 后重新 push 即可"
            else
                log "CRITICAL: 回滚后 dist 仍缺资产 — 回滚目标 commit 本身损坏, 需人工介入"
            fi
        else
            log "CRITICAL: git reset --hard 回滚失败, 需人工介入"
        fi
    fi
    log "========== 部署中止 =========="
    exit 1
}

# 2026-06-17 加固 v2：webhook secret 持久化文件自愈机制
# 教训：guard 必须在 git clean 之前 + git clean 排除 .env.webhook + 缺失时从 PID 进程环境恢复
# 6/17 v1 版本：guard 在 clean 之前检查 → 通过 → git clean -fdx 删 .env.webhook → 下次 deploy 失败循环
# 6/17 v2 版本：自愈（从 PID 3023112 process memory 重新写） + git clean 排除 (-e .env.webhook)
if [ ! -f "$PROJECT_DIR/.env.webhook" ]; then
    log "[recovery] .env.webhook 缺失，尝试从 webhook 进程环境恢复..."
    PID=$(pgrep -f "scripts/webhook.py" | head -1)
    if [ -n "$PID" ] && [ -r /proc/$PID/environ ]; then
        SECRET=$(cat /proc/$PID/environ 2>/dev/null | tr '\0' '\n' | grep -E "^WEBHOOK_SECRET=" | cut -d= -f2)
        if [ -n "$SECRET" ]; then
            echo "WEBHOOK_SECRET=$SECRET" > "$PROJECT_DIR/.env.webhook"
            chmod 600 "$PROJECT_DIR/.env.webhook"
            chown root:root "$PROJECT_DIR/.env.webhook" 2>/dev/null || true
            log "[recovery] ✓ 从 PID $PID 恢复 .env.webhook (${#SECRET} 字符)"
        else
            log "ERROR: PID $PID 存在但读不到 WEBHOOK_SECRET"
            exit 1
        fi
    else
        log "ERROR: .env.webhook 缺失 + 找不到 webhook 进程（pgrep failed）"
        log "ERROR: 手动修复：sudo systemctl restart webhook 会失败因为 EnvironmentFile 缺失"
        log "ERROR: 需要手动：1) 写 .env.webhook  2) systemctl daemon-reload  3) systemctl restart webhook"
        exit 1
    fi
fi

# 2026-06-13 加固：丢弃所有本地修改 + untracked 文件，确保干净工作区
# （之前 git checkout + git clean 分两步有时不彻底，残留 untracked 文件阻塞 git pull fast-forward）
# 2026-06-17 v2 加：-e .env.webhook 排除该文件（虽然它在 .gitignore 内但 git clean -fdx 仍会删）
# 2026-07-14 v3 加：-e web/dist 排除整个 web/dist 目录（gitignore 排除, 不在 git 里, 但 nginx 静态服务必需,
#   删了 nginx try_files 找不到 index.html → 死循环 → 500; 本地 PC 手动 scp 同步后, deploy 不能删）
git checkout -- . >> "$LOG_FILE" 2>&1 || true
git clean -fdx -e .env.webhook -e web/dist >> "$LOG_FILE" 2>&1 || true  # -x 也清 .gitignore 内的文件，但 -e 排除指定

# 拉取最新代码（重试 5 次 + 指数退避，2026-06-02 加固）
# 背景：阿里云服务器偶发无法连接 GitHub（TLS/GnuTLS 错误或超时），
# 一次重试不够稳定，加 5 次重试 + 指数退避 + GCM 加密协商回退。
log "git pull..."
PULL_OK=0
MAX_RETRY=5
for i in $(seq 1 $MAX_RETRY); do
    log "  第${i}/${MAX_RETRY}次尝试..."
    # 2026-06-13 改：直接用 fetch + reset --hard 模式，不依赖 git pull 的合并逻辑
    # 原因：服务器是 immutable infra（部署后不保留任何本地修改），
    # git pull 在 dirty working tree 下可能被本地 untracked 文件阻塞 → "Cannot fast-forward"
    # fetch + reset --hard 永远只把 working tree 强制对齐 origin/main
    if git fetch origin main >> "$LOG_FILE" 2>&1 && \
       git reset --hard origin/main >> "$LOG_FILE" 2>&1; then
        PULL_OK=1
        log "  fetch + reset --hard 成功"
        break
    fi
    # 指数退避：5s, 10s, 20s, 40s（总等待 75s）
    BACKOFF=$((5 * (2 ** (i - 1))))
    log "  fetch 失败，${BACKOFF}s 后重试（GitHub TLS 偶发错误）"
    sleep $BACKOFF
done

if [ $PULL_OK -eq 0 ]; then
    # 2026-06-02 修复：git pull 失败时尝试 fetch + reset --hard origin/main（绕开合并冲突）
    log "WARN: git pull 5 次都失败，尝试 fetch + reset 模式..."
    if git fetch origin main >> "$LOG_FILE" 2>&1 && \
       git reset --hard origin/main >> "$LOG_FILE" 2>&1; then
        PULL_OK=1
        log "  fetch + reset 成功"
    else
        log "ERROR: git pull/fetch 都失败，跳过本次部署"
        log "========== 部署中止 =========="
        exit 1
    fi
fi

# 2026-07-10 P0 修复：检测 .py 文件变更 → 提醒手动重启 Docker app container
# 根因：服务器后端架构 = nginx(云) → frps(云) → frpc(本地 PC) → Docker app (本地 PC)
#       云端 git pull 后只是云端磁盘新文件，**Python 进程没自动 reload**
#       → 任何 .py / alembic 改动必须手动在本地 PC `docker restart microbubble-agent-app-1 microbubble-agent-celery-worker-1`
# 修复前症状: 用户 push 修复 → 服务器 curl 仍是旧响应（如 folder delete 404 返 FastAPI 默认 {detail}）
# 修复: deploy-auto.sh 自动检测 .py/alembic 改动 → log 醒目的提醒 + 列出受影响的本地 PC 重启命令
# 注意: 这是**临时**缓解方案。彻底解决需要 frps 在 git pull 后自动触发本地 PC 重启
#       (未来可加 scripts/local-auto-restart.sh: 本地 PC daemon 监听云端 signal 或 git pull 通知)
PY_CHANGED="${DEPLOY_PY_CHANGED:-$(git diff --name-only HEAD@{1} HEAD 2>/dev/null | grep -E '^(app/|alembic/)' | wc -l)}"

# ---- 2026-10-25 P0: 防「执行中改写自己」导致半新半旧执行 ----
# 现象(实测): 改了 deploy-auto.sh 并 push 后, 同一次部署的日志**仍打旧文案**(磁盘上已是新版)。
# 机制: 本脚本会 `git reset --hard origin/main`, 而**本文件本身就在版本库里** ⇒ 被改写;
#       bash 是**边执行边按字节偏移读脚本**的 ⇒ 文件一改, 后续行偏移全错 ⇒ 执行到新旧拼接的内容。
# 修法: 记录执行前的自身 sha; git 操作后若自身已被改写 ⇒ exec 重新执行磁盘上的**新版本**。
# 变量传递: PREV_HEAD / PY_CHANGED 只在第 1 次执行时算对(reflog 依赖), 用环境变量带过去;
#           DEPLOY_SELF_SHA_BEFORE 作为递归守卫 —— 第 2 次执行时 sha 相同 ⇒ 不再 exec。
DEPLOY_SELF_SHA_AFTER=$(sha256sum "$0" 2>/dev/null | cut -d' ' -f1)
if [ -n "${DEPLOY_SELF_SHA_BEFORE:-}" ] && [ "$DEPLOY_SELF_SHA_BEFORE" != "$DEPLOY_SELF_SHA_AFTER" ]; then
    log "检测到本脚本已被 git 改写 ⇒ 重新 exec 新版本（避免 bash 按旧字节偏移执行半新半旧的内容）"
    export DEPLOY_SELF_SHA_BEFORE="$DEPLOY_SELF_SHA_AFTER"
    export DEPLOY_PREV_HEAD="$PREV_HEAD"
    export DEPLOY_PY_CHANGED="$PY_CHANGED"
    exec bash "$0"
fi
if [ "$PY_CHANGED" -gt 0 ]; then
    log "================================================================"
    log "⚠️  Python 代码有 ${PY_CHANGED} 个文件变更 — 必须手动重启本地 PC Docker！"
    log "================================================================"
    log "受影响的文件 (前 10 个):"
    git diff --name-only HEAD@{1} HEAD 2>/dev/null | grep -E '^(app/|alembic/)' | head -10 | while read f; do
        log "    - $f"
    done
    log ""
    log "本地 PC 必须执行（让新代码生效）:"
    log "    ssh user@local-pc 'docker restart microbubble-agent-app-1 microbubble-agent-celery-worker-1'"
    log "    或 Windows 本地:"
    log "    docker restart microbubble-agent-app-1 microbubble-agent-celery-worker-1"
    log ""
    log "注意: 不重启的话 curl 服务器 200 但 Python 进程仍在跑旧代码！"
    log "================================================================"
fi

# 注: gc OOM 防线已前移到脚本开头（任何 git 操作之前），此处不再重复。

# 检查可用磁盘空间（至少 500MB）
AVAILABLE_MB=$(df -m /opt | tail -1 | awk '{print $4}')
if [ "$AVAILABLE_MB" -lt 500 ]; then
    log "ERROR: 磁盘空间不足 (${AVAILABLE_MB}MB)，部署中止"
    log "========== 部署中止 =========="
    exit 1
fi

# 使用 git 已提交的 dist（不在服务器上构建，避免 2核2G OOM）
cd "$PROJECT_DIR"
if [ ! -f "$PROJECT_DIR/web/dist/index.html" ]; then
    deploy_fail "dist/index.html 不存在"
fi

# 2026-06-03 健全性检查（2026-09-12 加强版）
# 背景1 (2026-06-03): commit d619f33 漏 build，删了 23 个旧 dist 但没补新文件 → 白屏
# 背景2 (2026-09-12): commit 5365b153a 用 git add -A 提交，.gitignore 内的新 hash
#   资产被静默跳过 → index.html 引用 index-Dm-g8UdN.js 404。
#   旧检查两个漏洞：① 只 grep head -1 第一个引用 ② 失败只 exit 1 不回滚，
#   坏状态已由 reset --hard 落地，nginx 继续服务损坏目录。
# 新行为: 校验 index.html 引用的【全部】js+css 资产；任一失败 → 回滚到部署前 commit
DIST_DIR="$PROJECT_DIR/web/dist"
DIST_JS_COUNT=$(find "$DIST_DIR/assets" -maxdepth 1 -name 'index-*.js' 2>/dev/null | wc -l)
if [ "$DIST_JS_COUNT" -lt 1 ]; then
    deploy_fail "dist/assets/index-*.js 不存在（$DIST_JS_COUNT 个）— commit 漏 npm run build 或漏 git add -f web/dist/"
fi
MISSING_REFS=""
for ref in $(grep -oE 'assets/[A-Za-z0-9_.-]+\.(js|css)' "$DIST_DIR/index.html" 2>/dev/null | sort -u); do
    [ -f "$DIST_DIR/$ref" ] || MISSING_REFS="$MISSING_REFS $ref"
done
if [ -n "$MISSING_REFS" ]; then
    log "dist/assets/ 里实际有: $(ls "$DIST_DIR/assets/" 2>/dev/null | tr '\n' ' ' | head -c 600)"
    deploy_fail "index.html 引用的资产缺失:$MISSING_REFS"
fi
log "dist 健全性检查通过（$DIST_JS_COUNT 个 index-*.js, index.html 全部引用存在）"

# PWA SW 健全性检查：dist/sw.js 不能引用 unhashed manifest.webmanifest
# 背景：vite-plugin-pwa 自动把 manifest.webmanifest 加进 precache 列表（globIgnores 对它无效），
# 必须由 web/scripts/postbuild-fix-manifest.js 改写 sw.js 把 URL 替换成 manifest.{hash}.webmanifest。
# 漏改会导致 SW install 阶段 precache 拉旧 URL → 服务器 c855f0e commit 设的 410 Gone
# → bad-precaching-response → SW install 失败 → 用户浏览器永久污染 cache（新 SW 永远激活不了）。
# 这个检查会拦住未来类似的"build 链路瞬态失败但 npm run build 退出码 0"的 commit。
if [ -f "$PROJECT_DIR/web/dist/sw.js" ]; then
    SW_MANIFEST_OLD_URL=$(grep -oE '"url":"manifest\.webmanifest"' "$PROJECT_DIR/web/dist/sw.js" 2>/dev/null | head -1)
    if [ -n "$SW_MANIFEST_OLD_URL" ]; then
        log "ERROR: dist/sw.js 仍引用 unhashed $SW_MANIFEST_OLD_URL"
        log "服务器 c855f0e commit 把 /manifest.webmanifest 设为 410 Gone"
        log "→ SW install 阶段 precache 失败 → 用户浏览器永久污染"
        log "修复方法：cd web && npm run build（必须走 && node scripts/postbuild-fix-manifest.js）"
        log "如果 npm run build 仍失败，看 postbuild-fix-manifest.js 第 4 步健全性自检的报错"
        deploy_fail "dist/sw.js 仍引用 unhashed manifest.webmanifest"
    fi
    log "PWA SW precache 检查通过（sw.js 不含 unhashed manifest 引用）"
fi

# PWA SW 健全性检查 (staged diff)：防 commit 59187ce8 回归再次发生
# 背景：上面 line 167-178 检查磁盘上的 web/dist/sw.js，但 commit 59187ce8 cascade folder delete
# 是开发者本地 `vite build` 直跑 (绕开 `npm run build` 末尾的 postbuild-fix-manifest.js) → 磁盘上
# 的 sw.js 含 unhashed manifest.webmanifest → 上面检查能拦。但**如果开发者重跑 npm run build 后
# 手动 force-add 了老的 unhashed dist 文件** (例如 cache 里残留 + git add -f web/dist/) → 磁盘 sw.js
# 是干净的 (postbuild 已修) → 上面检查过 → 但 git diff --cached 可能仍含 unhashed 引用 →
# commit push 后 webhook 部署会用 git HEAD 的旧 sw.js 替换磁盘的干净 sw.js → 回归。
# 修法：在 git commit 之前 grep staged diff，命中即 abort。
if git rev-parse --git-dir >/dev/null 2>&1; then
    STAGED_MANIFEST_OLD=$(git diff --cached -- web/dist/ 2>/dev/null | grep -E '"url":\s*"manifest\.webmanifest"' | head -3)
    if [ -n "$STAGED_MANIFEST_OLD" ]; then
        log "ERROR: git diff --cached 含 unhashed manifest.webmanifest 引用 (commit 59187ce8 回归点)"
        log "staged diff 含以下 unhashed 引用:"
        echo "$STAGED_MANIFEST_OLD" | while IFS= read -r line; do log "  $line"; done
        log "修复方法：cd web && npm run build (重跑 postbuild-fix-manifest.js 自动 hash 化)"
        log "        然后 git reset HEAD web/dist/ 再 git add -f web/dist/ 重新 stage"
        deploy_fail "git diff --cached 含 unhashed manifest.webmanifest 引用 (commit 59187ce8 回归点)"
    fi
    log "PWA staged diff 检查通过 (git diff --cached 不含 unhashed manifest 引用)"
fi

# 同步 Nginx 配置（nginx/cloud/tunnel.conf → /etc/nginx/conf.d/default.conf）
# 2026-12-04: 云端配置从 nginx/conf.d/ 移到 nginx/cloud/。原来它们与**本机 nginx 容器
#   整体挂载**的 nginx/conf.d/ 混在一起，本机容器一重启就因缺 releases 证书崩溃循环
#   （实测 RestartCount 44）。仓库侧唯一允许放云端配置的地方是 nginx/cloud/
#   （守卫 tests/test_nginx_local_conf.py）。
# 注意：此步骤在 git pull 之后执行，配置变更下次部署生效
if [ -f "$PROJECT_DIR/nginx/cloud/tunnel.conf" ]; then
    cp "$PROJECT_DIR/nginx/cloud/tunnel.conf" /etc/nginx/conf.d/default.conf
    log "nginx config synced"
else
    log "ERROR: $PROJECT_DIR/nginx/cloud/tunnel.conf 不存在 — 云端 nginx 配置未同步（现役配置保持不变）"
fi

# 同步 releases 反代配置（2026-12-02 releases.mnb-lab.cn 从 OSS 直挂证书托管迁到本机 nginx）
# releases.conf 独立于 default.conf（不同 server_name），证书由 ECS 上 acme.sh --install-cert 维护。
# 幂等：文件不存在或与云端一致则跳过；nginx -t 失败则还原云端现役配置（保持服务不中断）。
if [ -f "$PROJECT_DIR/nginx/cloud/releases.conf" ]; then
    if ! cmp -s "$PROJECT_DIR/nginx/cloud/releases.conf" /etc/nginx/conf.d/releases.conf; then
        cp /etc/nginx/conf.d/releases.conf /etc/nginx/conf.d/releases.conf.bak.predeloy 2>/dev/null || true
        cp "$PROJECT_DIR/nginx/cloud/releases.conf" /etc/nginx/conf.d/releases.conf
        if nginx -t 2>>"$LOG_FILE"; then
            systemctl reload nginx
            log "releases.conf synced + reloaded"
        else
            cp /etc/nginx/conf.d/releases.conf.bak.predeloy /etc/nginx/conf.d/releases.conf 2>/dev/null || true
            log "ERROR: releases.conf 语法错误, 已还原云端现役配置且未 reload — 修复仓库侧配置后重推"
        fi
    fi
fi

# 2026-07-20 webhint http-compression 补全：确保 6 类 PWA/静态资源 MIME 存在于 mime.types
# 背景：webhint http-compression 规则要求这些资源带正确 Content-Type（配合 nginx gzip_types
#   压缩），否则报 "resource should be served compressed / with correct type"。
# ⚠️ 幂等：每类 content-type 先 grep 再注入（避免重复）。font/woff2 与 application/manifest+json
#   上方已有专用块处理，此处兜底 idempotent（已存在 → grep 命中 → 跳过）。
# ⚠️ 同扩展名冲突：image/x-icon 与 image/vnd.microsoft.icon 都映射 .ico，nginx 不允许同扩展名
#   出现两次（duplicate extension 报错）。故两者共用一个 grep pattern —— 命中任一即跳过，
#   保证 .ico 只被映射一次。font/woff 同理兼容 nginx 默认的 application/font-woff / font/woff。
# ⚠️ 位置纪律：只改 http 块 include 的 mime.types（合并语义 additive），绝不在 server context 用
#   types { } block（server context 完全覆盖，会让 .html/.css/.js 全变 octet-stream，白屏事故 0a29290）。
ensure_mime() {
    # $1 = content-type, $2 = 扩展名, $3 = 幂等 grep pattern（可选, ERE）
    # 无 $3 → 用 grep -F 定值匹配 content-type（application/manifest+json 含 '+' 会破坏 ERE,
    #        必须定值匹配）; 有 $3 → 用 grep -E 匹配（.ico / woff 共扩展名去重）。
    ctype="$1"; ext="$2"; pat="$3"
    if [ -n "$pat" ]; then
        grep -qE "$pat" /etc/nginx/mime.types 2>/dev/null && return 0
    else
        grep -qF "$ctype" /etc/nginx/mime.types 2>/dev/null && return 0
    fi
    # 锚点用 types { 块开头（永远存在, 与缩进无关）—— 比 application/json 行锚点更稳
    # （标准 nginx mime.types 条目有 4 空格缩进, ^application/json 会匹配失败）。
    # 追加到块首作为第一条 entry, nginx 合法。GNU sed a\ 单行追加。
    sed -i "/types[[:space:]]*{/a\\    ${ctype}    ${ext};" /etc/nginx/mime.types
    if grep -qF "$ctype" /etc/nginx/mime.types 2>/dev/null; then
        log "MIME added to mime.types: ${ctype} -> .${ext}"
    else
        log "ERROR: MIME sed injection failed for ${ctype}"
    fi
}
ensure_mime 'font/woff2'                'woff2'
ensure_mime 'application/wasm'          'wasm'
ensure_mime 'application/manifest+json' 'webmanifest'
ensure_mime 'image/x-icon'              'ico'  'image/(x-icon|vnd\.microsoft\.icon)'
ensure_mime 'image/vnd.microsoft.icon'  'ico'  'image/(x-icon|vnd\.microsoft\.icon)'
ensure_mime 'font/woff'                 'woff' '(font/woff[^2]|application/font-woff)'

# ============================================================================
# 2026-06-14 方案 C Stage 5 收尾：agent_traces 表迁移
# 自动跑 alter_agent_traces_stage3.sql（加 7 列：intent/critique/status 等）
# 幂等（用 ADD COLUMN IF NOT EXISTS），重复跑安全
# ============================================================================
MIGRATION_SQL="$PROJECT_DIR/scripts/alter_agent_traces_stage3.sql"
# 2026-10-25 订正: 云端**不跑** MicroBubble 容器(见文件头「部署拓扑」) ⇒ 在云端必然找不到 db 容器。
# 旧写法打的是「未找到 postgres 容器，跳过迁移（请手动跑 ALTER TABLE）」——
#   ① 措辞让人误以为云端本该有容器; ② 没给出可直接执行的命令; ③ 容器名靠 grep 猜, 猜不到就放弃。
# 现在: 明确这是预期状态, 并给出**本地 PC** 上可复制执行的确切命令
#   (容器名用现役的 microbubble-agent-db-1, 与 scripts/sync_sequences.sh 一致;
#    旧名 microbubble-agent-app-revived 已废弃, 别再拿它当判据)。
if [ -f "$MIGRATION_SQL" ]; then
    PG_CONTAINER="${DB_CONTAINER:-microbubble-agent-db-1}"
    if docker ps --format '{{.Names}}' 2>/dev/null | grep -q "^${PG_CONTAINER}\$"; then
        log "运行 agent_traces schema 迁移（7 列）..."
        if docker exec -i "$PG_CONTAINER" psql -U postgres -d microbubble < "$MIGRATION_SQL" >> "$LOG_FILE" 2>&1; then
            log "agent_traces 迁移成功（intentional 幂等）"
        else
            log "WARN: agent_traces 迁移失败，请手动跑："
            log "  docker exec -i ${PG_CONTAINER} psql -U postgres -d microbubble -f scripts/alter_agent_traces_stage3.sql"
        fi
    else
        log "云端不跑容器(预期) ⇒ 跳过 agent_traces 迁移。如需执行, 请在**本地 PC** 运行:"
        log "  docker exec -i ${PG_CONTAINER} psql -U postgres -d microbubble -f scripts/alter_agent_traces_stage3.sql"
    fi
else
    log "WARN: $MIGRATION_SQL 不存在（首次部署？git pull 可能漏了）"
fi

# 2026-07-12 死代码清理: 移除 reminders v2 迁移块
# 原因: alter_reminders_v2.sql 已被 alembic 019_reminder_ack_snooze_v2.py 完全替代 (含 FK + 索引)
# 未来服务器部署走 alembic upgrade head 即可, 不再需要这条 deploy-time SQL

# 测试 + 重载 Nginx（失败只 warn 不退出）
if nginx -t >> "$LOG_FILE" 2>&1; then
    log "nginx reload..."
    nginx -s reload >> "$LOG_FILE" 2>&1 || log "WARN: nginx reload 失败"
else
    log "ERROR: nginx -t 失败，跳过 reload"
fi

# 类 20.188 后置检查: sequence 漂移修复 (2026-08-27 加)
# 场景: alembic migrate / pg_restore / TRUNCATE / 手动 INSERT 都可能让 sequence 落后于 max(id)
# 后果: 用户首条 INSERT 报 UniqueViolation 500 (chat_messages_id_seq=6333, max=6339 实战)
# 修复: 同步所有 public.* 表的 *_id_seq 到 max(id)
log "类 20.188 后置检查: sequence 漂移修复..."
DB_CONTAINER="${DB_CONTAINER:-microbubble-agent-db-1}"  # 2026-10-25 订正: 旧默认值 microbubble-agent-app-revived 已废弃,
                                                      #   与 scripts/sync_sequences.sh 的默认不一致 ⇒ 那段检查在**任何**机器上都是死代码
DB_NAME="${DB_NAME:-microbubble}"
DB_USER="${DB_USER:-postgres}"
if docker ps --format '{{.Names}}' 2>/dev/null | grep -q "^${DB_CONTAINER}\$"; then
    bash "$PROJECT_DIR/scripts/sync_sequences.sh" >> "$LOG_FILE" 2>&1 && \
        log "✅ sequence 漂移检查完成 (详见日志)" || \
        log "WARN: sequence 漂移修复失败（不影响部署）"
else
    log "云端不跑容器(预期) ⇒ 跳过 sequence 漂移检查。如需执行, 请在**本地 PC** 运行:"
    log "  bash scripts/sync_sequences.sh   (容器默认 microbubble-agent-db-1)"
fi

# 后处理 mnb-lab.cn CSS（修复 webhint vendor prefix 警告）
MNB_CSS_DIR="/var/www/mnb-lab/_next/static/css"
if [ -d "$MNB_CSS_DIR" ]; then
    for css in "$MNB_CSS_DIR"/*.css; do
        # 添加标准属性（如果只有 webkit 前缀）
        sed -i 's/-webkit-backdrop-filter:blur(20px)/-webkit-backdrop-filter:blur(20px);backdrop-filter:blur(20px)/g' "$css"
        sed -i 's/-webkit-text-size-adjust:100%/-webkit-text-size-adjust:100%;text-size-adjust:100%/g' "$css"
    done
    log "mnb-lab CSS vendor prefixes fixed"
fi

# 统计项目代码数据（供"项目动态"页面使用）— 独立子 shell 执行，失败不影响部署
log "统计项目代码数据..."
STATS_FILE="$PROJECT_DIR/app/stats.json"
(
  # 整个统计段跑在子 shell 里，任何错误都只影响统计不影响部署
  EXCLUDE_ARGS="-not -path */node_modules/* -not -path */dist/* -not -path */.git/* -not -path */__pycache__/* -not -path */.venv/* -not -path */venv/* -not -path */models/* -not -path */.agents/*"

  _cl() { set -f; find "$PROJECT_DIR" -type f -name "$1" $EXCLUDE_ARGS 2>/dev/null | xargs wc -l 2>/dev/null | tail -1 | awk '{print $1}'; set +f; }
  _cf() { set -f; find "$PROJECT_DIR" -type f -name "$1" $EXCLUDE_ARGS 2>/dev/null | wc -l; set +f; }

  PY_LINES=$( _cl "*.py" || echo 0); VUE_LINES=$( _cl "*.vue" || echo 0)
  JS_LINES=$(( $( _cl "*.js" || echo 0) + $( _cl "*.mjs" || echo 0) + $( _cl "*.cjs" || echo 0) ))
  TS_LINES=$( _cl "*.ts" || echo 0)
  CSS_LINES=$(( $( _cl "*.css" || echo 0) + $( _cl "*.scss" || echo 0) + $( _cl "*.less" || echo 0) ))
  HTML_LINES=$( _cl "*.html" || echo 0); MD_LINES=$( _cl "*.md" || echo 0)
  SH_LINES=$(( $( _cl "*.sh" || echo 0) + $( _cl "*.bat" || echo 0) + $( _cl "*.ps1" || echo 0) ))
  CONF_LINES=$(( $( _cl "*.json" || echo 0) + $( _cl "*.yaml" || echo 0) + $( _cl "*.yml" || echo 0) + $( _cl "*.toml" || echo 0) + $( _cl "*.cfg" || echo 0) + $( _cl "*.ini" || echo 0) + $( _cl "*.conf" || echo 0) ))
  SQL_LINES=$( _cl "*.sql" || echo 0)
  DOCKER_LINES=$(( $(find "$PROJECT_DIR" -type f \( -name "Dockerfile" -o -name "docker-compose*" \) $EXCLUDE_ARGS 2>/dev/null | xargs wc -l 2>/dev/null | tail -1 | awk '{print $1}' || echo 0) ))
  OTHER_LINES=$(( $( _cl "*.txt" || echo 0) + $( _cl "*.xml" || echo 0) + $( _cl "*.env" || echo 0) + $( _cl "*.template" || echo 0) ))
  TOTAL_LINES=$(( PY_LINES + VUE_LINES + JS_LINES + TS_LINES + CSS_LINES + HTML_LINES + MD_LINES + SH_LINES + CONF_LINES + SQL_LINES + DOCKER_LINES + OTHER_LINES ))

  PY_FILES=$( _cf "*.py" || echo 0); VUE_FILES=$( _cf "*.vue" || echo 0)
  JS_FILES=$(( $( _cf "*.js" || echo 0) + $( _cf "*.mjs" || echo 0) + $( _cf "*.cjs" || echo 0) ))
  TS_FILES=$( _cf "*.ts" || echo 0)
  CSS_FILES=$(( $( _cf "*.css" || echo 0) + $( _cf "*.scss" || echo 0) + $( _cf "*.less" || echo 0) ))
  HTML_FILES=$( _cf "*.html" || echo 0); MD_FILES=$( _cf "*.md" || echo 0)
  SH_FILES=$(( $( _cf "*.sh" || echo 0) + $( _cf "*.bat" || echo 0) + $( _cf "*.ps1" || echo 0) ))
  CONF_FILES=$(( $( _cf "*.json" || echo 0) + $( _cf "*.yaml" || echo 0) + $( _cf "*.yml" || echo 0) + $( _cf "*.toml" || echo 0) + $( _cf "*.cfg" || echo 0) + $( _cf "*.ini" || echo 0) + $( _cf "*.conf" || echo 0) ))
  SQL_FILES=$( _cf "*.sql" || echo 0)
  DOCKER_FILES=$(find "$PROJECT_DIR" -type f \( -name "Dockerfile" -o -name "docker-compose*" \) $EXCLUDE_ARGS 2>/dev/null | wc -l || echo 0)
  OTHER_FILES=$(( $( _cf "*.txt" || echo 0) + $( _cf "*.xml" || echo 0) + $( _cf "*.env" || echo 0) + $( _cf "*.template" || echo 0) ))
  TOTAL_FILES=$(( PY_FILES + VUE_FILES + JS_FILES + TS_FILES + CSS_FILES + HTML_FILES + MD_FILES + SH_FILES + CONF_FILES + SQL_FILES + DOCKER_FILES + OTHER_FILES ))

  TOTAL_COMMITS=$(git -C "$PROJECT_DIR" rev-list --count HEAD 2>/dev/null || echo 0)
  ROOT_SHA=$(git -C "$PROJECT_DIR" rev-list --max-parents=0 HEAD 2>/dev/null || echo "")
  if [ -n "$ROOT_SHA" ]; then
    FIRST_COMMIT=$(git -C "$PROJECT_DIR" log --format=%ai -1 "$ROOT_SHA" 2>/dev/null | cut -d' ' -f1)
    DEV_DAYS=$(( ($(date +%s) - $(date -d "$FIRST_COMMIT" +%s 2>/dev/null || echo 0) + 86399) / 86400 ))
  else
    DEV_DAYS=0
  fi

  cat > "$STATS_FILE" << EOFOUTER
{"total_lines":${TOTAL_LINES:-0},"total_commits":${TOTAL_COMMITS:-0},"first_commit_date":"${FIRST_COMMIT:-}","dev_days":${DEV_DAYS:-0},"total_files":${TOTAL_FILES:-0},"updated_at":"$(date '+%Y-%m-%d %H:%M:%S')","lines_by_type":{"python":${PY_LINES:-0},"vue":${VUE_LINES:-0},"javascript":${JS_LINES:-0},"typescript":${TS_LINES:-0},"css":${CSS_LINES:-0},"html":${HTML_LINES:-0},"markdown":${MD_LINES:-0},"shell":${SH_LINES:-0},"config":${CONF_LINES:-0},"sql":${SQL_LINES:-0},"docker":${DOCKER_LINES:-0},"other":${OTHER_LINES:-0}},"files_by_type":{"python":${PY_FILES:-0},"vue":${VUE_FILES:-0},"javascript":${JS_FILES:-0},"typescript":${TS_FILES:-0},"css":${CSS_FILES:-0},"html":${HTML_FILES:-0},"markdown":${MD_FILES:-0},"shell":${SH_FILES:-0},"config":${CONF_FILES:-0},"sql":${SQL_FILES:-0},"docker":${DOCKER_FILES:-0},"other":${OTHER_FILES:-0}}}
EOFOUTER

  log "项目统计: ${TOTAL_LINES}行(${TOTAL_FILES}个文件), ${TOTAL_COMMITS}次提交, ${DEV_DAYS}天"
  log "  语言分布: Python=${PY_LINES} Vue=${VUE_LINES} JS=${JS_LINES} CSS=${CSS_LINES} MD=${MD_LINES} Shell=${SH_LINES} Config=${CONF_LINES} 其他=${OTHER_LINES}"
) || log "WARN: 项目统计失败（不影响部署）"

# 自动生成 changelog.json (W86 mini-11 A fix: 替代手维护)
log "自动生成 changelog.json..."
(
  python3 "$PROJECT_DIR/scripts/generate-changelog.py" --limit 500 2>&1 || python "$PROJECT_DIR/scripts/generate-changelog.py" --limit 500 2>&1
) || log "WARN: changelog.json 生成失败（不影响部署，将使用现有文件）"

log "========== 部署完成 =========="
exit 0
