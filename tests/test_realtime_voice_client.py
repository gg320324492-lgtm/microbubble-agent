# -*- coding: utf-8 -*-
"""QwenLiveSession 事件循环的纯逻辑测试（不连真实上游）

覆盖 2026-11-30 多轮改造引入的判定逻辑，以及踩过的坑：

1. **`usage` 是计费心跳，不是对话活动** —— 上游每 ~5.5s 发一次
   `session.usage.updated`，即使模型早已说完。第一版把它算作活动，
   导致 `idle_seconds=6` 等 40s 都等不到 `turn_end`。
2. **`turn_end` 只结束本轮，不关闭连接** —— 多轮的核心。
3. **墙钟上限到点硬断** —— 计费保护。
4. **`response.done` 映射成 turn_end 而非会话结束** —— 上游当前不发，
   但保留以防协议升级；若某天真发了，不能当成会话结束。

做法：用假 WebSocket 喂预设的消息序列，断言产出的事件类型与时间。
不 mock `events()` 本身 —— 要测的就是它。
"""
from __future__ import annotations

import asyncio
import json

import pytest

from app.services.qwen_live_client import (
    QwenLiveSession,
    SessionConfig,
    VoiceEvent,
)


class FakeWS:
    """按脚本产出消息的假 WebSocket。

    script: [(delay_seconds, payload_dict_or_str)]
    脚本用完后挂起（模拟上游静默），直到被取消。
    """

    def __init__(self, script):
        self._script = list(script)
        self._i = 0
        self.closed = False
        self._ready_at = None
        self._pending = None

    async def recv(self):
        """复刻真实 WebSocket 的阻塞语义。

        ⚠️ 三个必须复刻的点（每个都踩过）：
        1. **必须真的 await 挂起**，不能同步抛 TimeoutError —— 否则
           events() 里 1s 轮询变成极快自旋，事件循环被塞满，
           外层 asyncio.wait_for 的定时器得不到调度（实测：timeout=1.0
           的采集跑满了 5s 的 max_seconds 才退出）。
        2. **就绪时间用绝对时刻**，因为内层 wait_for 会周期性取消本次 recv，
           每次重新调用都要能续上同一个目标时刻。
        3. 就绪前抛 asyncio.TimeoutError（与真实 recv 超时一致），
           让 events() 的 `except asyncio.TimeoutError: continue` 走轮询分支。
        """
        loop = asyncio.get_running_loop()
        if self._ready_at is None:
            if self._i >= len(self._script):
                self._ready_at = loop.time() + 3600      # 脚本耗尽 ⇒ 长时间静默
            else:
                delay, payload = self._script[self._i]
                self._ready_at = loop.time() + (delay or 0)
                self._pending = payload
        # 小步休眠，让内层 wait_for(1.0) 有机会在 1s 处取消并重新进来
        while loop.time() < self._ready_at:
            await asyncio.sleep(min(0.05, self._ready_at - loop.time()))
        payload = self._pending
        self._i += 1
        self._ready_at = None
        self._pending = None
        return payload if isinstance(payload, str) else json.dumps(payload)

    async def close(self):
        self.closed = True


def _audio():
    return {"type": "session.output_audio.delta", "delta": "AAA="}


def _usage(seconds=5):
    return {"type": "session.usage.updated", "usage": {"seconds": seconds}}


def _transcript(text="你好"):
    return {"type": "session.output_transcript.delta", "delta": text}


def _make_session(script, max_seconds=60, idle_seconds=3):
    cfg = SessionConfig(
        instructions="test", tools=[], max_seconds=max_seconds,
        idle_seconds=idle_seconds,
    )
    sess = QwenLiveSession(
        url="wss://invalid.example", api_key="k",
        session_model="m", cfg=cfg,
    )
    sess._ws = FakeWS(script)
    return sess


async def _collect(sess, stop_on=("turn_end", "timeout", "error"), limit=60.0):
    """收集事件直到出现 stop_on 中的类型或超时。"""
    seen = []
    loop = asyncio.get_running_loop()
    deadline = loop.time() + limit

    async def _run():
        async for ev in sess.events():
            seen.append(ev)
            if ev.type in stop_on:
                return

    try:
        await asyncio.wait_for(_run(), timeout=limit)
    except asyncio.TimeoutError:
        pass
    return seen


# ---------------------------------------------------------------------------
# turn_end 判定
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_usage_heartbeat_does_not_block_turn_end():
    """🔴 核心回归：usage 心跳不能刷新活动时间。

    这条守的是 2026-11-30 踩过的坑 —— 上游每 5.5s 发 usage，
    若把它算作活动，turn_end 永远不会触发。
    """
    # ⚠️ 关键：心跳必须**一直持续**（真实上游每 ~5.5s 一个，永不停止）。
    # 之前两版用例都是有限的几个心跳，心跳一停 turn_end 总会来，
    # 于是注入故障（把 usage 算作活动）后测试仍然绿 —— 根本没测到 bug。
    # 现在让 usage 覆盖整个采集窗口（30 个 × 0.3s = 9s > limit 5s）：
    #   - 正确代码：1s 静默即出 turn_end
    #   - 故障代码：每个心跳都刷新活动时间，5s 内永远出不来
    script = [(0.01, _audio())] + [(0.3, _usage()) for _ in range(30)]
    sess = _make_session(script, idle_seconds=1, max_seconds=60)
    events = await _collect(sess, stop_on=("turn_end", "timeout"), limit=5)

    types = [e.type for e in events]
    assert "turn_end" in types, (
        f"usage 心跳阻止了 turn_end（心跳被误判为对话活动）: {types}")
    assert "timeout" not in types, f"不应触发墙钟上限: {types}"


