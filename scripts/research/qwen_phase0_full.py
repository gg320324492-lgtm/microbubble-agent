# -*- coding: utf-8 -*-
"""Phase 0 完整验收：协议 + 回环 + 延迟 + 音频落盘 + 计费对账

2026-11-30 实测确认的协议细节（全部写进本脚本，作为 Phase 1 的实现依据）：
  URL      : wss://maas.qianwenaiapi.com/api-ws/v1/realtime?model=qwen-audio-3.1-live
  session.model : qwen-audio-3.1-realtime-flash   （与 URL 的 model 不是同一个！）
  turn_detection: 必须 server_vad —— smart_turn_v2 在这个账号上不发 VAD、不回复
  delegation    : {"type": "client"} 必须显式传，否则 invalid_session_configuration

  client → server : session.update / session.input_audio.append
  server → client : session.created / session.updated / session.usage.updated
                    session.input_transcript.delta   （用户说的话）
                    session.output_transcript.delta  （模型回复文本）
                    session.output_audio.delta       （模型回复音频，base64）

  ⚠️ 计费 = 连接墙钟时间，不是音频时长（实测：零音频挂 15s 也扣 15s）
     ⇒ 用完必须立刻 close

用法：
    DASHSCOPE_API_KEY=... python scripts/research/qwen_phase0_full.py
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import sys
import time
import uuid
import wave

import websockets

URL = "wss://maas.qianwenaiapi.com/api-ws/v1/realtime?model=qwen-audio-3.1-live"
SESSION_MODEL = "qwen-audio-3.1-realtime-flash"
SR_IN = 16000
SR_OUT = 24000
FRAME = 640


async def run(audio_path: str, out_wav: str, max_wait: float, instructions: str) -> dict:
    key = os.getenv("DASHSCOPE_API_KEY", "").strip()
    if not key:
        print("[FATAL] 未设置 DASHSCOPE_API_KEY")
        sys.exit(2)

    pcm = open(audio_path, "rb").read()
    print(f"[in] {audio_path} = {len(pcm)/2/SR_IN:.1f}s")

    out_audio = bytearray()
    in_text: list[str] = []
    out_text: list[str] = []
    events: list[str] = []
    usage = 0.0
    t_connect = t_first_audio = t_first_text = None
    t0 = time.monotonic()

    async with websockets.connect(
        URL, additional_headers={"Authorization": f"Bearer {key}"},
        open_timeout=10, close_timeout=3, max_size=None,
    ) as ws:
        t_connect = time.monotonic() - t0
        await ws.send(json.dumps({
            "type": "session.update", "event_id": uuid.uuid4().hex,
            "session": {
                "model": SESSION_MODEL,
                "modalities": ["text", "audio"],
                "instructions": instructions,
                "input_audio_format": "pcm",
                "output_audio_format": "pcm",
                "turn_detection": {"type": "server_vad"},
                "delegation": {"type": "client"},
            },
        }))

        while True:
            m = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
            if m.get("type") == "session.updated":
                print(f"[ok] session ready ({(time.monotonic()-t0)*1000:.0f}ms)")
                break
            if m.get("type") == "error":
                print(f"[FATAL] {m}")
                return {"error": m}

        async def push():
            start = time.monotonic()
            off = 0
            while off < len(pcm):
                target = start + off / (SR_IN * 2)
                now = time.monotonic()
                if now < target:
                    await asyncio.sleep(min(target - now, 0.02))
                await ws.send(json.dumps({
                    "type": "session.input_audio.append",
                    "event_id": uuid.uuid4().hex,
                    "audio": base64.b64encode(pcm[off:off + FRAME]).decode("ascii"),
                }))
                off += FRAME
            print(f"[ok] 推送完成 {time.monotonic()-start:.1f}s")
            nonlocal_t_push_done[0] = time.monotonic()

        nonlocal_t_push_done = [None]
        push_task = asyncio.create_task(push())
        idle_after_push = None
        t_push_done = None
        got_response = False

        while True:
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=1.0)
            except asyncio.TimeoutError:
                if push_task.done():
                    if idle_after_push is None:
                        idle_after_push = time.monotonic()
                    # 收齐回复：有 response.done，或音频已停止增长且超时
                    if got_response:
                        break
                    if time.monotonic() - idle_after_push > max_wait:
                        break
                continue
            except websockets.exceptions.ConnectionClosed:
                break

            m = json.loads(raw) if isinstance(raw, str) else None
            if not m:
                continue
            t = m.get("type", "?")
            events.append(t)

            if t == "session.usage.updated":
                usage = max(usage, float(m.get("usage", {}).get("seconds", 0)))
            elif t == "session.input_transcript.delta":
                in_text.append(m.get("delta") or "")
            elif t == "session.output_transcript.delta":
                if t_first_text is None:
                    t_first_text = time.monotonic() - t0
                out_text.append(m.get("delta") or "")
            elif t == "session.output_audio.delta":
                if t_first_audio is None:
                    t_first_audio = time.monotonic() - t0
                out_audio.extend(base64.b64decode(m.get("delta") or ""))
            elif t == "response.done":
                got_response = True
            elif t == "error":
                print(f"[ERR] {json.dumps(m, ensure_ascii=False)[:300]}")

    # 落盘
    if out_audio:
        with wave.open(out_wav, "wb") as w:
            w.setparams((1, 2, SR_OUT, 0, "NONE", "not compressed"))
            w.writeframes(bytes(out_audio))

    report = {
        "input_sec": round(len(pcm) / 2 / SR_IN, 2),
        "connect_ms": round((t_connect or 0) * 1000),
        "first_reply_text_sec": round(t_first_text, 2) if t_first_text else None,
        "first_reply_audio_sec": round(t_first_audio, 2) if t_first_audio else None,
        "reply_latency_after_push_sec": (
            round(t_first_audio - nonlocal_t_push_done[0], 2)
            if (t_first_audio and nonlocal_t_push_done[0]) else None),
        "total_wallclock_sec": round(time.monotonic() - t0, 1),
        "billed_usage_sec": usage,
        "input_transcript": "".join(in_text)[:300],
        "output_transcript": "".join(out_text)[:300],
        "output_audio_bytes": len(out_audio),
        "output_audio_file": out_wav if out_audio else None,
        "event_counts": {e: events.count(e) for e in sorted(set(events))},
    }
    return report


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pcm", default="data/tmp/qwen-live-probe/seg60.pcm")
    ap.add_argument("--out", default="data/tmp/qwen-live-probe/reply.wav")
    ap.add_argument("--max-wait", type=float, default=15.0, help="推完后最多再等多久收尾")
    ap.add_argument("--instructions", default="你是课题组助手小气。请用中文简洁回答，不要长篇大论。")
    args = ap.parse_args()

    rep = asyncio.run(run(args.pcm, args.out, args.max_wait, args.instructions))
    print("\n=== Phase 0 报告 ===")
    print(json.dumps(rep, ensure_ascii=False, indent=2))

    # 自动判定
    print("\n=== 判定 ===")
    ok = True
    if rep.get("connect_ms", 9999) < 1000:
        print("  ✅ 建连 < 1s")
    else:
        print("  ❌ 建连过慢"); ok = False
    if (rep.get("first_reply_text_sec") or 99) < 5:
        print(f"  ✅ 首字延迟 {rep['first_reply_text_sec']}s")
    else:
        print("  ⚠️ 首字延迟偏大或未收到文本")
    if rep.get("output_audio_bytes", 0) > 0:
        print(f"  ✅ 收到音频 {rep['output_audio_bytes']} 字节")
    else:
        print("  ❌ 无音频"); ok = False
    if rep.get("input_transcript"):
        print(f"  ✅ 输入转写: {rep['input_transcript'][:60]}")
    print(f"  ℹ️ 计费 {rep.get('billed_usage_sec')}s（墙钟 {rep.get('total_wallclock_sec')}s）")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
