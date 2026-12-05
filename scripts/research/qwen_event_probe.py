# -*- coding: utf-8 -*-
"""探测正确的 client 事件名 —— 2026-11-30 实测用

背景：形态 B 的 URL（maas.qianwenaiapi.com）配 input_audio_buffer.append 报
unsupported_event，而模型页 quickstart 用 session.input_audio.append。
说明 URL 代次与事件名代次可能不一致，必须逐个试。

用法：
    DASHSCOPE_API_KEY=... python scripts/research/qwen_event_probe.py
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import sys
import uuid

import websockets

URL = "wss://maas.qianwenaiapi.com/api-ws/v1/realtime?model=qwen-audio-3.1-live"
SESSION_MODEL = "qwen-audio-3.1-realtime-flash"

# 候选：推音频
APPEND_CANDIDATES = [
    "input_audio_buffer.append",
    "session.input_audio.append",
    "input_audio.append",
    "audio.append",
]

# 候选：会话更新
UPDATE_CANDIDATES = [
    "session.update",
    "session.update_config",
]


def _key() -> str:
    k = os.getenv("DASHSCOPE_API_KEY", "").strip()
    if not k:
        print("[FATAL] 未设置 DASHSCOPE_API_KEY")
        sys.exit(2)
    return k


async def try_one(key: str, update_ev: str, append_ev: str, pcm: bytes) -> dict:
    """建一个新连接，用给定事件名推 1 帧音频，返回是否被接受。"""
    res = {"update": update_ev, "append": append_ev, "ready": False, "accepted": False, "err": None}
    try:
        async with websockets.connect(
            URL, additional_headers={"Authorization": f"Bearer {key}"},
            open_timeout=10, close_timeout=2, max_size=None,
        ) as ws:
            await ws.send(json.dumps({
                "type": update_ev, "event_id": uuid.uuid4().hex,
                "session": {
                    "model": SESSION_MODEL,
                    "modalities": ["text", "audio"],
                    "instructions": "简短回答。",
                    "input_audio_format": "pcm",
                    "output_audio_format": "pcm",
                    "turn_detection": {"type": "smart_turn_v2"},
                    "delegation": {"type": "client"},
                },
            }))
            deadline = asyncio.get_event_loop().time() + 10
            while asyncio.get_event_loop().time() < deadline:
                msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=8))
                t = msg.get("type")
                if t == "session.updated":
                    res["ready"] = True
                    break
                if t == "error":
                    res["err"] = msg.get("error", {}).get("message")
                    return res

            if not res["ready"]:
                return res

            # 推一帧 20ms
            frame = pcm[:640]
            await ws.send(json.dumps({
                "type": append_ev, "event_id": uuid.uuid4().hex,
                "audio": base64.b64encode(frame).decode("ascii"),
            }))

            # 看 3 秒内有没有 error
            deadline = asyncio.get_event_loop().time() + 3
            while asyncio.get_event_loop().time() < deadline:
                try:
                    msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=1.0))
                except asyncio.TimeoutError:
                    break
                if msg.get("type") == "error":
                    res["err"] = msg.get("error", {}).get("message")
                    return res
            res["accepted"] = True
            return res
    except Exception as e:  # noqa: BLE001
        res["err"] = f"{type(e).__name__}: {e}"
        return res


async def main() -> None:
    key = _key()
    pcm = open("data/tmp/qwen-live-probe/seg60.pcm", "rb").read()

    print("=== 试 update 事件名 ===")
    for u in UPDATE_CANDIDATES:
        r = await try_one(key, u, "input_audio_buffer.append", pcm)
        print(f"  {u:28s} ready={r['ready']} err={r['err']}")

    print("\n=== 试 append 事件名（用 session.update）===")
    ok = []
    for a in APPEND_CANDIDATES:
        r = await try_one(key, "session.update", a, pcm)
        mark = "✅" if r["accepted"] else "❌"
        print(f"  {mark} {a:32s} accepted={r['accepted']} err={r['err']}")
        if r["accepted"]:
            ok.append(a)

    print("\n=== 结论 ===")
    if ok:
        print(f"  可用 append 事件: {ok}")
    else:
        print("  所有候选都被拒 —— 需要查官方完整事件表")


if __name__ == "__main__":
    asyncio.run(main())
