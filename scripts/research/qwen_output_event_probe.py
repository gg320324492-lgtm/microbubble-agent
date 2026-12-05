# -*- coding: utf-8 -*-
"""系统探测 function_call_output 的正确事件名与字段

2026-11-30 已知：
  ✅ tools 生效，模型会发 function_call
  ❌ session.function_call_output / function_call_output /
     session.input_function_call_output 全部 "Invalid client event"

注意：模型在等待工具结果时会说填充语（"我来帮您查询…"），
      **不能把填充语的音频当成"回传成功"的证据**。判据必须是：
      模型复述了只有回传数据里才有的内容（如具体任务名）。

用法：
    DASHSCOPE_API_KEY=... python scripts/research/qwen_output_event_probe.py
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

# 只有回传数据里才有的"暗号"，用来判断模型是否真的用上了数据
CANARY = "量子泡沫校准仪"

FAKE_RESULT = {
    "member": "杜同贺",
    "tasks": [{"title": f"{CANARY}的维护", "status": "进行中", "due": "2026-12-05"}],
}

# 候选：事件名 + 载荷构造方式
CANDIDATES = [
    ("session.function_call_output",
     lambda cid: {"type": "session.function_call_output", "event_id": uuid.uuid4().hex,
                  "call_id": cid, "output": json.dumps(FAKE_RESULT, ensure_ascii=False)}),
    ("session.input_function_call_output",
     lambda cid: {"type": "session.input_function_call_output", "event_id": uuid.uuid4().hex,
                  "call_id": cid, "output": json.dumps(FAKE_RESULT, ensure_ascii=False)}),
    ("session.input_function_call_output + item_id",
     lambda cid: {"type": "session.input_function_call_output", "event_id": uuid.uuid4().hex,
                  "item_id": cid, "output": json.dumps(FAKE_RESULT, ensure_ascii=False)}),
    ("session.input_function_call_output + result",
     lambda cid: {"type": "session.input_function_call_output", "event_id": uuid.uuid4().hex,
                  "call_id": cid, "result": json.dumps(FAKE_RESULT, ensure_ascii=False)}),
    ("session.input_tool_output",
     lambda cid: {"type": "session.input_tool_output", "event_id": uuid.uuid4().hex,
                  "call_id": cid, "output": json.dumps(FAKE_RESULT, ensure_ascii=False)}),
    ("session.tool_result",
     lambda cid: {"type": "session.tool_result", "event_id": uuid.uuid4().hex,
                  "call_id": cid, "output": json.dumps(FAKE_RESULT, ensure_ascii=False)}),
    ("session.input_function_result",
     lambda cid: {"type": "session.input_function_result", "event_id": uuid.uuid4().hex,
                  "call_id": cid, "output": json.dumps(FAKE_RESULT, ensure_ascii=False)}),
    ("session.function_result",
     lambda cid: {"type": "session.function_result", "event_id": uuid.uuid4().hex,
                  "call_id": cid, "output": json.dumps(FAKE_RESULT, ensure_ascii=False)}),
]


async def run(key: str, pcm: bytes, ev_name: str, build) -> dict:
    got = {"err": None, "canary_heard": False, "text": [], "audio": 0, "filler": False}

    async with websockets.connect(
        URL, additional_headers={"Authorization": f"Bearer {key}"},
        open_timeout=10, close_timeout=3, max_size=None,
    ) as ws:
        await ws.send(json.dumps({
            "type": "session.update", "event_id": uuid.uuid4().hex,
            "session": {
                "model": SESSION_MODEL, "modalities": ["text", "audio"],
                "instructions": ("你是助手小气。用户问任务时必须调用工具，"
                                 "然后严格根据工具返回的数据回答，不要自己编。"),
                "input_audio_format": "pcm", "output_audio_format": "pcm",
                "turn_detection": {"type": "server_vad"},
                "delegation": {"type": "client"}, "tools": TOOLS,
            },
        }))
        while True:
            m = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
            if m.get("type") == "session.updated":
                break
            if m.get("type") == "error":
                got["err"] = m.get("error", {}).get("message")
                return got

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

        deadline = asyncio.get_event_loop().time() + 30
        sent = False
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
            ev = m.get("event") if t == "session.event" else m
            inner = (ev or {}).get("type", "")

            if inner == "response.function_call_arguments.done" and not sent:
                cid = ev.get("call_id")
                await ws.send(json.dumps(build(cid)))
                sent = True
                print(f"    -> {ev_name} 已发送")

            if "transcript" in inner and "delta" in inner:
                d = ev.get("delta") or ""
                got["text"].append(d)
                if CANARY in d:
                    got["canary_heard"] = True
            if inner.endswith("audio.delta"):
                got["audio"] += len(base64.b64decode(ev.get("delta") or ""))
            if inner == "response.done":
                break
            if t == "error":
                got["err"] = m.get("error", {}).get("message")
                print(f"    [ERR] {got['err']}")
                break

    got["text"] = "".join(got["text"])
    if "我来帮您" in got["text"] or "帮您查询" in got["text"]:
        got["filler"] = True
    return got


async def main() -> None:
    key = os.getenv("DASHSCOPE_API_KEY", "").strip()
    if not key:
        print("[FATAL] 未设置 DASHSCOPE_API_KEY")
        sys.exit(2)
    pcm = open("data/tmp/qwen-live-probe/q2_sil.pcm", "rb").read()

    print(f"暗号 = {CANARY}（只有回传数据里有，模型不可能自己编出来）\n")
    winner = None
    for name, build in CANDIDATES:
        print(f"=== {name} ===")
        r = await run(key, pcm, name, build)
        print(f"    err={r['err']}")
        print(f"    文本={r['text'][:160]!r}")
        print(f"    暗号出现={r['canary_heard']}  音频={r['audio']}B")
        if r["canary_heard"]:
            print(f"\n    ✅✅ 确认可用：{name}")
            winner = name
            break
        if r["filler"] and not r["err"]:
            print("    ⚠️ 只听到填充语，数据没进模型")
        print()

    print("\n=== 结论 ===")
    if winner:
        print(f"  ✅ 回传事件名 = {winner}")
    else:
        print("  ❌ 所有候选都不可用 —— 需要查官方完整事件表或参考实现")


if __name__ == "__main__":
    asyncio.run(main())
