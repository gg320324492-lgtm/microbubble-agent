# -*- coding: utf-8 -*-
"""端到端验证：语音 → function_call → 本地 RAG → 结果回传 → 语音播报

2026-11-30 已确认：
  ✅ tools 生效，模型会发 function_call（包在 session.event 里）
  ✅ 参数识别准确（"杜同贺" → {"member_name":"杜桐赫"}，同音字）
  ❓ 未知：function_call_output 能不能回传

本脚本把真实的任务数据回传给模型，看它会不会用这个数据来回答。

用法：
    DASHSCOPE_API_KEY=... python scripts/research/qwen_rag_probe.py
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

TOOLS = [{
    "type": "function",
    "function": {
        "name": "query_member_tasks",
        "description": "查询某个成员当前负责的任务",
        "parameters": {
            "type": "object",
            "properties": {"member_name": {"type": "string"}},
            "required": ["member_name"],
        },
    },
}]

# 模拟本地 RAG/数据库返回的结果
FAKE_DB_RESULT = {
    "member": "杜同贺",
    "tasks": [
        {"title": "完成微纳米气泡对细菌膜损伤的分子动力学模拟", "status": "进行中", "due": "2026-12-05"},
        {"title": "整理 11 月组会汇报材料", "status": "进行中", "due": "2026-12-08"},
    ],
}

# 回传 function_call_output 的候选事件名
OUTPUT_CANDIDATES = [
    "session.function_call_output",
    "function_call_output",
    "session.input_function_call_output",
]


async def run(key: str, pcm: bytes, output_event: str) -> dict:
    got = {"err": None, "tool_call": None, "text": [], "audio": 0, "output_accepted": None, "evs": []}

    async with websockets.connect(
        URL, additional_headers={"Authorization": f"Bearer {key}"},
        open_timeout=10, close_timeout=3, max_size=None,
    ) as ws:
        await ws.send(json.dumps({
            "type": "session.update", "event_id": uuid.uuid4().hex,
            "session": {
                "model": SESSION_MODEL,
                "modalities": ["text", "audio"],
                "instructions": "你是课题组助手小气。用户问任务时必须调用工具查询，然后根据查询结果回答。",
                "input_audio_format": "pcm",
                "output_audio_format": "pcm",
                "turn_detection": {"type": "server_vad"},
                "delegation": {"type": "client"},
                "tools": TOOLS,
            },
        }))
        while True:
            m = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
            if m.get("type") == "session.updated":
                break
            if m.get("type") == "error":
                got["err"] = m.get("error", {}).get("message")
                return got

        # 推音频
        start = asyncio.get_event_loop().time()
        off = 0
        while off < len(pcm):
            target = start + off / 32000
            now = asyncio.get_event_loop().time()
            if now < target:
                await asyncio.sleep(min(target - now, 0.02))
            await ws.send(json.dumps({
                "type": "session.input_audio.append", "event_id": uuid.uuid4().hex,
                "audio": base64.b64encode(pcm[off:off + FRAME]).decode(),
            }))
            off += FRAME

        # 收：等 function_call，然后回传结果
        deadline = asyncio.get_event_loop().time() + 40
        sent_output = False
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

            # 解包 session.event
            ev = m.get("event") if t == "session.event" else m
            inner = (ev or {}).get("type", "")

            if inner == "response.function_call_arguments.done":
                got["tool_call"] = {
                    "name": ev.get("name"),
                    "arguments": ev.get("arguments"),
                    "call_id": ev.get("call_id"),
                }
                print(f"  [tool] {got['tool_call']['name']}({got['tool_call']['arguments']})")

                # 回传结果
                payload = {
                    "type": output_event,
                    "event_id": uuid.uuid4().hex,
                    "call_id": ev.get("call_id"),
                    "output": json.dumps(FAKE_DB_RESULT, ensure_ascii=False),
                }
                await ws.send(json.dumps(payload))
                print(f"  [out] 回传 {output_event}")
                sent_output = True

            elif inner == "response.audio_transcript.delta" or "output_transcript" in inner:
                got["text"].append(ev.get("delta") or "")
            elif inner in ("response.audio.delta", "session.output_audio.delta"):
                got["audio"] += len(base64.b64decode(ev.get("delta") or ""))
            elif inner == "response.done":
                print("  [done] response.done")
                break

            if t == "error":
                got["err"] = m.get("error", {}).get("message")
                print(f"  [ERR] {got['err']}")
                break

            got["evs"].append(inner or t)

    got["text"] = "".join(got["text"])[:400]
    got["output_accepted"] = sent_output and not got["err"]
    return got


async def main() -> None:
    key = os.getenv("DASHSCOPE_API_KEY", "").strip()
    if not key:
        print("[FATAL] 未设置 DASHSCOPE_API_KEY")
        sys.exit(2)

    pcm = open("data/tmp/qwen-live-probe/q2_sil.pcm", "rb").read()

    for ev in OUTPUT_CANDIDATES:
        print(f"\n=== 试 {ev} ===")
        r = await run(key, pcm, ev)
        print(f"  tool_call={r['tool_call']}")
        print(f"  err={r['err']}")
        print(f"  text={r['text']!r}")
        print(f"  audio={r['audio']}B")
        if r["audio"] > 0 or (r["text"] and not r["err"]):
            print(f"\n✅ 可用：{ev}")
            return
        if r["err"] and "invalid" not in (r["err"] or "").lower():
            print(f"  ⚠️ 非'无效事件'类错误，可能事件名对但字段错：{r['err']}")


if __name__ == "__main__":
    asyncio.run(main())
