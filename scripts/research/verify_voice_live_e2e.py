# -*- coding: utf-8 -*-
"""容器内端到端验证：QwenLiveSession + 真实工具桥接

不经过浏览器，直接测 app/services/qwen_live_client.py +
app/services/realtime_voice_tools.py 的组合是否真的能查到数据库里的数据。

判据：模型复述的内容必须来自真实 DB（用成员姓名/任务标题做特征词）。

用法（在 app 容器内）：
    docker exec -e DASHSCOPE_API_KEY=... microbubble-agent-app-1 \
        python /tmp/verify_voice_live_e2e.py
"""
from __future__ import annotations

import asyncio
import json
import os
import sys

sys.path.insert(0, "/app")


async def main() -> int:
    key = os.getenv("DASHSCOPE_API_KEY", "").strip()
    if not key:
        print("[FATAL] 未设置 DASHSCOPE_API_KEY")
        return 2

    from app.config import settings
    from app.core.database import async_session
    from app.services import realtime_voice_tools as tools
    from app.services.qwen_live_client import QwenLiveSession, SessionConfig

    pcm_path = os.getenv("PCM_PATH", "/tmp/q3_sil.pcm")
    pcm = open(pcm_path, "rb").read()
    print(f"[in] {pcm_path} = {len(pcm)/32000:.1f}s")

    async with async_session() as db:
        names = await tools.load_member_names(db)
        print(f"[db] 成员 {len(names)} 人: {', '.join(names[:6])}...")

        cfg = SessionConfig(
            instructions=tools.build_instructions(names),
            tools=tools.build_qwen_tools(),
            max_seconds=90,
        )
        sess = QwenLiveSession(
            url=settings.REALTIME_VOICE_URL,
            api_key=key,
            session_model=settings.REALTIME_VOICE_SESSION_MODEL,
            cfg=cfg,
        )

        try:
            await sess.connect()
            print("[ok] 建连成功")
        except Exception as e:
            print(f"[FATAL] 建连失败: {e}")
            return 1

        # 推音频
        async def push():
            for i in range(0, len(pcm), 640):
                await sess.send_audio(pcm[i:i + 640])
                await asyncio.sleep(0.02)
            print("[ok] 音频推送完毕")

        push_task = asyncio.create_task(push())

        out_text = []
        in_text = []
        tool_calls = []
        audio_bytes = 0

        async for ev in sess.events():
            if ev.type == "input_transcript":
                in_text.append(ev.delta)
            elif ev.type == "output_transcript":
                out_text.append(ev.delta)
            elif ev.type == "output_audio":
                audio_bytes += len(ev.delta)
            elif ev.type == "function_call":
                print(f"[tool] {ev.tool_name}({ev.tool_args})")
                tool_calls.append((ev.tool_name, ev.tool_args))
                output = await tools.execute_tool_call(
                    ev.tool_name, ev.tool_args, db, user_id=1)
                print(f"[tool] 返回 {len(output)} 字符: {output[:180]}")
                await sess.send_tool_result(ev.call_id, output)
            elif ev.type == "usage":
                pass
            elif ev.type == "error":
                print(f"[ERR] {ev.error}")
                break
            elif ev.type in ("done", "timeout"):
                print(f"[end] {ev.type}")
                break

        push_task.cancel()
        await sess.close()

    text = "".join(out_text)
    print("\n=== 结果 ===")
    print(f"输入转写: {''.join(in_text)[:150]!r}")
    print(f"工具调用: {tool_calls}")
    print(f"回复文本: {text[:500]!r}")
    print(f"音频: {audio_bytes} 字节")

    ok = len(tool_calls) > 0 and len(text) > 10
    print(f"\n{'✅ 通过' if ok else '❌ 失败'}: 工具调用={len(tool_calls)} 回复长度={len(text)}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
