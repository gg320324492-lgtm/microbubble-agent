# -*- coding: utf-8 -*-
"""探测是否支持多轮对话 —— 2026-11-30

发现的疑点：qwen_live_client.py 把 `response.done` 映射成 `done` 并 `break`，
即**一轮回答完就结束整个会话**。若上游其实支持多轮，当前实现就白白浪费了
"实时对话"的核心价值；若上游确实只支持单轮，那 90s 会话内只能问一次。

判据：收到 response.done 后**不关闭连接**，再推一段音频，看是否会有
第二次 response 事件（output_audio / output_transcript）。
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
PCM_PATH = os.getenv("PCM_PATH", "/tmp/q3_sil.pcm")

SESSION = {
    "type": "session.update",
    "event_id": uuid.uuid4().hex,
    "session": {
        "model": SESSION_MODEL,
        "modalities": ["text", "audio"],
        "instructions": "你是一个助手，回答要简短，一句话即可。",
        "input_audio_format": "pcm",
        "output_audio_format": "pcm",
        "turn_detection": {"type": "server_vad"},
        "delegation": {"type": "client"},
    },
}


def _key():
    k = os.getenv("DASHSCOPE_API_KEY", "").strip()
    if not k:
        for p in ("/tmp/.key", "/app/.key"):
            if os.path.exists(p):
                k = open(p, encoding="utf-8").read().strip()
                break
    if not k:
        print("[FATAL] 未设置 DASHSCOPE_API_KEY"); sys.exit(2)
    return k


async def _push(ws, pcm):
    for i in range(0, len(pcm), 640):
        await ws.send(json.dumps({
            "type": "session.input_audio.append",
            "event_id": uuid.uuid4().hex,
            "audio": base64.b64encode(pcm[i:i + 640]).decode(),
        }))


async def _tail(ws, frames=75):
    s = base64.b64encode(b"\x00" * 640).decode()
    for _ in range(frames):
        await ws.send(json.dumps({
            "type": "session.input_audio.append",
            "event_id": uuid.uuid4().hex, "audio": s,
        }))


def _parse(raw):
    m = json.loads(raw)
    outer = m.get("type", "")
    inner_msg = m.get("event") if outer == "session.event" else m
    return outer, inner_msg, (inner_msg or {}).get("type", "")


async def main() -> int:
    key = _key()
    pcm = open(PCM_PATH, "rb").read()
    ws = await websockets.connect(
        URL, additional_headers={"Authorization": f"Bearer {key}"},
        open_timeout=15, close_timeout=3, max_size=None)

    try:
        await ws.send(json.dumps(SESSION))
        while True:
            raw = await asyncio.wait_for(ws.recv(), timeout=15)
            o, im, i = _parse(raw)
            if i == "session.updated":
                print("[ok] session ready"); break
            if i == "error":
                print("[FATAL]", im.get("error")); return 1

        for turn in (1, 2):
            print(f"\n=== 第 {turn} 轮：推音频 ===")
            await _push(ws, pcm)
            await _tail(ws)

            audio = 0
            done_seen = False
            deadline = asyncio.get_running_loop().time() + 45
            while asyncio.get_running_loop().time() < deadline:
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=3.0)
                except asyncio.TimeoutError:
                    if done_seen:
                        break
                    continue
                o, im, i = _parse(raw)
                if i == "session.output_audio.delta":
                    audio += 1
                elif i == "response.done":
                    st = (im.get("response") or {}).get("status")
                    print(f"    response.done status={st}")
                    done_seen = True
                    break
                elif i == "error":
                    print("    error:", im.get("error"))
                    break
            print(f"    本轮音频帧: {audio}")
            if not done_seen:
                print("    ⚠️ 本轮没收到 response.done")
            await asyncio.sleep(1)

        print("\n" + "=" * 60)
        print("判据：第 2 轮若也有音频帧 ⇒ 支持多轮；若为 0 ⇒ 单轮")
    finally:
        try:
            await ws.close()
        except Exception:  # noqa: BLE001
            pass
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
