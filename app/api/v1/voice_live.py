# -*- coding: utf-8 -*-
"""实时语音对话 WebSocket 代理（Qwen-Audio-3.1-Live）

链路：
  浏览器 ──WS(binary PCM 16k)──> 本模块 ──WS──> Qwen Live
                                    │
                                    ├─ function_call → 本地 Agent 工具层
                                    └─ 结果回传 → 模型继续播报

为什么必须做代理，不能让浏览器直连：
  1. API Key 不能进浏览器（项目铁律：密钥不出服务端）
  2. 需要鉴权 + 限流（HTTP 限流中间件**不覆盖 WS**，必须在这里自己做）
  3. 需要计费保护（实测按**连接墙钟**计费，零音频挂着也扣钱）

协议：浏览器 ↔ 本模块
  上行：二进制帧 = 16kHz mono int16 PCM（建议 20ms/帧）
        文本帧 = JSON 控制消息 {"type": "stop"}
  下行：JSON 文本帧
        {"type":"input_transcript","text":...}   用户说的话
        {"type":"output_transcript","text":...}  模型回复文本
        {"type":"output_audio","pcm":"<base64>"} 模型回复音频（24kHz mono int16）
        {"type":"tool_call","name":...,"args":...} 正在调用工具
        {"type":"usage","seconds":N}             已计费秒数
        {"type":"turn_end"}                      本轮结束（连接仍在，可继续问）
        {"type":"error","message":...}           出错（随后断开）

多轮语义（2026-11-30）：一条连接内可连续多轮对话。`turn_end` 只是本轮收尾，
**不要**据此关闭连接。会话由以下之一结束：用户点停止 / 达到
REALTIME_VOICE_MAX_SECONDS 墙钟上限 / 上游断开。

⚠️ 按墙钟计费 ⇒ 不用时必须立刻 close；后端到 max_seconds 也会强制断开。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from app.config import settings
from app.core.database import async_session
from app.core.redis import get_redis
from app.core.security import decode_token
from app.services import realtime_voice_tools
from app.services.qwen_live_client import (
    QwenLiveSession,
    SessionConfig,
    VoiceEvent,
    VoiceUpstreamError,
)

logger = logging.getLogger("microbubble.realtime_voice")

router = APIRouter()

# 单用户建连频率限制（HTTP 限流中间件不覆盖 WS，必须自己做）
_SESSION_RATE_KEY = "realtime_voice:sessions:{uid}"
_SESSION_RATE_WINDOW = 300  # 5 分钟


async def _check_session_rate(user_id: int) -> bool:
    """返回 True = 允许建连。Redis 不可用时放行（不能因限流设施故障阻断功能）。"""
    try:
        r = await get_redis()
        key = _SESSION_RATE_KEY.format(uid=user_id)
        count = await r.incr(key)
        if count == 1:
            await r.expire(key, _SESSION_RATE_WINDOW)
        limit = int(settings.REALTIME_VOICE_MAX_SESSIONS_PER_5MIN or 10)
        if count > limit:
            logger.warning("[realtime_voice] 用户 %s 建连超限 (%d/%d)", user_id, count, limit)
            return False
        return True
    except Exception as e:  # noqa: BLE001
        logger.warning("[realtime_voice] 限流检查失败，放行: %s", e)
        return True


async def _safe_send_json(ws: WebSocket, payload: dict) -> bool:
    """发送失败（客户端已断）返回 False，避免无意义的异常风暴"""
    try:
        await ws.send_json(payload)
        return True
    except Exception:  # noqa: BLE001
        return False


async def _pump_client_audio(ws: WebSocket, session: QwenLiveSession) -> None:
    """浏览器 → 上游：把二进制 PCM 帧转发上去"""
    try:
        while True:
            msg = await ws.receive()
            if msg.get("type") == "websocket.disconnect":
                break
            data = msg.get("bytes")
            if data:
                await session.send_audio(data)
                continue
            text = msg.get("text")
            if text:
                try:
                    ctrl = json.loads(text)
                except json.JSONDecodeError:
                    continue
                if ctrl.get("type") == "stop":
                    break
    except WebSocketDisconnect:
        pass
    except Exception as e:  # noqa: BLE001
        logger.debug("[realtime_voice] 上行结束: %s", e)


async def _pump_upstream_events(
    ws: WebSocket,
    session: QwenLiveSession,
    db,
    user_id: int,
) -> None:
    """上游 → 浏览器：转发事件，并处理 function_call"""
    async for ev in session.events():
        if ev.type == "input_transcript":
            await _safe_send_json(ws, {"type": "input_transcript", "text": ev.delta})

        elif ev.type == "output_transcript":
            await _safe_send_json(ws, {"type": "output_transcript", "text": ev.delta})

        elif ev.type == "output_audio":
            await _safe_send_json(ws, {"type": "output_audio", "pcm": ev.delta})

        elif ev.type == "function_call":
            logger.info("[realtime_voice] 工具调用 %s(%s)", ev.tool_name, ev.tool_args[:120])
            await _safe_send_json(ws, {
                "type": "tool_call", "name": ev.tool_name, "args": ev.tool_args,
            })
            output = await realtime_voice_tools.execute_tool_call(
                ev.tool_name, ev.tool_args, db, user_id)
            try:
                await session.send_tool_result(ev.call_id, output)
            except Exception as e:  # noqa: BLE001
                logger.warning("[realtime_voice] 回传工具结果失败: %s", e)

        elif ev.type == "usage":
            await _safe_send_json(ws, {"type": "usage", "seconds": ev.usage_seconds})

        elif ev.type == "timeout":
            await _safe_send_json(ws, {
                "type": "error",
                "message": f"会话已达 {settings.REALTIME_VOICE_MAX_SECONDS} 秒上限，已自动结束",
                "code": "session_timeout",
            })
            break

        elif ev.type == "error":
            await _safe_send_json(ws, {
                "type": "error", "message": ev.error, "code": "upstream_error",
            })
            break

        elif ev.type == "turn_end":
            # 本轮结束但**连接仍在**（多轮交互）：只通知前端收尾，不关闭
            await _safe_send_json(ws, {"type": "turn_end"})

        elif ev.type == "done":
            # 上游真发 response.done 时（当前实测不发）视为本轮结束，不断连
            await _safe_send_json(ws, {"type": "turn_end"})


@router.websocket("/ws/voice-live")
async def voice_live_websocket(websocket: WebSocket, token: str = ""):
    """实时语音对话（Qwen-Audio-3.1-Live 代理）

    查询参数：
      token  — JWT access token（与其它 WS 端点一致）
    """
    # ---- 鉴权 ----
    try:
        payload = decode_token(token)
        if payload.get("type") != "access":
            await websocket.close(code=4001)
            return
        user_id = int(payload.get("sub") or 0)
        if not user_id:
            await websocket.close(code=4001)
            return
    except Exception:  # noqa: BLE001
        await websocket.close(code=4001)
        return

    # ---- 开关 ----
    if not settings.REALTIME_VOICE_ENABLED:
        await websocket.close(code=4003)
        return
    api_key = (settings.REALTIME_VOICE_API_KEY or "").strip()
    if not api_key:
        logger.error("[realtime_voice] 未配置 REALTIME_VOICE_API_KEY")
        await websocket.close(code=4004)
        return

    # ---- 限流 ----
    if not await _check_session_rate(user_id):
        await websocket.close(code=4029)
        return

    await websocket.accept()

    started = time.monotonic()
    session: QwenLiveSession | None = None

    try:
        async with async_session() as db:
            # 成员名单注入 instructions —— 解决同音字（杜同贺→杜桐鹤）
            member_names = await realtime_voice_tools.load_member_names(db)
            cfg = SessionConfig(
                instructions=realtime_voice_tools.build_instructions(member_names),
                tools=realtime_voice_tools.build_qwen_tools(),
                max_seconds=int(settings.REALTIME_VOICE_MAX_SECONDS or 300),
                idle_seconds=int(settings.REALTIME_VOICE_IDLE_SECONDS or 30),
            )

            session = QwenLiveSession(
                url=settings.REALTIME_VOICE_URL,
                api_key=api_key,
                session_model=settings.REALTIME_VOICE_SESSION_MODEL,
                cfg=cfg,
            )

            try:
                await session.connect()
            except VoiceUpstreamError as e:
                logger.warning("[realtime_voice] 建连失败: %s", e)
                await _safe_send_json(websocket, {
                    "type": "error", "message": f"语音服务暂不可用：{e}",
                    "code": "upstream_unavailable",
                })
                return

            await _safe_send_json(websocket, {"type": "ready"})

            up = asyncio.create_task(_pump_client_audio(websocket, session))
            down = asyncio.create_task(
                _pump_upstream_events(websocket, session, db, user_id))

            done, pending = await asyncio.wait(
                {up, down}, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            for task in done:
                exc = task.exception()
                if exc:
                    logger.warning("[realtime_voice] 任务异常: %s", exc)

    except WebSocketDisconnect:
        pass
    except Exception as e:  # noqa: BLE001
        logger.exception("[realtime_voice] 会话异常")
        await _safe_send_json(websocket, {
            "type": "error", "message": str(e), "code": "internal_error"})
    finally:
        # ⚠️ 必须立刻断开上游 —— 按墙钟计费，挂着就烧钱
        if session is not None:
            await session.close()
        elapsed = time.monotonic() - started
        logger.info("[realtime_voice] 会话结束，墙钟 %.1fs，用户 %s", elapsed, user_id)
        try:
            await websocket.close()
        except Exception:  # noqa: BLE001
            pass
