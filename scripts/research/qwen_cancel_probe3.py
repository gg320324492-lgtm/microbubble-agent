# -*- coding: utf-8 -*-
"""探测 turn_detection 模式与打断能力 —— 第三轮（2026-11-30）

前两轮结论：
- 14 个取消事件名全部 `unsupported_event`
- server_vad 下播报中推用户语音，上游**不**自动取消

线索来自规划文档 §1.3 的对比表：
    turn_detection: {"type":"duplex"}  ← 本代（session.*）
    turn_detection: {"type":"smart_turn_v2"} ← 另一代（response.*）

Phase 0 只试过 server_vad 与 smart_turn_v2，**没试过 duplex**。
若 duplex 是「全双工」模式，它才可能支持边播边听 + 打断。

判据：
1. session.update 是否被接受（不报错）
2. 播报中推用户语音，output_audio 是否停止 / 是否出现 response.done(cancelled)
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

MODES = [
    {"type": "duplex"},
    {"type": "server_vad", "threshold": 0.5, "silence_duration_ms": 800},
    {"type": "server_vad", "interrupt_response": True},
    {"type": "server_vad", "allow_interruptions": True},
]


def _key() -> str:
    k = os.getenv("DASHSCOPE_API_KEY", "").strip()
    if not k:
        for p in ("/tmp/.key", "/app/.key"):
            if os.path.exists(p):
                k = open(p, encoding="utf-8").read().strip()
                break
    if not k:
        print("[FATAL] 未设置 DASHSCOPE_API_KEY")
        sys.exit(2)
    return k


def _session_payload(td):
    return {
        "type": "session.update",
        "event_id": uuid.uuid4().hex,
        "session": {
            "model": SESSION_MODEL,
            "modalities": ["text", "audio"],
            "instructions": "你是一个助手。用户提问后请详细回答，至少说 30 秒。",
            "input_audio_format": "pcm",
            "output_audio_format": "pcm",
            "turn_detection": td,
            "delegation": {"type": "client"},
        },
    }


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
            "event_id": uuid.uuid4().hex,
            "audio": s,
        }))


def _parse(raw):
    m = json.loads(raw)
    outer = m.get("type", "")
    inner_msg = m.get("event") if outer == "session.event" else m
    return outer, inner_msg, (inner_msg or {}).get("type", "")


async def probe(key, td, pcm):
    res = {"td": td, "accepted": False, "err": None, "before": 0, "after": 0,
           "done_status": None, "reason": None, "events": []}
    try:
        ws = await websockets.connect(
            URL, additional_headers={"Authorization": f"Bearer {key}"},
            open_timeout=15, close_timeout=3, max_size=None)
    except Exception as e:  # noqa: BLE001
        res["err"] = f"connect: {e}"
        return res

    try:
        await ws.send(json.dumps(_session_payload(td)))
        # 等 session.updated 或 error
        while True:
            raw = await asyncio.wait_for(ws.recv(), timeout=15)
            outer, inner_msg, inner = _parse(raw)
            if inner == "session.updated" or outer == "session.updated":
                res["accepted"] = True
                break
            if inner == "error" or outer == "error":
                err = inner_msg.get("error") or {}
                res["err"] = f"{err.get('code')}: {err.get('message')}"
                return res

        if not res["accepted"]:
            return res

        await _push(ws, pcm)
        await _tail(ws)
        barged = False
        deadline = asyncio.get_running_loop().time() + 55
        while asyncio.get_running_loop().time() < deadline:
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=2.0)
            except asyncio.TimeoutError:
                continue
            outer, inner_msg, inner = _parse(raw)
            if inner:
                res["events"].append(inner)
            if inner == "session.output_audio.delta":
                if not barged:
                    res["before"] += 1
                    if res["before"] >= 5:
                        await _push(ws, pcm)   # 用户插话
                        barged = True
                else:
                    res["after"] += 1
                    if res["after"] >= 12:
                        break
            elif inner == "response.done":
                resp = inner_msg.get("response") or {}
                res["done_status"] = resp.get("status")
                sd = resp.get("status_details") or {}
                res["reason"] = sd.get("reason")
                break
    except Exception as e:  # noqa: BLE001
        res["err"] = res["err"] or f"{type(e).__name__}: {e}"
    finally:
        try:
            await ws.close()
        except Exception:  # noqa: BLE001
            pass
    return res


async def main() -> int:
    key = _key()
    pcm = open(PCM_PATH, "rb").read()
    print(f"[in] {len(pcm) / 32000:.1f}s\n")

    for td in MODES:
        label = json.dumps(td, ensure_ascii=False)
        print(f"--- turn_detection = {label} ---")
        r = await probe(key, td, pcm)
        if not r["accepted"]:
            print(f"    ❌ 配置被拒: {r['err']}\n")
            await asyncio.sleep(2)
            continue
        print(f"    ✅ 配置被接受")
        print(f"    播报前 {r['before']} 帧 / 插话后 {r['after']} 帧")
        print(f"    response.done status={r['done_status']} reason={r['reason']}")
        if r["after"] == 0 or r["done_status"] == "cancelled":
            print(f"    ⇒ ✅ 支持打断")
        elif r["after"] >= 12:
            print(f"    ⇒ ❌ 插话不中止播报")
        else:
            print(f"    ⇒ ? 部分中止（{r['after']} 帧后停）")
        print()
        await asyncio.sleep(2)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
