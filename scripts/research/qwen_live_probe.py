# -*- coding: utf-8 -*-
"""Qwen-Audio-3.1-Live 接入探测脚本（Phase 0）

目的：**在动任何生产代码之前**，确定三件事
  1. 账号实际能用哪一套事件协议（形态 A / 形态 B，见 docs/research/2026-11-30-*.md §1.3）
  2. 送一段 16k PCM 能否收到 transcript + 24k 音频
  3. 首字延迟与连续可用性

安全：
  - **不打印 API Key**（只打印 sha256 前 8 位指纹与长度）
  - Key 只从环境变量 `DASHSCOPE_API_KEY` 读，不接受命令行参数（避免进 shell history）
  - 本脚本不写任何生产库、不碰 MinIO

用法：
  # 生成测试音频（10 秒中文，或用你自己的 wav）
  python scripts/research/qwen_live_probe.py --make-sample

  # 探测（推荐先跑这一条）
  set DASHSCOPE_API_KEY=sk-xxx   (PowerShell: $env:DASHSCOPE_API_KEY="sk-xxx")
  python scripts/research/qwen_live_probe.py --probe

  # 跑一轮回环并保存回复
  python scripts/research/qwen_live_probe.py --roundtrip sample16k.pcm --out reply.wav

  # 只跑协议 B（旧形态）
  python scripts/research/qwen_live_probe.py --probe --proto b
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import json
import os
import sys
import time
import uuid
import wave
from pathlib import Path

try:
    import websockets
except ImportError:  # pragma: no cover
    print("[FATAL] 需要 websockets（项目 requirements.txt 已有：websockets>=12.0,<16.0）")
    raise SystemExit(2)

# ---------------------------------------------------------------------------
# 两套协议描述（形态 A = 模型页 quickstart，形态 B = Realtime API 文档）
# ---------------------------------------------------------------------------
PROTOS = {
    "a": {
        "name": "形态A (session.*)",
        "url_tpl": "wss://{workspace}.{region}.maas.aliyuncs.com/api-ws/v1/live?model={model}",
        "ev": {
            "update": "session.update",
            "append": "session.input_audio.append",
            "audio_delta": "session.output_audio.delta",
            "text_delta": "session.output_transcript.delta",
            "ready": "session.updated",
            "closed": "session.closed",
            "error": "error",
            "close": "session.close",
        },
        "session_extra": {
            "turn_detection": {"type": "duplex"},
            "delegation": {"type": "client"},
        },
    },
    "b": {
        "name": "形态B (input_audio_buffer.* / response.*)",
        "url_tpl": "wss://maas.qianwenaiapi.com/api-ws/v1/realtime?model={model}",
        # ⚠️ 2026-11-30 实测：这个端点用**新 URL + 旧事件名**（混合形态）
        #   input_audio_buffer.append → unsupported_event
        #   session.input_audio.append → ✅
        "ev": {
            "update": "session.update",
            "append": "session.input_audio.append",
            "audio_delta": "response.audio.delta",
            "text_delta": "response.audio_transcript.delta",
            "ready": "session.updated",
            "closed": "response.done",
            "error": "error",
            "close": "session.close",
        },
        "session_extra": {
            "turn_detection": {"type": "smart_turn_v2"},
            # 2026-11-30 实测：不传会报 "session.delegation must be an object"
            "delegation": {"type": "client"},
        },
    },
}

SR_IN = 16000
SR_OUT = 24000
FRAME_BYTES = 640          # 20ms @ 16k mono int16

# ⚠️ 两个 model 是两回事（2026-11-30 实测确认）：
#   - URL 查询参数 ?model=  → 用**接入名** qwen-audio-3.1-live
#   - session.update 里的 model → 用**前台模型名** qwen-audio-3.1-realtime-flash
# 写错会得到：unknown frontend model: qwen-audio-3.1-live
#   (configured: qwen-audio-3.1-realtime-flash, qwen-audio-4.0-realtime-preview)
URL_MODEL = "qwen-audio-3.1-live"
SESSION_MODEL = "qwen-audio-3.1-realtime-flash"


def _key_fingerprint(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()[:8]


def _get_key() -> str:
    key = os.getenv("DASHSCOPE_API_KEY", "").strip()
    if not key:
        print("[FATAL] 未设置 DASHSCOPE_API_KEY 环境变量")
        raise SystemExit(2)
    print(f"[key] sha256 前8位={_key_fingerprint(key)} len={len(key)}")
    return key


def _build_url(proto: dict, workspace: str, region: str, url_model: str) -> str:
    return proto["url_tpl"].format(workspace=workspace, region=region, model=url_model)


def _pcm_to_wav(pcm: bytes, path: Path, rate: int = SR_OUT) -> None:
    with wave.open(str(path), "wb") as w:
        w.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        w.writeframes(pcm)
    print(f"[ok] 写出 {path} ({len(pcm)} 字节, {len(pcm)/2/rate:.2f}s)")


def _make_sample(path: Path) -> None:
    """生成 10 秒 440Hz+880Hz 测试音（只验证通路，不验证识别质量）"""
    import math

    n = SR_IN * 10
    buf = bytearray()
    for i in range(n):
        t = i / SR_IN
        v = 0.25 * math.sin(2 * math.pi * 440 * t) + 0.15 * math.sin(2 * math.pi * 880 * t)
        s = int(max(-1.0, min(1.0, v)) * 32767)
        buf += s.to_bytes(2, "little", signed=True)
    path.write_bytes(bytes(buf))
    print(f"[ok] 生成测试音 {path} ({len(buf)} 字节 = 10s @16k mono int16)")
    print("     ⚠️ 这是正弦波，只能验证通路，不能验证识别质量")


async def _probe_one(proto_key: str, key: str, workspace: str, region: str,
                     url_model: str, session_model: str) -> dict:
    """只建连 + session.update + 等 ready，不发音频。"""
    proto = PROTOS[proto_key]
    ev = proto["ev"]
    url = _build_url(proto, workspace, region, url_model)
    print(f"\n=== 探测 {proto['name']} ===")
    print(f"    url = {url}")

    result = {"proto": proto_key, "url": url, "connected": False, "ready": False,
              "error": None, "events": []}
    t0 = time.monotonic()
    try:
        async with websockets.connect(
            url,
            additional_headers={"Authorization": f"Bearer {key}"},
            open_timeout=10,
            close_timeout=2,
            max_size=None,
        ) as ws:
            result["connected"] = True
            print(f"    [ok] 建连 {(time.monotonic()-t0)*1000:.0f}ms")

            session = {
                "model": session_model,
                "modalities": ["text", "audio"],
                "instructions": "你是一个测试助手，请简短回答。",
                "input_audio_format": "pcm",
                "output_audio_format": "pcm",
                **proto["session_extra"],
            }
            await ws.send(json.dumps({
                "type": ev["update"], "event_id": uuid.uuid4().hex, "session": session,
            }))

            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=max(0.1, deadline - time.monotonic()))
                except asyncio.TimeoutError:
                    break
                try:
                    msg = json.loads(raw) if isinstance(raw, str) else None
                except Exception:
                    msg = None
                if not msg:
                    continue
                t = msg.get("type", "?")
                result["events"].append(t)
                print(f"    <- {t}")
                if t == ev["ready"]:
                    result["ready"] = True
                    break
                if t == ev["error"]:
                    result["error"] = msg
                    break
            await _graceful_close(ws, ev)
    except Exception as e:  # noqa: BLE001 — 探测脚本，任何异常都是结果
        result["error"] = repr(e)
        print(f"    [fail] {type(e).__name__}: {e}")

    print(f"    结果: connected={result['connected']} ready={result['ready']}")
    return result


async def _graceful_close(ws, ev: dict) -> None:
    try:
        await ws.send(json.dumps({"type": ev["close"], "event_id": uuid.uuid4().hex}))
        await asyncio.sleep(0.3)
    except Exception:
        pass


async def _roundtrip(proto_key: str, key: str, workspace: str, region: str,
                     url_model: str, session_model: str,
                     pcm_path: Path, out_path: Path) -> None:
    proto = PROTOS[proto_key]
    ev = proto["ev"]
    url = _build_url(proto, workspace, region, url_model)
    audio = pcm_path.read_bytes()
    if not audio or len(audio) % 2:
        print("[FATAL] PCM 文件为空或不是 16bit 对齐")
        raise SystemExit(2)
    print(f"\n=== 回环 {proto['name']} ===")
    print(f"    输入 {pcm_path} = {len(audio)/2/SR_IN:.2f}s")

    out_audio = bytearray()
    out_text = []
    first_audio_at = None
    t0 = time.monotonic()

    async with websockets.connect(
        url, additional_headers={"Authorization": f"Bearer {key}"},
        open_timeout=10, close_timeout=2, max_size=None,
    ) as ws:
        await ws.send(json.dumps({
            "type": ev["update"], "event_id": uuid.uuid4().hex,
            "session": {
                "model": session_model, "modalities": ["text", "audio"],
                "instructions": "请用中文简短回答我。",
                "input_audio_format": "pcm", "output_audio_format": "pcm",
                **proto["session_extra"],
            },
        }))

        # 等 ready
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            msg = json.loads(await ws.recv())
            if msg.get("type") == ev["ready"]:
                print("    [ok] session ready")
                break
            if msg.get("type") == ev["error"]:
                print(f"    [fail] {msg}")
                return

        # 推音频（按实时节奏）+ 同时收
        async def push():
            offset = 0
            start = time.monotonic()
            while offset < len(audio):
                target = start + offset / (SR_IN * 2)
                now = time.monotonic()
                if now < target:
                    await asyncio.sleep(min(target - now, 0.02))
                frame = audio[offset:offset + FRAME_BYTES]
                await ws.send(json.dumps({
                    "type": ev["append"], "event_id": uuid.uuid4().hex,
                    "audio": base64.b64encode(frame).decode("ascii"),
                }))
                offset += len(frame)
            print(f"    [ok] 音频推送完毕 {time.monotonic()-start:.2f}s")

        push_task = asyncio.create_task(push())

        recv_deadline = time.monotonic() + len(audio) / (SR_IN * 2) + 20
        while time.monotonic() < recv_deadline:
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=1.0)
            except asyncio.TimeoutError:
                if push_task.done() and out_audio:
                    break
                continue
            msg = json.loads(raw) if isinstance(raw, str) else None
            if not msg:
                continue
            t = msg.get("type", "")
            if t == ev["audio_delta"]:
                if first_audio_at is None:
                    first_audio_at = time.monotonic() - t0
                    print(f"    [ok] 首帧音频 {first_audio_at:.2f}s")
                out_audio += base64.b64decode(msg.get("delta") or msg.get("audio") or "")
            elif t == ev["text_delta"]:
                d = msg.get("delta") or msg.get("text") or ""
                out_text.append(d)
                print(d, end="", flush=True)
            elif t == ev["error"]:
                print(f"\n    [fail] {msg}")
                break
            elif t == ev["closed"]:
                print("\n    [ok] 服务端结束")
                break
        await _graceful_close(ws, ev)

    print()
    text = "".join(out_text).strip()
    print(f"    转写/回复文本: {text or '(空)'}")
    if out_audio:
        _pcm_to_wav(bytes(out_audio), out_path)
    else:
        print("    [warn] 未收到音频")

    report = {
        "proto": proto_key,
        "input_sec": len(audio) / 2 / SR_IN,
        "output_audio_bytes": len(out_audio),
        "text": text,
        "first_audio_latency_sec": round(first_audio_at, 3) if first_audio_at else None,
        "total_sec": round(time.monotonic() - t0, 2),
    }
    print("    报告:", json.dumps(report, ensure_ascii=False))
    return report


def main() -> None:
    ap = argparse.ArgumentParser(description="Qwen-Audio-Live 接入探测")
    ap.add_argument("--make-sample", action="store_true", help="生成 10s 测试 PCM")
    ap.add_argument("--probe", action="store_true", help="只探测建连与协议代次")
    ap.add_argument("--roundtrip", metavar="PCM", help="回环：送 PCM，存回复 wav")
    ap.add_argument("--out", default="reply.wav", help="回复音频输出路径")
    ap.add_argument("--proto", choices=["a", "b", "both"], default="both")
    ap.add_argument("--workspace", default=os.getenv("QWEN_WORKSPACE_ID", ""))
    ap.add_argument("--region", default=os.getenv("QWEN_REGION", "cn-beijing"))
    ap.add_argument("--url-model", default=URL_MODEL, help="URL ?model= 接入名")
    ap.add_argument("--session-model", default=SESSION_MODEL,
                    help="session.update 里的前台模型名")
    args = ap.parse_args()

    if args.make_sample:
        _make_sample(Path("sample16k.pcm"))
        return

    key = _get_key()
    protos = ["a", "b"] if args.proto == "both" else [args.proto]

    if args.probe:
        if "a" in protos and not args.workspace:
            print("[warn] 形态A 需要 --workspace 或 QWEN_WORKSPACE_ID，跳过 A")
            protos = [p for p in protos if p != "a"]
        results = []
        for p in protos:
            results.append(asyncio.run(_probe_one(
                p, key, args.workspace, args.region, args.url_model, args.session_model)))
        print("\n=== 汇总 ===")
        for r in results:
            ok = "✅" if (r["connected"] and r["ready"]) else "❌"
            print(f"  {ok} 形态{r['proto'].upper()}: connected={r['connected']} ready={r['ready']} err={r['error']}")
        if not any(r["connected"] and r["ready"] for r in results):
            print("\n[结论] 两套协议都不通 —— 检查 Key / 地域 / 模型开通状态，暂不要动生产代码")
            raise SystemExit(1)
        print("\n[结论] 至少一套可用，按可用那套进入 Phase 1")

    if args.roundtrip:
        if not Path(args.roundtrip).exists():
            print(f"[FATAL] 找不到 {args.roundtrip}")
            raise SystemExit(2)
        if "a" in protos and not args.workspace:
            protos = [p for p in protos if p != "a"]
        for p in protos:
            asyncio.run(_roundtrip(p, key, args.workspace, args.region,
                                   args.url_model, args.session_model,
                                   Path(args.roundtrip), Path(args.out)))


if __name__ == "__main__":
    main()
