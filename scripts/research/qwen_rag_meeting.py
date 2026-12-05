# -*- coding: utf-8 -*-
"""用真实会议数据验证「实时 RAG」—— 问上周会议内容

对比两组：
  A. 不给工具（模型只能靠训练记忆，应该答不出具体内容）
  B. 给工具 + 回传真实会议摘要（模型应该准确复述）

判据：暗号必须来自真实会议摘要，模型不可能编对。

用法：
    DASHSCOPE_API_KEY=... python scripts/research/qwen_rag_meeting.py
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
        "name": "query_recent_meetings",
        "description": "查询课题组最近的会议记录与结论摘要。用户问'上周会议''最近开会讲了什么'时调用。",
        "parameters": {
            "type": "object",
            "properties": {
                "days": {"type": "integer", "description": "回溯天数，默认 7"},
            },
        },
    },
}]

# 真实数据（会议 283，取自 DB）
MEETINGS = [{
    "id": 283,
    "title": "实验系统建设、无人船识别与阶段评审准备",
    "date": "2026-11-23",
    "duration_min": 154,
    "summary": ("本次组会围绕实验系统建设、无人水面艇识别、论文修改和研究生阶段评审准备展开。"
                "韩重阳汇报了实验系统配件采购、旧装置拆除与新装置搭建进展，"
                "并计划先完成摄像头模组—树莓派5—电脑之间的实时图像通信，再将设备安装到无人水面艇。"
                "张宏魁汇报了大鹏5升电……"),
}]

# 真实数据里才有、模型编不出的细节
CANARIES = ["韩重阳", "树莓派5", "无人水面艇", "阶段评审"]


async def run(key: str, pcm: bytes, with_tools: bool) -> dict:
    got = {"err": None, "text": [], "audio": 0, "tool": None,
           "canary_hits": [], "tool_used": False}

    sess = {
        "model": SESSION_MODEL, "modalities": ["text", "audio"],
        "instructions": ("你是课题组助手小气。用户问会议内容时必须调用工具查询真实记录，"
                         "然后严格根据查询结果回答；查不到就说查不到，绝不编造。"),
        "input_audio_format": "pcm", "output_audio_format": "pcm",
        "turn_detection": {"type": "server_vad"},
        "delegation": {"type": "client"},
    }
    if with_tools:
        sess["tools"] = TOOLS

    async with websockets.connect(
        URL, additional_headers={"Authorization": f"Bearer {key}"},
        open_timeout=10, close_timeout=3, max_size=None,
    ) as ws:
        await ws.send(json.dumps({
            "type": "session.update", "event_id": uuid.uuid4().hex, "session": sess}))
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

        deadline = asyncio.get_event_loop().time() + 45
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
                got["tool_used"] = True
                got["tool"] = {"name": ev.get("name"), "args": ev.get("arguments")}
                print(f"  [tool] {ev.get('name')}({ev.get('arguments')})")
                await ws.send(json.dumps({
                    "type": "session.item.create", "event_id": uuid.uuid4().hex,
                    "item": {
                        "type": "function_call_output",
                        "call_id": ev.get("call_id"),
                        "output": json.dumps({"meetings": MEETINGS}, ensure_ascii=False),
                    },
                }))
                sent = True
                print("  [out] 已回传真实会议数据")

            if "transcript" in inner and "delta" in inner:
                got["text"].append(ev.get("delta") or "")
            if inner.endswith("audio.delta"):
                got["audio"] += len(base64.b64decode(ev.get("delta") or ""))
            if inner == "response.done":
                break
            if t == "error":
                got["err"] = m.get("error", {}).get("message")
                break

    got["text"] = "".join(got["text"])
    got["canary_hits"] = [c for c in CANARIES if c in got["text"]]
    return got


async def main() -> None:
    key = os.getenv("DASHSCOPE_API_KEY", "").strip()
    if not key:
        print("[FATAL] 未设置 DASHSCOPE_API_KEY")
        sys.exit(2)
    pcm = open("data/tmp/qwen-live-probe/q3_sil.pcm", "rb").read()

    print("问题：上周组会讲了什么？\n")
    print(f"真实数据里的特征词（模型编不出的）：{CANARIES}\n")

    for label, with_tools in [("A. 不给工具", False), ("B. 给工具 + 真实数据", True)]:
        print(f"=== {label} ===")
        r = await run(key, pcm, with_tools)
        print(f"    工具调用 = {r['tool_used']}  err = {r['err']}")
        print(f"    回答 = {r['text'][:350]!r}")
        print(f"    命中特征词 = {r['canary_hits']}  音频 = {r['audio']}B")
        print()

    print("=== 判定 ===")
    print("  A 组命中 0 个 ⇒ 模型没有内部知识，只能靠 RAG")
    print("  B 组命中 ≥2 个 ⇒ 实时 RAG 生效")


if __name__ == "__main__":
    asyncio.run(main())
