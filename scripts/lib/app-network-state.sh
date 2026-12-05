#!/usr/bin/env bash
# app 容器的 Docker 网络附着状态：判定与恢复（2026-12-04 底层重写）
#
# 为什么单独成文件
# ------------------
# `scripts/restart-recovery-after-gui-restart.sh` 的 Step 3 原本把两条 docker 查询的
# 结果直接当布尔用：
#
#     APP_ON_NET=$(docker network inspect ... | grep -c "app-1" || true)
#     if [ "$APP_ON_NET" = "0" ]; then docker network connect --alias app ... || fail
#
# `grep -c` 对「容器不在网」和「**查询本身失败**」都返回 0（stderr 被 2>/dev/null 丢掉，
# 退出码被 `|| true` 吃掉）⇒ daemon 刚起来、容器沙箱还没建好时，脚本会把「查不到」
# 误判成「没附着」，强行 `network connect`，然后被 daemon 拒绝并以
# `network sandbox for container ... not found` 失败退出。
# **2026-12-04 18:22:42 实测就是这样失败的**，而当时 app-1 其实好好地在网里、
# 别名也完好（19:12 回读：aliases=[microbubble-agent-app-1 app]）。
#
# 判定必须是三态而不是布尔
# ------------------------
#   attached       在目标网络且带服务名别名 —— 不需要任何改动
#   alias_missing  查询成功：在网络里但没有别名（compose 管的别名被手工 connect 覆盖）
#   detached       查询成功：容器在跑但不在目标网络
#   stopped        查询成功：容器存在但没在跑（网络附着无从谈起，交给 compose 的
#                  restart 策略 / 人工处理，本函数不做任何改动）
#   absent         查询成功：容器不存在
#   unknown        **查询失败**（daemon 未就绪 / 沙箱重建中 / CLI 报错）
#
# 纪律（类 20.220 / 20.229）：
#   ① 「查不到」与「不存在」是两种状态 —— unknown 绝不当作 detached。
#   ② unknown 只重试、不改动；重试用尽仍 unknown ⇒ 以「无法判定」失败退出。
#   ③ 任何改动之后必须**回读验证**（重新 probe 到 attached 才算成功），
#      不能因为 `docker network connect` 返回 0 就判成功。
#
# 可调参数（都是环境变量，测试用它们把 sleep 置 0、把 docker 换成桩）：
#   DOCKER_BIN                  默认 docker
#   APP_CONTAINER               默认 microbubble-agent-app-1
#   APP_NETWORK                 默认 microbubble-agent_default
#   APP_SERVICE_ALIAS           默认 app
#   APP_NETWORK_MAX_TRIES       默认 12（配合 5s 间隔 = 最多等 60s 让容器就绪）
#   APP_NETWORK_RETRY_SLEEP     默认 5（秒）

APP_CONTAINER="${APP_CONTAINER:-microbubble-agent-app-1}"
APP_NETWORK="${APP_NETWORK:-microbubble-agent_default}"
APP_SERVICE_ALIAS="${APP_SERVICE_ALIAS:-app}"
DOCKER_BIN="${DOCKER_BIN:-docker}"
APP_NETWORK_MAX_TRIES="${APP_NETWORK_MAX_TRIES:-12}"
APP_NETWORK_RETRY_SLEEP="${APP_NETWORK_RETRY_SLEEP:-5}"

# 最近一次 probe 失败时 docker 的原始报错（供日志定位；成功时为空）
APP_NETWORK_PROBE_ERROR=""

_appnet_say() { printf '  app-network: %s\n' "$*"; }

# app_network_probe —— 把当前状态**如实**打印到 stdout（六个状态之一），恒返回 0。
# 任何一次 docker 调用失败都落到 unknown，并把原始报错留在 APP_NETWORK_PROBE_ERROR。
app_network_probe() {
    APP_NETWORK_PROBE_ERROR=""

    # 一次调用同时拿到 stdout 与 stderr：成功时两者合起来就是格式化的值，
    # 失败时 stdout 为空、合起来就是报错文本（不靠第二次调用去补，避免竞态）。
    local out rc
    out=$("$DOCKER_BIN" inspect -f '{{.State.Running}}' "$APP_CONTAINER" 2>&1); rc=$?
    if [ "$rc" -ne 0 ]; then
        APP_NETWORK_PROBE_ERROR="$out"
        case "$out" in
            *"No such object"*|*"No such container"*) echo "absent" ;;
            *) echo "unknown" ;;
        esac
        return 0
    fi

    case "$out" in
        true) ;;
        false) echo "stopped"; return 0 ;;
        *)
            APP_NETWORK_PROBE_ERROR="无法解析 .State.Running = [$out]"
            echo "unknown"; return 0 ;;
    esac

    # 只看目标网络里的别名：容器挂在别的网络上不算 attached。
    out=$("$DOCKER_BIN" inspect \
        -f "{{with index .NetworkSettings.Networks \"$APP_NETWORK\"}}{{range .Aliases}}{{.}} {{end}}{{end}}" \
        "$APP_CONTAINER" 2>&1); rc=$?
    if [ "$rc" -ne 0 ]; then
        APP_NETWORK_PROBE_ERROR="$out"
        echo "unknown"; return 0
    fi

    # rc=0 时 stderr 里的警告也可能混进 stdout（上面是 2>&1）⇒ 逐 token 校验，
    # 任何不像容器名/网络名的 token 都说明这不是一份可信的别名列表。
    local tok
    for tok in $out; do
        case "$tok" in
            ""|*[!A-Za-z0-9_.-]*)
                APP_NETWORK_PROBE_ERROR="别名列表里出现非法 token [$tok]"
                echo "unknown"; return 0 ;;
        esac
    done

    case " $out " in
        *" $APP_SERVICE_ALIAS "*) echo "attached" ;;
        *[![:space:]]*)           echo "alias_missing" ;;
        *)                        echo "detached" ;;
    esac
    return 0
}

