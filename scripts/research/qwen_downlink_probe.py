# -*- coding: utf-8 -*-
"""探测下行事件 —— 打印服务端返回的**每一个**事件类型

2026-11-30：上行已通（session.input_audio.append 被接受），但收不到回复。
需要知道服务端到底发了什么事件名。

用法：
    DASHSCOPE_API_KEY=... python scripts/research/qwen_downlink_probe.py [--seconds 20]
"""
from __future__ import annotations

import argparse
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
FRAME = 640  # 20ms @16k mono int16


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seconds", type=float, default=20.0, help="推多少秒音频")
    ap.add_argument("--pcm", default="data/tmp/qwen-live-probe/seg60.pcm")
    args = ap.parse_args()

    key = os.getenv("DASHSCOPE_API_KEY", "").strip()
    if not key:
        print("[FATAL] 未设置 DASHSCOPE_API_KEY")
        sys.exit(2)

    pcm = open(args.pcm, "rb").read()
    need = int(args.seconds * 16000 * 2)
    pcm = pcm[:need]
    print(f"[in] 推送 {len(pcm)/2/16000:.1f}s 音频")

    seen = Counter()
    order = []
    audio_bytes = 0
    texts = []

    async with websockets.connect(
        URL, additional_headers={"Authorization": f"Bearer {key}"},
        open_timeout=10, close_timeout=3, max_size=None,
    ) as ws:
        await ws.send(json.dumps({
            "type": "session.update", "event_id": uuid.uuid4().hex,
            "session": {
                "model": SESSION_MODEL,
                "modalities": ["text", "audio"],
                "instructions": "你是助手，简短回答。",
                "input_audio_format": "pcm",
                "output_audio_format": "pcm",
                "turn_detection": {"type": "server_vad"},
                "delegation": {"type": "client"},
            },
        }))

        # 等 ready，同时把事件都记下来
        ready = False
        while not ready:
            msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
            t = msg.get("type", "?")
            seen[t] += 1
            order.append(t)
            print(f"  <- {t}")
            if t == "session.updated":
                ready = True
            elif t == "error":
                print("  [ERR]", msg)
                return

        async def push() -> None:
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
                    "audio": base64.b64encode(pcm[off:off + FRAME]).decode("ascii"),
                }))
                off += FRAME
            print(f"[out] 推送完成 {asyncio.get_event_loop().time()-start:.1f}s")

        push_task = asyncio.create_task(push())

        # 收：推到完后额外等 20 秒
        idle_deadline = None
        while True:
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=1.0)
            except asyncio.TimeoutError:
                if push_task.done():
                    if idle_deadline is None:
                        idle_deadline = asyncio.get_event_loop().time() + 20
                    elif asyncio.get_event_loop().time() > idle_deadline:
                        print("[out] 收尾超时，结束")
                        break
                continue
            except websockets.exceptions.ConnectionClosed as e:
                print(f"[out] 连接关闭 {e}")
                break

            msg = json.loads(raw) if isinstance(raw, str) else None
            if not msg:
                continue
            t = msg.get("type", "?")
            seen[t] += 1
            order.append(t)
            if t == "session.usage.updated":
                print(f"  <- {t}  {json.dumps(msg, ensure_ascii=False)[:300]}")
            else:
                print(f"  <- {t}")

            if "audio" in t and "delta" in t:
                d = msg.get("delta") or msg.get("audio") or ""
                audio_bytes += len(base64.b64decode(d))
            if "transcript" in t and "delta" in t:
                texts.append(msg.get("delta") or "")
            if t == "error":
                print("  [ERR]", json.dumps(msg, ensure_ascii=False)[:400])

    print("\n=== 事件统计 ===")
    for t, c in seen.most_common():
        print(f"  {c:4d}  {t}")
    print(f"\n音频字节: {audio_bytes}  文本: {''.join(texts)[:300]!r}")
    print(f"事件顺序(前30): {order[:30]}")


if __name__ == "__main__":
    asyncio.run(main())
