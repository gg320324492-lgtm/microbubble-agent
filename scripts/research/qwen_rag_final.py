# -*- coding: utf-8 -*-
"""端到端 RAG 验证：语音提问 → function_call → 本地数据 → session.item.create 回传 → 语音播报

2026-11-30 文档查到（Qwen-Audio-Live delegation client 模式）：
  回传用 **session.item.create**，item.type = "function_call_output"
  不是 conversation.item.create，也不是 function_call_output 独立事件。

判据：模型必须复述只有回传数据里才有的「暗号」，否则不算成功。

用法：
    DASHSCOPE_API_KEY=... python scripts/research/qwen_rag_final.py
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

CANARY = "量子泡沫校准仪"
FAKE_RESULT = {
    "member": "杜同贺",
    "tasks": [
        {"title": f"{CANARY}的日常维护", "status": "进行中", "due": "2026-12-05"},
        {"title": "整理 11 月组会汇报材料", "status": "进行中", "due": "2026-12-08"},
    ],
}


async def run(key: str, pcm: bytes, mode: str = "item_create") -> dict:
    got = {"err": None, "canary": False, "text": [], "audio": 0, "tool": None,
           "acked": False, "evs": []}

    async with websockets.connect(
        URL, additional_headers={"Authorization": f"Bearer {key}"},
        open_timeout=10, close_timeout=3, max_size=None,
    ) as ws:
        await ws.send(json.dumps({
            "type": "session.update", "event_id": uuid.uuid4().hex,
            "session": {
                "model": SESSION_MODEL, "modalities": ["text", "audio"],
                "instructions": ("你是课题组助手小气。用户问任务时必须调用工具，"
                                 "然后严格根据工具返回的数据回答，不要自己编造。"),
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
            got["evs"].append(inner or t)

            if inner == "response.function_call_arguments.done" and not sent:
                cid = ev.get("call_id")
                item_id = ev.get("item_id")
                got["tool"] = {"name": ev.get("name"), "args": ev.get("arguments"),
                               "call_id": cid, "item_id": item_id}
                print(f"  [tool] {ev.get('name')}({ev.get('arguments')})")

                if mode == "item_create":
                    payload = {
                        "type": "session.item.create",
                        "event_id": uuid.uuid4().hex,
                        "item": {
                            "type": "function_call_output",
                            "call_id": cid,
                            "output": json.dumps(FAKE_RESULT, ensure_ascii=False),
                        },
                    }
                else:  # commentary
                    payload = {
                        "type": "session.commentary.append",
                        "event_id": uuid.uuid4().hex,
                        "delegation_id": cid,
                        "text": json.dumps(FAKE_RESULT, ensure_ascii=False),
                    }
                await ws.send(json.dumps(payload))
                sent = True
                print(f"  [out] 已回传（{mode}）")

            elif "appended" in inner or inner == "session.item.created":
                got["acked"] = True
                print(f"  [ack] {inner}")

            if "transcript" in inner and "delta" in inner:
                d = ev.get("delta") or ""
                got["text"].append(d)
                if CANARY in d:
                    got["canary"] = True
            if inner.endswith("audio.delta"):
                got["audio"] += len(base64.b64decode(ev.get("delta") or ""))
            if inner == "response.done":
                print("  [done] response.done")
                break
            if t == "error":
                got["err"] = m.get("error", {}).get("message")
                print(f"  [ERR] {got['err']}")
                break

    got["text"] = "".join(got["text"])
    return got


async def main() -> None:
    key = os.getenv("DASHSCOPE_API_KEY", "").strip()
    if not key:
        print("[FATAL] 未设置 DASHSCOPE_API_KEY")
        sys.exit(2)
    pcm = open("data/tmp/qwen-live-probe/q2_sil.pcm", "rb").read()

    print(f"暗号 = {CANARY}（模型不可能自己编出来）\n")
    for mode in ("item_create", "commentary"):
        print(f"=== 回传方式：{mode} ===")
        r = await run(key, pcm, mode)
        print(f"    tool = {r['tool']}")
        print(f"    ack  = {r['acked']}   err = {r['err']}")
        print(f"    文本 = {r['text'][:250]!r}")
        print(f"    暗号 = {r['canary']}   音频 = {r['audio']}B")
        if r["canary"]:
            print(f"\n✅✅✅ 成功！回传方式 = {mode}")
            print(f"    模型确实用上了回传数据（复述了暗号）")
            return
        if r["err"]:
            print(f"    ❌ {r['err']}")
        elif not r["canary"]:
            print("    ⚠️ 没报错，但模型没用上数据")
        print()

    print("❌ 两种方式都未成功")


if __name__ == "__main__":
    asyncio.run(main())
