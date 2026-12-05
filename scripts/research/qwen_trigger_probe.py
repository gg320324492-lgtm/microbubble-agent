# -*- coding: utf-8 -*-
"""探测「怎么让模型开口」—— 第二轮

2026-11-30 第一轮结论：
  - input_audio_buffer.commit / session.input_audio.commit 都是 Invalid client event
  - response.create 本身**可用**，但报 "conversation has no messages or no user message"
  - smart_turn_v2 下服务端不发 VAD 事件、不回复

⇒ 说明：音频进了 buffer 但没变成 conversation message。
本轮试：
  1. conversation.item.create 注入文本 → response.create（验证文本通路）
  2. 音频 + conversation.item.create（音频是否自动成 message）
  3. turn_detection=server_vad（而非 smart_turn_v2）
  4. session.input_audio.commit 的正确名字候选

用法：
    DASHSCOPE_API_KEY=... python scripts/research/qwen_trigger_probe.py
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
FRAME = 640


def _sess(turn_detection):
    return {
        "model": SESSION_MODEL,
        "modalities": ["text", "audio"],
        "instructions": "你是助手，用中文简短回答。",
        "input_audio_format": "pcm",
        "output_audio_format": "pcm",
        "turn_detection": turn_detection,
        "delegation": {"type": "client"},
    }


async def run(name, key, turn_detection, audio_sec, after_events):
    pcm = b""
    if audio_sec > 0:
        pcm = open("data/tmp/qwen-live-probe/seg60.pcm", "rb").read()[: int(audio_sec * 32000)]

    got = {"audio": 0, "text": [], "evs": [], "err": None}
    try:
        async with websockets.connect(
            URL, additional_headers={"Authorization": f"Bearer {key}"},
            open_timeout=10, close_timeout=3, max_size=None,
        ) as ws:
            await ws.send(json.dumps({
                "type": "session.update", "event_id": uuid.uuid4().hex,
                "session": _sess(turn_detection)}))
            while True:
                m = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
                if m.get("type") == "session.updated":
                    break
                if m.get("type") == "error":
                    got["err"] = m.get("error", {}).get("message")
                    return got

            if pcm:
                start = asyncio.get_event_loop().time()
                off = 0
                while off < len(pcm):
                    target = start + off / 32000
                    now = asyncio.get_event_loop().time()
                    if now < target:
                        await asyncio.sleep(min(target - now, 0.02))
                    await ws.send(json.dumps({
                        "type": "session.input_audio.append",
                        "event_id": uuid.uuid4().hex,
                        "audio": base64.b64encode(pcm[off:off + FRAME]).decode()}))
                    off += FRAME

            for ev in after_events:
                await ws.send(json.dumps({"event_id": uuid.uuid4().hex, **ev}))
                print(f"    -> {ev['type']}")

            deadline = asyncio.get_event_loop().time() + 25
            while asyncio.get_event_loop().time() < deadline:
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=1.0)
                except asyncio.TimeoutError:
                    continue
                m = json.loads(raw) if isinstance(raw, str) else None
                if not m:
                    continue
                t = m.get("type", "?")
                if t == "session.usage.updated":
                    continue
                got["evs"].append(t)
                print(f"    <- {t}")
                if "audio" in t and "delta" in t:
                    got["audio"] += len(base64.b64decode(m.get("delta") or ""))
                if "transcript" in t and "delta" in t:
                    got["text"].append(m.get("delta") or "")
                if t == "error":
                    got["err"] = m.get("error", {}).get("message")
                    print(f"       [ERR] {got['err']}")
                    break
                if t == "response.done":
                    break
    except Exception as e:  # noqa: BLE001
        got["err"] = f"{type(e).__name__}: {e}"
    got["text"] = "".join(got["text"])[:200]
    return got


TEXT_ITEM = {
    "type": "conversation.item.create",
    "item": {
        "type": "message",
        "role": "user",
        "content": [{"type": "input_text", "text": "你好，请用一句话介绍你自己。"}],
    },
}

CASES = [
    ("1. 纯文本 item + response.create", None, 0, [TEXT_ITEM, {"type": "response.create"}]),
    ("2. 6s音频 + 文本item + response.create", None, 6, [TEXT_ITEM, {"type": "response.create"}]),
    ("3. server_vad 自动", {"type": "server_vad"}, 8, []),
    ("4. 音频 + response.create 直接", None, 6, [{"type": "response.create"}]),
]


async def main():
    key = os.getenv("DASHSCOPE_API_KEY", "").strip()
    if not key:
        print("[FATAL] 未设置 DASHSCOPE_API_KEY")
        sys.exit(2)
    for name, td, sec, evs in CASES:
        print(f"\n--- {name} ---")
        r = await run(name, key, td, sec, evs)
        print(f"    结果: audio={r['audio']}B text={r['text']!r} err={r['err']}")
        if r["audio"] > 0 or r["text"]:
            print(f"    ✅ 可用组合：{name}")
            break


if __name__ == "__main__":
    asyncio.run(main())
