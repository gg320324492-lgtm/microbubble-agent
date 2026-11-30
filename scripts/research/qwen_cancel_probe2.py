# -*- coding: utf-8 -*-
"""探测上游「打断」协议 —— 第二轮（2026-11-30）

第一轮结论：6 个候选取消事件全部 `unsupported_event: Invalid client event`。
官方文档写的 `response.cancel` 属于另一代 API（OpenAI 兼容代），本 endpoint
用 `session.*` 前缀（Phase 0 已证明 `input_audio_buffer.append` 也被拒）。

本轮做两件事：
1. 再试一批 `session.*` 变体（防止漏掉正确拼写）
2. **验证 VAD 自动打断**：模型播报期间推用户语音，看上游是否自己取消
   （官方文档明说「Interruption by new speech is described as VAD behavior,
   not as a dedicated client event」⇒ 这才是本代的正确机制）

判据仍是「取消后 output_audio 是否真的停止」，不只看有没有报错。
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

MORE_CANDIDATES = [
    "session.output_audio.cancel",
    "session.output.cancel",
    "session.turn.cancel",
    "session.response.stop",
    "session.response.clear",
    "session.output_audio.clear_all",
    "session.response.cancel_all",
    "session.response.abort",
]

SESSION = {
    "type": "session.update",
    "event_id": uuid.uuid4().hex,
    "session": {
        "model": SESSION_MODEL,
        "modalities": ["text", "audio"],
        "instructions": "你是一个助手。用户提问后请详细回答，至少说 30 秒。",
        "input_audio_format": "pcm",
        "output_audio_format": "pcm",
        "turn_detection": {"type": "server_vad"},
        "delegation": {"type": "client"},
    },
}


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


async def _open(key):
    ws = await websockets.connect(
        URL, additional_headers={"Authorization": f"Bearer {key}"},
        open_timeout=15, close_timeout=3, max_size=None)
    await ws.send(json.dumps(SESSION))
    while True:
        raw = await asyncio.wait_for(ws.recv(), timeout=15)
        m = json.loads(raw)
        if m.get("type") == "session.updated":
            return ws
        if m.get("type") == "error":
            raise RuntimeError(f"session.update: {m.get('error')}")


async def _push(ws, pcm: bytes):
    for i in range(0, len(pcm), 640):
        await ws.send(json.dumps({
            "type": "session.input_audio.append",
            "event_id": uuid.uuid4().hex,
            "audio": base64.b64encode(pcm[i:i + 640]).decode(),
        }))


async def _tail_silence(ws, frames=75):
    silence = base64.b64encode(b"\x00" * 640).decode()
    for _ in range(frames):
        await ws.send(json.dumps({
            "type": "session.input_audio.append",
            "event_id": uuid.uuid4().hex,
            "audio": silence,
        }))


def _parse(raw):
    m = json.loads(raw)
    outer = m.get("type", "")
    inner_msg = m.get("event") if outer == "session.event" else m
    return outer, inner_msg, (inner_msg or {}).get("type", "")


async def probe_event_name(key, ev, pcm):
    """试一个候选取消事件名"""
    res = {"event": ev, "before": 0, "after": 0, "err": None, "done_status": None}
    ws = await _open(key)
    try:
        await _push(ws, pcm)
        await _tail_silence(ws)
        sent = False
        deadline = asyncio.get_running_loop().time() + 45
        while asyncio.get_running_loop().time() < deadline:
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=2.0)
            except asyncio.TimeoutError:
                continue
            outer, inner_msg, inner = _parse(raw)
            if inner == "session.output_audio.delta":
                if not sent:
                    res["before"] += 1
                    if res["before"] >= 5:
                        await ws.send(json.dumps(
                            {"type": ev, "event_id": uuid.uuid4().hex}))
                        sent = True
                else:
                    res["after"] += 1
                    if res["after"] >= 8:
                        break
            elif inner == "error" or outer == "error":
                err = inner_msg.get("error") or {}
                res["err"] = f"{err.get('code')}: {err.get('message')}"
                break
            elif inner == "response.done":
                res["done_status"] = (inner_msg.get("response") or {}).get("status")
                break
    finally:
        try:
            await ws.close()
        except Exception:  # noqa: BLE001
            pass
    return res


async def probe_vad_bargein(key, pcm):
    """模型播报期间推用户语音 ⇒ 上游是否自动取消（VAD barge-in）"""
    res = {"before": 0, "after": 0, "done_status": None, "saw_cancelled": False,
           "events": []}
    ws = await _open(key)
    try:
        await _push(ws, pcm)
        await _tail_silence(ws)
        barged = False
        deadline = asyncio.get_running_loop().time() + 60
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
                        # 推「用户插话」音频（用同一段 PCM 冒充）
                        await _push(ws, pcm)
                        barged = True
                else:
                    res["after"] += 1
                    if res["after"] >= 12:
                        break
            elif inner == "response.done":
                resp = inner_msg.get("response") or {}
                res["done_status"] = resp.get("status")
                if resp.get("status") == "cancelled":
                    res["saw_cancelled"] = True
                break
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

    print("=" * 60)
    print("A. 再试一批 session.* 取消事件名")
    print("=" * 60)
    for ev in MORE_CANDIDATES:
        r = await probe_event_name(key, ev, pcm)
        if r["err"]:
            print(f"  {ev:36s} 拒绝: {r['err'][:50]}")
        elif r["after"] == 0 and r["before"] > 0:
            print(f"  {ev:36s} ✅ 有效（取消后零音频）done={r['done_status']}")
        else:
            print(f"  {ev:36s} ? 前{r['before']}后{r['after']} done={r['done_status']}")
        await asyncio.sleep(2)

    print()
    print("=" * 60)
    print("B. VAD 自动打断（播报中推用户语音）")
    print("=" * 60)
    r = await probe_vad_bargein(key, pcm)
    print(f"  取消前 {r['before']} 帧 / 推用户语音后 {r['after']} 帧")
    print(f"  response.done status = {r['done_status']}")
    print(f"  见到 cancelled = {r['saw_cancelled']}")
    tail = r["events"][-12:]
    print(f"  事件尾部: {tail}")

    ok = r["after"] == 0 or r["saw_cancelled"]
    print()
    print("=" * 60)
    print("结论: " + ("✅ VAD 打断可用（推用户语音即可中止播报）" if ok
                     else "❌ VAD 打断也不生效，只能靠本地丢弃音频"))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
