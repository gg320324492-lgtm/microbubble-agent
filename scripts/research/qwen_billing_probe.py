# -*- coding: utf-8 -*-
"""验证计费口径 —— 是「音频时长」还是「连接墙钟时间」

2026-11-30 初步观察：推 8s 音频 + 挂 20s 空闲 ⇒ usage 涨到 30s，疑似墙钟计费。
本脚本做三组对照，每组独立建连：

  A. 只建连，不推任何音频，挂 15s
  B. 推 10s 音频后立刻断开
  C. 推 10s 音频后挂 15s 再断开

判据：
  - A 的 usage > 0        ⇒ **墙钟计费**（最贵，必须断流）
  - A = 0 且 B ≈ 10 且 C ≈ 10 ⇒ 按音频计费
  - A = 0 且 B ≈ 10 且 C ≈ 25 ⇒ 音频 + 空闲都算

用法：
    DASHSCOPE_API_KEY=... python scripts/research/qwen_billing_probe.py
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import sys
import time
import uuid

import websockets

URL = "wss://maas.qianwenaiapi.com/api-ws/v1/realtime?model=qwen-audio-3.1-live"
SESSION_MODEL = "qwen-audio-3.1-realtime-flash"
FRAME = 640


async def run_case(name: str, key: str, audio_sec: float, idle_sec: float) -> dict:
    """返回该会话结束时服务端报告的 usage.seconds"""
    pcm = b""
    if audio_sec > 0:
        raw = open("data/tmp/qwen-live-probe/seg60.pcm", "rb").read()
        pcm = raw[: int(audio_sec * 32000)]

    usage = 0.0
    t0 = time.monotonic()
    try:
        async with websockets.connect(
            URL, additional_headers={"Authorization": f"Bearer {key}"},
            open_timeout=10, close_timeout=2, max_size=None,
        ) as ws:
            await ws.send(json.dumps({
                "type": "session.update", "event_id": uuid.uuid4().hex,
                "session": {
                    "model": SESSION_MODEL,
                    "modalities": ["text", "audio"],
                    "input_audio_format": "pcm",
                    "output_audio_format": "pcm",
                    "turn_detection": {"type": "smart_turn_v2"},
                    "delegation": {"type": "client"},
                },
            }))
            while True:
                msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
                if msg.get("type") == "session.updated":
                    break
                if msg.get("type") == "error":
                    return {"case": name, "err": msg, "usage": None}

            # 推音频
            if pcm:
                start = time.monotonic()
                off = 0
                while off < len(pcm):
                    target = start + off / 32000
                    now = time.monotonic()
                    if now < target:
                        await asyncio.sleep(min(target - now, 0.02))
                    await ws.send(json.dumps({
                        "type": "session.input_audio.append",
                        "event_id": uuid.uuid4().hex,
                        "audio": base64.b64encode(pcm[off:off + FRAME]).decode(),
                    }))
                    off += FRAME

            # 空闲等待，同时持续读 usage
            deadline = time.monotonic() + idle_sec
            while time.monotonic() < deadline:
                try:
                    msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=0.5))
                except asyncio.TimeoutError:
                    continue
                if msg.get("type") == "session.usage.updated":
                    usage = max(usage, float(msg.get("usage", {}).get("seconds", 0)))
    except Exception as e:  # noqa: BLE001
        return {"case": name, "err": f"{type(e).__name__}: {e}", "usage": usage}

    return {
        "case": name,
        "audio_pushed_sec": audio_sec,
        "idle_sec": idle_sec,
        "wallclock_sec": round(time.monotonic() - t0, 1),
        "billed_usage_sec": usage,
    }


async def main() -> None:
    key = os.getenv("DASHSCOPE_API_KEY", "").strip()
    if not key:
        print("[FATAL] 未设置 DASHSCOPE_API_KEY")
        sys.exit(2)

    cases = [
        ("A. 零音频 + 挂 15s", 0, 15),
        ("B. 10s 音频 + 立刻断", 10, 0),
        ("C. 10s 音频 + 挂 15s", 10, 15),
    ]
    results = []
    for name, a, i in cases:
        print(f"\n--- {name} ---")
        r = await run_case(name, key, a, i)
        results.append(r)
        print("   ", json.dumps(r, ensure_ascii=False))

    print("\n=== 结论 ===")
    a_r = results[0]
    b_r = results[1]
    c_r = results[2]
    print(f"  A（零音频）计费 {a_r.get('billed_usage_sec')}s  ← 若 >0 则按墙钟计费")
    print(f"  B（10s 音频立刻断）计费 {b_r.get('billed_usage_sec')}s")
    print(f"  C（10s 音频挂 15s）计费 {c_r.get('billed_usage_sec')}s")

    a_u = a_r.get("billed_usage_sec") or 0
    if a_u > 2:
        print("\n  ⚠️⚠️ 判定：**按连接墙钟时间计费**")
        print("      ⇒ 唤醒后必须立刻断流，静音挂着也在烧钱")
    else:
        print("\n  判定：按音频时长计费，静音不计费")


if __name__ == "__main__":
    asyncio.run(main())