# _appnet_wait_attached —— 改动之后回读验证。
# unknown / stopped 是「还没稳定」的中间态，继续等；其余状态说明改动没生效。
_appnet_wait_attached() {
    local state tries=0
    while :; do
        state=$(app_network_probe)
        case "$state" in
            attached)
                _appnet_say "已回读验证：在 $APP_NETWORK 且带 '$APP_SERVICE_ALIAS' 别名"
                return 0 ;;
            unknown|stopped)
                tries=$((tries + 1))
                if [ "$tries" -ge "$APP_NETWORK_MAX_TRIES" ]; then
                    _appnet_say "改动后 $tries 次回读仍未稳定（最后状态 $state）：${APP_NETWORK_PROBE_ERROR:-无报错}"
                    return 1
                fi
                sleep "$APP_NETWORK_RETRY_SLEEP" ;;
            *)
                _appnet_say "改动后回读状态为 $state —— 改动没有生效"
                return 1 ;;
        esac
    done
}

# reconcile_app_network —— 判定并在**确有需要**时恢复。
# 返回码：
#   0  已 attached（本来就好，或改动后回读验证通过）
#   2  一直 unknown（查询失败）—— 未做任何改动
#   3  容器没在跑 —— 未做任何改动
#   4  容器不存在 —— 未做任何改动
#   5  恢复动作本身失败
#   6  恢复动作返回成功但回读验证不通过
reconcile_app_network() {
    local state tries=0

    # ---- 1) 判定：unknown 只重试，绝不当作 detached ----
    while :; do
        state=$(app_network_probe)
        case "$state" in
            attached)
                _appnet_say "$APP_CONTAINER 已在 $APP_NETWORK 且带 '$APP_SERVICE_ALIAS' 别名，无需改动"
                return 0 ;;
            alias_missing|detached)
                break ;;
            absent)
                _appnet_say "$APP_CONTAINER 不存在（${APP_NETWORK_PROBE_ERROR}）—— 不做任何改动"
                return 4 ;;
            unknown|stopped)
                # 两者都是「还没就绪」的中间态：开机后 daemon 刚起、容器还在建沙箱 / 还在启动。
                # 只等，不改动；重试用尽才按各自的原因失败。
                tries=$((tries + 1))
                if [ "$tries" -ge "$APP_NETWORK_MAX_TRIES" ]; then
                    if [ "$state" = "unknown" ]; then
                        _appnet_say "连续 $tries 次查询失败，无法判定附着状态：${APP_NETWORK_PROBE_ERROR:-未知错误}"
                        _appnet_say "不做任何网络改动 —— 「查不到」不等于「没附着」"
                        return 2
                    fi
                    _appnet_say "连续 $tries 次查询都显示 $APP_CONTAINER 没在跑 —— 网络附着无从谈起，不做任何改动"
                    return 3
                fi
                if [ "$state" = "unknown" ]; then
                    _appnet_say "docker 查询失败（第 $tries/$APP_NETWORK_MAX_TRIES 次），${APP_NETWORK_RETRY_SLEEP}s 后重试：${APP_NETWORK_PROBE_ERROR:-未知错误}"
                else
                    _appnet_say "$APP_CONTAINER 还没在跑（第 $tries/$APP_NETWORK_MAX_TRIES 次），${APP_NETWORK_RETRY_SLEEP}s 后重查"
                fi
                sleep "$APP_NETWORK_RETRY_SLEEP" ;;
        esac
    done

    # ---- 2) 恢复：只对**查询成功**得出的 alias_missing / detached 动手 ----
    case "$state" in
        detached)
            _appnet_say "查询成功：容器在跑但不在 $APP_NETWORK → 连接并带上 '$APP_SERVICE_ALIAS' 别名"
            if ! "$DOCKER_BIN" network connect --alias "$APP_SERVICE_ALIAS" "$APP_NETWORK" "$APP_CONTAINER"; then
                _appnet_say "network connect 失败"
                return 5
            fi ;;
        alias_missing)
            _appnet_say "查询成功：容器在 $APP_NETWORK 但 '$APP_SERVICE_ALIAS' 别名丢失 → 重连以重建别名"
            if ! "$DOCKER_BIN" network disconnect "$APP_NETWORK" "$APP_CONTAINER"; then
                _appnet_say "network disconnect 失败"
                return 5
            fi
            if ! "$DOCKER_BIN" network connect --alias "$APP_SERVICE_ALIAS" "$APP_NETWORK" "$APP_CONTAINER"; then
                _appnet_say "network connect 失败"
                return 5
            fi
            # 容器 IP 已变 ⇒ 宿主端口转发会失效，必须重启容器重建转发（类 20.240）。
            _appnet_say "容器 IP 已变，重启 $APP_CONTAINER 重建宿主端口转发"
            if ! "$DOCKER_BIN" restart "$APP_CONTAINER" >/dev/null; then
                _appnet_say "restart 失败"
                return 5
            fi ;;
    esac

    # ---- 3) 回读验证：不看动作的退出码，看状态 ----
    if _appnet_wait_attached; then
        return 0
    fi
    return 6
}
