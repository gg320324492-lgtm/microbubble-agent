# -*- coding: utf-8 -*-
"""dump 一轮对话的完整事件序列 —— 2026-11-30

目的：上一轮探测发现上游**从不发 `response.done`**（两轮都只有音频帧）。
而 `qwen_live_client.py` 的 `"response.done": "done"` 因此是死映射。

现在需要知道：**一轮回答结束时到底有没有任何信号？**
- 若没有 ⇒ 前端"解除音频抑制"只能靠静默超时判定
- 若有（某个别的名字）⇒ 用它

同时确认 `session.event` 里还包了哪些内层事件（Phase 0 只记录了函数调用）。
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import sys
import uuid
from collections import Counter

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
        "instructions": "你是一个助手，回答要非常简短，一句话即可。",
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
                k = open(p, encoding="utf-8").read().strip(); break
    if not k:
        print("[FATAL] no key"); sys.exit(2)
    return k


async def _push(ws, pcm):
    for i in range(0, len(pcm), 640):
        await ws.send(json.dumps({
            "type": "session.input_audio.append",
            "event_id": uuid.uuid4().hex,
            "audio": base64.b64encode(pcm[i:i + 640]).decode()}))


async def _tail(ws, frames=75):
    s = base64.b64encode(b"\x00" * 640).decode()
    for _ in range(frames):
        await ws.send(json.dumps({
            "type": "session.input_audio.append",
            "event_id": uuid.uuid4().hex, "audio": s}))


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
            m = json.loads(raw)
            o = m.get("type", "")
            im = m.get("event") if o == "session.event" else m
            i = (im or {}).get("type", "")
            if i == "session.updated":
                break
            if i == "error":
                print("[FATAL]", im.get("error")); return 1

        await _push(ws, pcm)
        await _tail(ws)

        seq = []          # 按出现顺序记录非音频事件
        audio_frames = 0
        silent_since = None
        deadline = asyncio.get_running_loop().time() + 50
        while asyncio.get_running_loop().time() < deadline:
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=1.5)
            except asyncio.TimeoutError:
                # 连续 3s 无任何消息 ⇒ 认为本轮结束
                if silent_since is None:
                    silent_since = asyncio.get_running_loop().time()
                elif asyncio.get_running_loop().time() - silent_since > 3.0:
                    print("\n[判据] 连续 3s 无消息 ⇒ 本轮结束（没有显式结束事件）")
                    break
                continue
            silent_since = None

            m = json.loads(raw)
            o = m.get("type", "")
            im = m.get("event") if o == "session.event" else m
            i = (im or {}).get("type", "")
            if i == "session.output_audio.delta":
                audio_frames += 1
                continue
            if i:
                seq.append(i)
                # 打印非音频事件的原始结构（便于找结束信号）
                print(f"[event] outer={o} inner={i}")
                print(f"        {json.dumps(im, ensure_ascii=False)[:300]}")

        print("\n" + "=" * 60)
        print(f"音频帧: {audio_frames}")
        print("非音频事件统计:", dict(Counter(seq)))
        print("顺序:", seq)
    finally:
        try:
            await ws.close()
        except Exception:  # noqa: BLE001
            pass
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
