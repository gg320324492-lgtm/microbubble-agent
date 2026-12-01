# -*- coding: utf-8 -*-
"""Qwen-Audio-3.1-Live 上游客户端 —— 封装实测协议差异

协议事实（2026-11-30 Phase 0 实测，详见
docs/research/2026-11-30-qwen-audio-live-integration-plan.md §1.3）：

  URL            : wss://maas.qianwenaiapi.com/api-ws/v1/realtime?model=qwen-audio-3.1-live
  session.model  : qwen-audio-3.1-realtime-flash   ← 与 URL 的 model 不是同一个
  turn_detection : server_vad                      ← smart_turn_v2 静默失效（不报错也不工作）
  delegation     : {"type": "client"}              ← 必须显式传

  client → server : session.update / session.input_audio.append / session.item.create
  server → client : session.created / session.updated / session.usage.updated
                    session.input_transcript.delta   （用户说的话）
                    session.output_transcript.delta  （模型回复文本）
                    session.output_audio.delta       （模型回复音频，base64 PCM 24k）
                    session.event                    （函数调用等内层事件都包在这里）

  ⚠️ 函数结果回传只能用 session.item.create + item.type=function_call_output
     （session.function_call_output / function_call_output / conversation.item.create 等
      8 个候选全部 Invalid client event，别再试）
  ⚠️ 计费按连接墙钟时间，不是音频时长 ⇒ 用完必须立刻 close

设计要点：
- 本模块只管「跟上游说话」，不碰业务（工具执行由调用方注入回调）
- 事件统一转成内部 VoiceEvent，屏蔽两层嵌套
- 所有网络异常收敛成 VoiceUpstreamError，由上层决定降级策略
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import uuid
from dataclasses import dataclass, field
from typing import AsyncIterator, Awaitable, Callable, Optional

logger = logging.getLogger("microbubble.realtime_voice")

try:  # websockets 在 requirements.txt 已有（>=12.0,<16.0）
    import websockets
    from websockets.exceptions import ConnectionClosed
except ImportError:  # pragma: no cover
    websockets = None  # type: ignore
    ConnectionClosed = Exception  # type: ignore


class VoiceUpstreamError(Exception):
    """上游不可用（建连失败 / 协议错误 / 被断开）"""


@dataclass
class VoiceEvent:
    """屏蔽上游两层嵌套后的统一事件"""

    # input_transcript / output_transcript / output_audio / function_call /
    # usage / turn_end（本轮结束，连接仍在）/ timeout / error
    type: str
    delta: str = ""                # 文本增量，或 base64 音频
    tool_name: str = ""            # function_call 时有效
    tool_args: str = ""            # function_call 时有效（JSON 字符串）
    call_id: str = ""              # function_call 时有效
    usage_seconds: float = 0.0     # usage 事件
    error: str = ""                # error 事件


@dataclass
class SessionConfig:
    """一次语音会话的配置"""

    instructions: str = "你是课题组助手小气，用中文简洁回答。"
    tools: list[dict] = field(default_factory=list)
    voice: Optional[str] = None
    # 单次连接的总墙钟上限（计费保护）。按墙钟计费，到点必须断开。
    # 180s：与上游自己的 180s 用户空闲超时对齐，再大也到不了。
    max_seconds: int = 180
    # 一轮对话的「空闲」上限：这么久没有任何上游事件就认为用户不说了，结束本轮。
    # ⚠️ 上游不发任何「本轮结束」事件（2026-11-30 实测），只能靠静默判定。
    idle_seconds: int = 30
    language: str = "zh"


# 上游内层事件 → 内部事件类型
_INNER_MAP = {
    "session.input_transcript.delta": "input_transcript",
    "session.output_transcript.delta": "output_transcript",
    "session.output_audio.delta": "output_audio",
    "session.usage.updated": "usage",
    "response.function_call_arguments.done": "function_call",
    "response.done": "done",
    "error": "error",
}


def _build_session_payload(cfg: SessionConfig, session_model: str) -> dict:
    session: dict = {
        "model": session_model,
        "modalities": ["text", "audio"],
        "instructions": cfg.instructions,
        "input_audio_format": "pcm",
        "output_audio_format": "pcm",
        # ⚠️ 只能 server_vad；smart_turn_v2 在这个账号上静默失效
        "turn_detection": {"type": "server_vad"},
        "delegation": {"type": "client"},
    }
    if cfg.tools:
        session["tools"] = cfg.tools
    if cfg.voice:
        session["voice"] = cfg.voice
    return {"type": "session.update", "event_id": uuid.uuid4().hex, "session": session}


class QwenLiveSession:
    """一次实时语音会话（用完必须 close，按墙钟计费）"""

    def __init__(self, url: str, api_key: str, session_model: str, cfg: SessionConfig):
        self._url = url
        self._key = api_key
        self._session_model = session_model
        self._cfg = cfg
        self._ws = None
        self._closed = False
        self._pending_tool: Optional[dict] = None

    @property
    def closed(self) -> bool:
        return self._closed

    async def connect(self, timeout: float = 10.0) -> None:
        """建连 + session.update + 等 session.updated

        ⚠️ 失败路径必须关闭已建立的连接 —— 否则会堆积占用
           `Throttling.ConcurrentConnectionQuota`（实测连试 6 次就触发），
           而且按墙钟计费，泄漏的连接一直在烧钱。
        """
        if websockets is None:
            raise VoiceUpstreamError("websockets 库未安装")
        try:
            self._ws = await websockets.connect(
                self._url,
                additional_headers={"Authorization": f"Bearer {self._key}"},
                open_timeout=timeout,
                close_timeout=3,
                max_size=None,
            )
        except Exception as e:  # noqa: BLE001
            raise VoiceUpstreamError(f"建连失败: {type(e).__name__}: {e}") from e

        try:
            await self._ws.send(
                json.dumps(_build_session_payload(self._cfg, self._session_model)))

            # 等 ready
            loop = asyncio.get_running_loop()
            deadline = loop.time() + timeout
            while loop.time() < deadline:
                try:
                    raw = await asyncio.wait_for(
                        self._ws.recv(), timeout=max(0.1, deadline - loop.time()))
                except asyncio.TimeoutError:
                    raise VoiceUpstreamError("等 session.updated 超时")
                except ConnectionClosed as e:
                    raise VoiceUpstreamError(f"建连阶段被断开: {e}") from e
                msg = json.loads(raw) if isinstance(raw, str) else None
                if not msg:
                    continue
                t = msg.get("type")
                if t == "session.updated":
                    logger.info("[realtime_voice] session ready")
                    return
                if t == "error":
                    err = msg.get("error", {})
                    raise VoiceUpstreamError(
                        f"session.update 被拒: {err.get('code')} {err.get('message')}")
            raise VoiceUpstreamError("等 session.updated 超时")
        except Exception:
            # 任何失败都要把连接关掉，否则并发配额会被泄漏的连接占满
            await self.close()
            raise

    async def send_audio(self, pcm_int16: bytes) -> None:
        """推一帧 16kHz mono int16 PCM"""
        if self._closed or self._ws is None:
            return
        try:
            await self._ws.send(json.dumps({
                "type": "session.input_audio.append",
                "event_id": uuid.uuid4().hex,
                "audio": base64.b64encode(pcm_int16).decode("ascii"),
            }))
        except ConnectionClosed:
            self._closed = True

    async def send_tool_result(self, call_id: str, output: str) -> None:
        """回传工具执行结果

        ⚠️ 只能用 session.item.create + item.type=function_call_output。
           其余 8 个候选事件名实测全部 Invalid client event。
        """
        if self._closed or self._ws is None:
            return
        await self._ws.send(json.dumps({
            "type": "session.item.create",
            "event_id": uuid.uuid4().hex,
            "item": {
                "type": "function_call_output",
                "call_id": call_id,
                "output": output,
            },
        }))

    async def events(self) -> AsyncIterator[VoiceEvent]:
        """持续产出内部事件，直到连接结束。

        多轮语义（2026-11-30 改造）：
        - 一次连接内可进行**多轮**对话：上游收到新音频就会继续回答
        - `max_seconds` 是**整条连接**的墙钟上限（计费保护），到点必断
        - `idle_seconds` 是**轮次空闲**上限：这么久没有任何上游事件 ⇒ 认为用户
          不说了，发 `turn_end` 让上层收尾本轮，但**不断开连接**
        - ⚠️ 上游**不发**任何「本轮结束」事件（实测只有 transcript / usage /
          audio），所以 turn_end 只能由静默判定产生
        """
        if self._ws is None:
            return
        loop = asyncio.get_running_loop()
        session_deadline = loop.time() + self._cfg.max_seconds
        # ⚠️ 不要在这里加 `max(5.0, ...)` 之类的下限：会把测试与灰度调参锁死。
        # 生产值由 config 的 REALTIME_VOICE_IDLE_SECONDS（默认 30）保证，
        # 下限若硬编码在代码里，改配置就不生效了（2026-11-30 踩过）。
        idle_limit = max(0.5, float(self._cfg.idle_seconds))
        last_activity = loop.time()
        turn_ended = False
        while not self._closed:
            now = loop.time()
            # 1) 整条连接的墙钟上限 —— 计费保护，必须硬断
            if now >= session_deadline:
                logger.info("[realtime_voice] 达到单会话上限 %ss，主动断开", self._cfg.max_seconds)
                yield VoiceEvent(type="timeout")
                break
            # 2) 轮次空闲上限 —— 只结束本轮，不断连接
            if not turn_ended and now - last_activity >= idle_limit:
                turn_ended = True
                logger.info("[realtime_voice] 本轮静默 %.0fs，判定本轮结束",
                            now - last_activity)
                yield VoiceEvent(type="turn_end")

            remaining = session_deadline - now
            try:
                raw = await asyncio.wait_for(self._ws.recv(), timeout=min(remaining, 1.0))
            except asyncio.TimeoutError:
                continue
            except ConnectionClosed:
                self._closed = True
                break

            msg = json.loads(raw) if isinstance(raw, str) else None
            if not msg:
                continue

            outer = msg.get("type", "")
            # 两层嵌套：函数调用等内层事件包在 session.event 里
            inner_msg = msg.get("event") if outer == "session.event" else msg
            inner = (inner_msg or {}).get("type", "")

            # ⚠️ usage 是**计费心跳**，不是对话活动 —— 实测上游每 ~5.5s 发一次
            # `session.usage.updated`，即使模型早已说完。若把它算作活动，
            # 空闲判定永远不会触发（踩过：idle_seconds=6 等 40s 都没出 turn_end）。
            if inner == "session.usage.updated":
                usage = (inner_msg.get("usage") or {}).get("seconds", 0)
                yield VoiceEvent(type="usage", usage_seconds=float(usage or 0))
                continue

            # 只有真正的对话事件才刷新「本轮活动」时间
            last_activity = loop.time()
            turn_ended = False

            kind = _INNER_MAP.get(inner)
            if kind == "input_transcript":
                yield VoiceEvent(type="input_transcript", delta=inner_msg.get("delta") or "")
            elif kind == "output_transcript":
                yield VoiceEvent(type="output_transcript", delta=inner_msg.get("delta") or "")
            elif kind == "output_audio":
                yield VoiceEvent(type="output_audio", delta=inner_msg.get("delta") or "")
            elif kind == "function_call":
                yield VoiceEvent(
                    type="function_call",
                    tool_name=inner_msg.get("name") or "",
                    tool_args=inner_msg.get("arguments") or "",
                    call_id=inner_msg.get("call_id") or "",
                )
            elif kind == "done":
                # ⚠️ 上游实测**从不发** response.done（2026-11-30，qwen_events_dump.py）。
                # 保留以防协议升级：真发时视为「本轮结束」而非「会话结束」。
                yield VoiceEvent(type="turn_end")
            elif kind == "error" or outer == "error":
                err = (inner_msg or msg).get("error", {})
                yield VoiceEvent(
                    type="error",
                    error=f"{err.get('code', '')} {err.get('message', '')}".strip(),
                )
                break

    async def close(self) -> None:
        """立刻断开（计费按墙钟，必须及时）"""
        if self._closed:
            return
        self._closed = True
        if self._ws is not None:
            try:
                await asyncio.wait_for(self._ws.close(), timeout=2.0)
            except Exception:  # noqa: BLE001
                pass
            self._ws = None


async def run_tool_bridge(
    session: QwenLiveSession,
    execute_tool: Callable[[str, dict], Awaitable[dict]],
) -> None:
    """把 function_call 转给业务层执行，再回传结果

    execute_tool(name, args_dict) -> dict（业务层返回值，会被序列化成 JSON 回传）
    """
    pass  # 由调用方在 events 循环里处理，见 app/api/v1/voice_live.py
