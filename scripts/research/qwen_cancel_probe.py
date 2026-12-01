# -*- coding: utf-8 -*-
"""探测上游「打断」协议 —— 2026-11-30

背景：前端 interrupt() 目前只清本地播放队列，上游仍在继续生成音频，
后续 delta 到达后又会被塞回队列（用户按了打断，两秒后又开始说话）。
必须找到上游真正接受的取消事件。

方法：建连 → 推一段会触发长回复的音频 → 等 output_audio 开始 →
发候选取消事件 → 观察 (a) 是否报错 (b) 之后还有没有 output_audio。

判据不能只看「有没有报错」——Phase 0 踩过：事件名无效时上游可能回
`Invalid client event`，也可能静默接受但什么也不做。**唯一硬判据是
取消后 output_audio 是否真的停止**。

用法（在 app 容器内，密钥走 .key 文件）：
    docker cp scripts/research/qwen_cancel_probe.py microbubble-agent-app-1:/tmp/
    docker exec microbubble-agent-app-1 python /tmp/qwen_cancel_probe.py
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import uuid

import websockets

URL = "wss://maas.qianwenaiapi.com/api-ws/v1/realtime?model=qwen-audio-3.1-live"
SESSION_MODEL = "qwen-audio-3.1-realtime-flash"
PCM_PATH = os.getenv("PCM_PATH", "/tmp/q3_sil.pcm")

# 候选取消事件名（按可能性排序）
CANCEL_CANDIDATES = [
    "session.response.cancel",
    "response.cancel",
    "session.cancel",
    "session.interrupt",
    "session.output_audio.clear",
    "session.response.interrupt",
]


def _key() -> str:
    k = os.getenv("DASHSCOPE_API_KEY", "").strip()
    if not k:
        # 容器里通常有 .key 文件
        for p in ("/tmp/.key", "/app/.key"):
            if os.path.exists(p):
                k = open(p, encoding="utf-8").read().strip()
                break
    if not k:
        print("[FATAL] 未设置 DASHSCOPE_API_KEY")
        sys.exit(2)
    return k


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


async def probe_one(key: str, cancel_ev: str, pcm: bytes) -> dict:
    """建一个新连接，触发回复后发 cancel_ev，观察音频是否停止。"""
    res = {
        "event": cancel_ev,
        "audio_before": 0,
        "audio_after": 0,
        "err": None,
        "cancel_ack": None,
    }
    try:
        ws = await websockets.connect(
            URL,
            additional_headers={"Authorization": f"Bearer {key}"},
            open_timeout=15,
            close_timeout=3,
            max_size=None,
        )
    except Exception as e:  # noqa: BLE001
        res["err"] = f"connect: {type(e).__name__}: {e}"
        return res

    try:
        await ws.send(json.dumps(SESSION))
        # 等 ready
        while True:
            raw = await asyncio.wait_for(ws.recv(), timeout=15)
            m = json.loads(raw)
            if m.get("type") == "session.updated":
                break
            if m.get("type") == "error":
                res["err"] = f"session.update: {m.get('error')}"
                return res

        # 推音频（16k mono int16，每帧 640 字节 = 20ms）
        for i in range(0, len(pcm), 640):
            await ws.send(json.dumps({
                "type": "session.input_audio.append",
                "event_id": uuid.uuid4().hex,
                "audio": __import__("base64").b64encode(pcm[i:i + 640]).decode(),
            }))
        # 尾部静音（上游 VAD 需要）
        silence = b"\x00" * 640
        for _ in range(75):  # 1.5s
            await ws.send(json.dumps({
                "type": "session.input_audio.append",
                "event_id": uuid.uuid4().hex,
                "audio": __import__("base64").b64encode(silence).decode(),
            }))

        # 等音频开始，然后发取消
        sent_cancel = False
        deadline = asyncio.get_running_loop().time() + 60
        while asyncio.get_running_loop().time() < deadline:
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=2.0)
            except asyncio.TimeoutError:
                continue
            m = json.loads(raw)
            outer = m.get("type", "")
            inner_msg = m.get("event") if outer == "session.event" else m
            inner = (inner_msg or {}).get("type", "")

            if inner == "session.output_audio.delta":
                if not sent_cancel:
                    res["audio_before"] += 1
                    # 收到第 5 帧音频后发取消
                    if res["audio_before"] >= 5:
                        await ws.send(json.dumps({
                            "type": cancel_ev,
                            "event_id": uuid.uuid4().hex,
                        }))
                        sent_cancel = True
                        res["cancel_at"] = asyncio.get_running_loop().time()
                else:
                    res["audio_after"] += 1
                    # 取消后 8 帧还有音频 ⇒ 判定无效
                    if res["audio_after"] >= 8:
                        break

            elif inner == "error" or outer == "error":
                err = inner_msg.get("error") or {}
                res["err"] = f"{err.get('code')}: {err.get('message')}"
                if sent_cancel:
                    res["cancel_ack"] = "rejected"
                break

            elif inner == "response.done":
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
    print(f"[in] {PCM_PATH} = {len(pcm) / 32000:.1f}s\n")

    verdicts = []
    for ev in CANCEL_CANDIDATES:
        print(f"--- 试 {ev} ---")
        r = await probe_one(key, ev, pcm)
        before, after = r["audio_before"], r["audio_after"]
        if r["err"]:
            verdict = f"拒绝 ({r['err'][:60]})"
        elif after == 0 and before > 0:
            verdict = "✅ 有效（取消后零音频）"
        elif after >= 8:
            verdict = f"❌ 无效（取消后仍有 {after} 帧音频）"
        else:
            verdict = f"? 部分（取消后 {after} 帧，可能自然结束）"
        print(f"    取消前 {before} 帧 / 取消后 {after} 帧 ⇒ {verdict}\n")
        verdicts.append((ev, verdict))
        await asyncio.sleep(2)  # 避免触发并发配额

    print("=" * 60)
    ok = [e for e, v in verdicts if v.startswith("✅")]
    print(f"可用事件: {ok if ok else '（无）'}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
