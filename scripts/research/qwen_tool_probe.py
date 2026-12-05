# -*- coding: utf-8 -*-
"""探测 Function Calling 是否可用 —— 决定 RAG 能不能接

2026-11-30 Phase 0 已确认 conversation.item.create / response.create 不可用。
如果 function_call_output 也不可用，那么「语音调 RAG」就必须走 Client 模式外的方案。

本脚本试：
  1. session.update 里带 tools，看模型会不会发起 function_call
  2. function_call_output 是否被接受
  3. 若不可用，退路是什么

用法：
    DASHSCOPE_API_KEY=... python scripts/research/qwen_tool_probe.py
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

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "query_member_tasks",
            "description": "查询某个成员当前负责的任务。用户问'某某的任务'时调用。",
            "parameters": {
                "type": "object",
                "properties": {
                    "member_name": {"type": "string", "description": "成员姓名"},
                },
                "required": ["member_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "query_recent_meetings",
            "description": "查询最近的会议列表与结论。用户问'上周会议''本周会议'时调用。",
            "parameters": {
                "type": "object",
                "properties": {
                    "days": {"type": "integer", "description": "回溯天数，默认 7"},
                },
            },
        },
    },
]


async def run(key: str, pcm: bytes, instructions: str) -> dict:
    got = {"evs": [], "tool_calls": [], "text": [], "audio": 0, "err": None}
    async with websockets.connect(
        URL, additional_headers={"Authorization": f"Bearer {key}"},
        open_timeout=10, close_timeout=3, max_size=None,
    ) as ws:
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
                "tools": TOOLS,
            },
        }))
        while True:
            m = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
            t = m.get("type")
            print(f"  <- {t}")
            if t == "session.updated":
                break
            if t == "error":
                got["err"] = m.get("error", {}).get("message")
                print(f"  [ERR] {got['err']}")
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
                "type": "session.input_audio.append",
                "event_id": uuid.uuid4().hex,
                "audio": base64.b64encode(pcm[off:off + FRAME]).decode(),
            }))
            off += FRAME
        print(f"  [out] 音频推送完成 {len(pcm)/32000:.1f}s")

        # 收 30 秒
        deadline = asyncio.get_event_loop().time() + 30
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
            detail = ""
            if t in ("session.event", "error") or "function" in t:
                detail = json.dumps(m, ensure_ascii=False)[:500]
            print(f"  <- {t}  {detail}")
            if "function_call" in t:
                got["tool_calls"].append(m)
            if "audio" in t and "delta" in t:
                got["audio"] += len(base64.b64decode(m.get("delta") or ""))
            if "transcript" in t and "delta" in t:
                got["text"].append(m.get("delta") or "")
            if t == "error":
                got["err"] = m.get("error", {}).get("message")
                break
    got["text"] = "".join(got["text"])[:200]
    return got


async def main() -> None:
    key = os.getenv("DASHSCOPE_API_KEY", "").strip()
    if not key:
        print("[FATAL] 未设置 DASHSCOPE_API_KEY")
        sys.exit(2)

    # 用 edge-tts 生成的问句（已含静音尾巴）
    pcm = open("data/tmp/qwen-live-probe/q2_sil.pcm", "rb").read()

    print("=== 测试 1：带 tools 的会话能否正常建立 ===")
    r = await run(
        key, pcm,
        "你是课题组助手小气。用户问任务或会议时，必须先调用工具查询，不要凭记忆回答。")
    print(f"\n结果: events={r['evs']}")
    print(f"      tool_calls={len(r['tool_calls'])} text={r['text']!r}")
    print(f"      audio={r['audio']}B err={r['err']}")

    if r["tool_calls"]:
        print("\n✅ Function Calling 可用！")
        for tc in r["tool_calls"]:
            print(f"   {json.dumps(tc, ensure_ascii=False)[:400]}")
    elif r["err"]:
        print(f"\n❌ 带 tools 时报错：{r['err']}")
    else:
        print("\n⚠️ 会话建立成功但没有发起 function_call")
        print("   ⇒ 可能是问句没触发工具，也可能 tools 未生效")


if __name__ == "__main__":
    asyncio.run(main())