@pytest.mark.asyncio
async def test_continuous_audio_defers_turn_end():
    """持续音频期间不应误触发 turn_end。"""
    script = [(0.02, _audio()) for _ in range(15)]  # 约 0.3s，短于 idle
    sess = _make_session(script, idle_seconds=1)
    events = await _collect(sess, limit=10)

    types = [e.type for e in events]
    # 音频都收到了，且 turn_end 出现在最后（音频停之后）
    assert types.count("output_audio") == 15
    if "turn_end" in types:
        assert types.index("turn_end") > types.index("output_audio")


@pytest.mark.asyncio
async def test_turn_end_does_not_close_session():
    """turn_end 之后连接仍可继续产出事件（多轮的核心）。"""
    script = [
        (0.01, _audio()),
        # idle 触发 turn_end
        (2.5, _transcript("第二轮")),
    ]
    sess = _make_session(script, idle_seconds=1)
    events = await _collect(sess, stop_on=("turn_end",), limit=10)

    assert [e.type for e in events].count("turn_end") == 1
    # 会话未被标记关闭
    assert sess.closed is False


@pytest.mark.asyncio
async def test_multiple_turns_produce_multiple_turn_ends():
    """两轮各自「有音频 → 静默」⇒ 产生两个 turn_end。

    ⚠️ 脚本必须覆盖两个完整周期：turn_end 只在收到新消息后才会重新计时，
    所以第二轮之后还需要一次静默才会出第二个 turn_end。
    """
    script = [
        (0.01, _audio()),
        (2.0, _audio()),     # 静默 2s 后（> idle 1s）⇒ 已出 turn_end，再发音频开第二轮
        (2.0, _audio()),     # 第二轮静默后再来一帧，确保第二轮也有活动
    ]
    sess = _make_session(script, idle_seconds=1, max_seconds=30)

    seen = []
    try:
        async def _run():
            async for ev in sess.events():
                seen.append(ev.type)
                if seen.count("turn_end") >= 2:
                    return
        await asyncio.wait_for(_run(), timeout=20)
    except asyncio.TimeoutError:
        pass

    assert seen.count("turn_end") >= 2, seen


# ---------------------------------------------------------------------------
# 墙钟上限
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_session_wall_clock_timeout():
    """到墙钟上限必须发 timeout 并结束。"""
    # 上游一直发音频，永远不会静默
    script = [(0.05, _audio()) for _ in range(100)]
    sess = _make_session(script, max_seconds=1, idle_seconds=60)
    events = await _collect(sess, limit=10)

    types = [e.type for e in events]
    assert "timeout" in types, types
    # timeout 是最后一个事件
    assert types[-1] == "timeout"


@pytest.mark.asyncio
async def test_timeout_not_emitted_before_deadline():
    """未到上限时不应发 timeout。

    ⚠️ _collect 的 limit 必须**小于** max_seconds，否则采集窗口本身
    就会越过 deadline，测出来的 timeout 是真实到期而非提前触发。
    """
    script = [(0.01, _audio())]
    sess = _make_session(script, max_seconds=60, idle_seconds=60)
    events = await _collect(sess, stop_on=("turn_end", "timeout"), limit=3)

    assert "timeout" not in [e.type for e in events]


# ---------------------------------------------------------------------------
# response.done 的语义（当前上游不发，但要防协议升级）
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_response_done_maps_to_turn_end_not_session_end():
    """若上游某天发 response.done，应视为本轮结束而非会话结束。

    改造前它映射成 done 并 break，导致一轮就断连。
    """
    script = [(0.01, {"type": "response.done", "response": {"status": "completed"}})]
    sess = _make_session(script, idle_seconds=60)
    events = await _collect(sess, stop_on=("turn_end", "timeout"), limit=5)

    types = [e.type for e in events]
    assert "turn_end" in types, types
    # 不能把整个会话判成结束
    assert "done" not in types
    assert sess.closed is False


# ---------------------------------------------------------------------------
# 两层嵌套与工具调用
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_function_call_unwrapped_from_session_event():
    """函数调用包在 session.event 里，必须能正确解出。"""
    script = [(
        0.01,
        {
            "type": "session.event",
            "event": {
                "type": "response.function_call_arguments.done",
                "name": "query_tasks",
                "arguments": '{"assignee_name":"杜同贺"}',
                "call_id": "call_1",
            },
        },
    )]
    sess = _make_session(script, idle_seconds=60)
    events = await _collect(sess, stop_on=("function_call",), limit=5)

    calls = [e for e in events if e.type == "function_call"]
    assert len(calls) == 1
    assert calls[0].tool_name == "query_tasks"
    assert "杜同贺" in calls[0].tool_args
    assert calls[0].call_id == "call_1"


@pytest.mark.asyncio
async def test_error_event_terminates():
    """上游 error 必须结束会话。"""
    script = [(
        0.01,
        {"type": "error", "error": {"code": "user_idle_timeout", "message": "closed"}},
    )]
    sess = _make_session(script, idle_seconds=60)
    events = await _collect(sess, limit=5)

    types = [e.type for e in events]
    assert "error" in types
    assert "user_idle_timeout" in events[-1].error


# ---------------------------------------------------------------------------
# SessionConfig 默认值（防止回退）
# ---------------------------------------------------------------------------

def test_session_config_defaults():
    """默认值守住：墙钟 180s（与上游空闲超时对齐）、轮次空闲 30s。"""
    cfg = SessionConfig()
    assert cfg.max_seconds == 180, "墙钟上限必须是 180s（与上游 180s 空闲超时对齐）"
    assert cfg.idle_seconds == 30
