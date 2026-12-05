"""`scripts/lib/app-network-state.sh` 的三态判定与恢复（2026-12-04）。

事故
----
`scripts/restart-recovery-after-gui-restart.sh` 的 Step 3 把两条 docker 查询的结果直接
当布尔用（`grep -c` + `2>/dev/null` + `|| true`）⇒「**查询失败**」与「容器不在网」
都得到 0 ⇒ daemon 刚起来、容器沙箱还没建好时误判成「漏 attach」并强行 `network connect`，
被 daemon 以 `network sandbox for container ... not found` 拒绝，整个恢复 rc=1
（实测 2026-12-04 18:22:42；当时 app-1 其实好好地在网里、别名完好）。

判据
----
本文件用 **docker 桩** 驱动，不碰真实 daemon、不碰真实容器。断言同时看两件事：
① `reconcile_app_network` 的返回码；② 桩记录下来的**调用序列** ——
「有没有发出改动性调用」与「改动后有没有回读」本身就是被测行为（类 20.220）。
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
LIB = REPO_ROOT / "scripts" / "lib" / "app-network-state.sh"
RECOVERY = REPO_ROOT / "scripts" / "restart-recovery-after-gui-restart.sh"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="需要 bash")

CONTAINER = "microbubble-agent-app-1"
NETWORK = "microbubble-agent_default"
CONNECT = f"network connect --alias app {NETWORK} {CONTAINER}"
DISCONNECT = f"network disconnect {NETWORK} {CONTAINER}"
RESTART = f"restart {CONTAINER}"

# docker 桩：行为完全由 $STUB_STATE 里的 key=value 决定，每次调用追加到 $STUB_LOG。
# 状态放文件而不是环境变量 —— 因为 reconcile 会**改变**它（connect / disconnect）。
STUB = r'''#!/usr/bin/env bash
printf '%s\n' "$*" >> "$STUB_LOG"
state_file="$STUB_STATE"
get() { sed -n "s/^$1=//p" "$state_file"; }
set_() { sed -i "s/^$1=.*/$1=$2/" "$state_file"; }

if [ "$1" = "inspect" ]; then
    fails=$(get inspect_fail_times)
    if [ "${fails:-0}" -gt 0 ]; then
        set_ inspect_fail_times $((fails - 1))
        echo "$(get inspect_error)" >&2
        exit 1
    fi
    if [ "$(get exists)" != "1" ]; then
        echo "Error: No such object: $(get container)" >&2
        exit 1
    fi
    case "$*" in
        *".State.Running"*)
            flips=$(get running_flips_after)
            if [ "${flips:-0}" -gt 0 ]; then
                set_ running_flips_after $((flips - 1))
                echo false
            elif [ "$(get running)" = "1" ]; then echo true; else echo false; fi ;;
        *)
            if [ "$(get in_network)" = "1" ]; then
                echo "$(get aliases)"
            else
                echo ""
            fi ;;
    esac
    exit 0
fi

case "$1 $2" in
    "network connect")
        if [ "$(get connect_rc)" != "0" ]; then
            echo "Error response from daemon: network sandbox for container $(get container) not found" >&2
            exit 1
        fi
        set_ in_network "$(get after_connect_in_network)"
        set_ aliases "$(get after_connect_aliases)" ;;
    "network disconnect")
        if [ "$(get disconnect_rc)" != "0" ]; then
            echo "Error response from daemon: container is not connected to the network" >&2
            exit 1
        fi
        set_ in_network 0
        set_ aliases "" ;;
    "restart "*)
        if [ "$(get restart_rc)" != "0" ]; then
            echo "Error response from daemon: cannot restart container" >&2
            exit 1
        fi
        set_ running "$(get after_restart_running)" ;;
    *)
        echo "stub: unexpected call: $*" >&2
        exit 99 ;;
esac
exit 0
'''

DEFAULT_STATE = {
    "container": CONTAINER,
    "exists": "1",
    "running": "1",
    "running_flips_after": "0",
    "in_network": "1",
    "aliases": "microbubble-agent-app-1 app",
    "inspect_fail_times": "0",
    "inspect_error": "Error response from daemon: network sandbox for container f6652a03 not found",
    "connect_rc": "0",
    "after_connect_in_network": "1",
    "after_connect_aliases": "microbubble-agent-app-1 app",
    "disconnect_rc": "0",
    "restart_rc": "0",
    "after_restart_running": "1",
}


def _posix(path: Path | str) -> str:
    """bash 要的是 POSIX 路径；Windows 宿主上用 cygpath 转（容器 / CI 是 Linux，原样返回）。"""
    s = str(path)
    if os.name != "nt":
        return s
    return subprocess.run(["cygpath", "-u", s], capture_output=True, text=True, check=True).stdout.strip()


def _prepare(tmp_path: Path, state: dict[str, str]) -> dict[str, str]:
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    stub = bindir / "docker"
    stub.write_text(STUB, encoding="utf-8", newline="\n")
    stub.chmod(0o755)
    merged = {**DEFAULT_STATE, **state}
    state_file = tmp_path / "state"
    state_file.write_text("".join(f"{k}={v}\n" for k, v in merged.items()), encoding="utf-8", newline="\n")
    log = tmp_path / "log"
    log.write_text("", encoding="utf-8")
    return {
        "DOCKER_BIN": _posix(stub),
        "STUB_STATE": _posix(state_file),
        "STUB_LOG": _posix(log),
        "LIB": _posix(LIB),
        "APP_NETWORK_MAX_TRIES": "2",
        "APP_NETWORK_RETRY_SLEEP": "0",
    }


def _run(tmp_path: Path, state: dict[str, str], body: str) -> tuple[int, list[str], str]:
    """在 `set -uo pipefail` 下（与恢复脚本同一环境）source 库并执行 body。"""
    env = {**os.environ, **_prepare(tmp_path, state)}
    log = Path(env["STUB_LOG"])
    proc = subprocess.run(
        ["bash", "-c", f'set -uo pipefail; source "$LIB"; {body}'],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, f"bash 自身失败: {proc.stderr}"
    return int(proc.stdout.rsplit("RC=", 1)[1].strip()), log.read_text(encoding="utf-8").splitlines(), proc.stdout


def _reconcile(tmp_path: Path, state: dict[str, str]) -> tuple[int, list[str], str]:
    return _run(tmp_path, state, 'reconcile_app_network; echo "RC=$?"')


def _mutations(calls: list[str]) -> list[str]:
    return [c for c in calls if c.startswith(("network ", "restart "))]


# ---------------------------------------------------------------------------
# probe：六个状态，一个不多一个不少
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "state,expected",
    [
        ({}, "attached"),
        ({"in_network": "0", "aliases": ""}, "detached"),
        # 别名在**别的**网络上不算 attached
        ({"in_network": "0", "aliases": "app"}, "detached"),
        ({"aliases": "microbubble-agent-app-1"}, "alias_missing"),
        ({"running": "0"}, "stopped"),
        ({"exists": "0"}, "absent"),
        ({"inspect_fail_times": "1"}, "unknown"),
        # daemon 整体不可用（不是「容器不存在」）
        ({"inspect_fail_times": "1", "inspect_error": "Cannot connect to the Docker daemon"}, "unknown"),
        # rc=0 但输出被污染（stderr 警告混进 stdout）⇒ 不可信，按 unknown 处理
        ({"aliases": "app WARNING: something"}, "unknown"),
    ],
)
def test_probe_reports_exactly_one_state(tmp_path, state, expected):
    rc, calls, out = _run(tmp_path, state, 'app_network_probe; echo "RC=$?"')
    assert rc == 0
    assert out.splitlines()[0] == expected, out
    assert _mutations(calls) == []


# ---------------------------------------------------------------------------
# reconcile：查询失败绝不当作 detached；任何改动后必须回读
# ---------------------------------------------------------------------------
def test_attached_is_left_alone(tmp_path):
    rc, calls, _ = _reconcile(tmp_path, {})
    assert rc == 0
    assert _mutations(calls) == []
    assert len(calls) == 2, "只应有两次只读查询（Running + 别名）"


def test_query_failure_is_not_treated_as_detached(tmp_path):
    """**核心回归**：查询失败 ⇒ 什么都不改，重试用尽后以 2 退出。"""
    rc, calls, out = _reconcile(tmp_path, {"inspect_fail_times": "9"})
    assert rc == 2
    assert _mutations(calls) == [], "查询失败时绝不能发出任何改动性调用"
    assert len(calls) == 2, "应当重试到 APP_NETWORK_MAX_TRIES"
    assert "不做任何网络改动" in out


def test_transient_query_failure_then_attached(tmp_path):
    """真实事故形态：daemon 刚起来，第一次查失败、第二次就好了 ⇒ 不该有任何改动。"""
    rc, calls, _ = _reconcile(tmp_path, {"inspect_fail_times": "1"})
    assert rc == 0
    assert _mutations(calls) == []
    assert len(calls) == 3, "1 次失败 + 2 次只读查询"


def test_detached_is_connected_with_alias_then_verified(tmp_path):
    rc, calls, _ = _reconcile(tmp_path, {"in_network": "0", "aliases": ""})
    assert rc == 0
    assert _mutations(calls) == [CONNECT]
    assert len(calls) == 5, "2 次判定查询 + 1 次 connect + 2 次回读查询"
    assert ".State.Running" in calls[-2] and "Aliases" in calls[-1], "改动后必须回读"


def test_alias_missing_is_reconnected_and_container_restarted(tmp_path):
    rc, calls, _ = _reconcile(tmp_path, {"aliases": "microbubble-agent-app-1"})
    assert rc == 0
    assert _mutations(calls) == [DISCONNECT, CONNECT, RESTART]


def test_connect_failure_is_reported_without_retry(tmp_path):
    rc, calls, _ = _reconcile(tmp_path, {"in_network": "0", "aliases": "", "connect_rc": "1"})
    assert rc == 5
    assert _mutations(calls) == [CONNECT], "连接失败只试一次，不重试、不升级动作"


def test_zero_exit_from_connect_is_not_trusted(tmp_path):
    """`docker network connect` 返回 0 但状态没变 ⇒ 回读验证必须判失败（类 20.220）。"""
    rc, calls, _ = _reconcile(tmp_path, {"in_network": "0", "aliases": "", "after_connect_in_network": "0"})
    assert rc == 6
    assert _mutations(calls) == [CONNECT]


def test_stopped_container_is_not_touched(tmp_path):
    rc, calls, _ = _reconcile(tmp_path, {"running": "0"})
    assert rc == 3
    assert _mutations(calls) == []
    assert len(calls) == 2, "重试用尽后仍没在跑才判失败（每轮 1 次查询）"


def test_container_still_starting_is_waited_for(tmp_path):
    """开机后容器还在启动：先 stopped、随后 running 且 attached ⇒ 不该判失败、更不该改动。"""
    rc, calls, _ = _reconcile(tmp_path, {"running_flips_after": "1"})
    assert rc == 0
    assert _mutations(calls) == []
    assert len(calls) == 3, "1 次 stopped + 2 次只读查询"


def test_absent_container_is_not_touched(tmp_path):
    rc, calls, _ = _reconcile(tmp_path, {"exists": "0"})
    assert rc == 4
    assert _mutations(calls) == []


# ---------------------------------------------------------------------------
# 恢复脚本本身：改动性调用只能出现在库里
# ---------------------------------------------------------------------------
def test_recovery_script_delegates_to_the_library():
    text = RECOVERY.read_text(encoding="utf-8")
    assert "reconcile_app_network" in text
    assert "lib/app-network-state.sh" in text
    # 只看会被 bash 执行的行：注释里解释「旧实现为什么错」会提到这些词（类 20.225）。
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    for forbidden in ("APP_ON_NET", "APP_HAS_ALIAS", "network connect", "network disconnect"):
        assert forbidden not in code, f"恢复脚本里不得再出现 {forbidden!r}（判定与改动都归库所有）"
