"""会议分析推理档位（reasoning_effort）实测脚本（只读、不写库）。

用途：充值 MiniMax 官方额度后，在当前生产配置直连的官方端点上实测
`reasoning_effort`（如 minimal / low）对分析耗时、JSON 成功率与 token 消耗的影响。
不依赖 Magpie 等本机网关，不改 `.env`，不修改任何会议数据。

用法（在 app 容器内执行）：
    docker exec -e PYTHONPATH=/app -w /app microbubble-agent-app-1 \
        python scripts/meeting/bench_analysis_reasoning.py --meeting-id 324 \
        --efforts minimal low
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
import time
from types import SimpleNamespace
from typing import Any, Dict

import httpx
from sqlalchemy import select

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from app.config import settings  # noqa: E402
from app.core.database import async_session  # noqa: E402
from app.core.llm import LLMClient  # noqa: E402
from app.models.meeting import Meeting  # noqa: E402
from app.services.meeting_analysis_service import MeetingAnalysisService  # noqa: E402
from app.services.meeting_transcript import format_for_prompt  # noqa: E402


class _MeteredOpenAICompat:
    """复用 LLMClient 的请求逻辑（含 reasoning_effort 透传），但记录每次调用的 usage。"""

    def __init__(self, effort: str):
        # 用独立实例避免触碰全局 LLMClient._instance 单例
        client = LLMClient.__new__(LLMClient)
        client.__init__()
        self._inner = client
        self._effort = effort
        self.records: list[dict[str, Any]] = []

    async def complete(self, messages, **kw):
        u_before = len(self.records)
        t0 = time.perf_counter()
        try:
            # reasoning_effort="" 在 LLMClient 里会落到全局配置；这里显式区分 None（跟随全局）与具体档位
            eff = self._effort if self._effort else None
            resp = await self._inner.complete(messages, reasoning_effort=eff, **kw)
            dt = time.perf_counter() - t0
            content = ""
            for block in getattr(resp, "content", []) or []:
                if getattr(block, "text", None):
                    content += block.text
            try:
                json.loads(content)
                json_ok = True
            except Exception:
                json_ok = False
            self.records.append({"sec": round(dt, 1), "json_ok": json_ok, "chars": len(content)})
            return resp
        except Exception as e:
            self.records.append({"sec": round(time.perf_counter() - t0, 1), "error": type(e).__name__})
            raise

    def summary(self) -> Dict[str, Any]:
        ok = sum(1 for r in self.records if r.get("json_ok"))
        errs = [r for r in self.records if "error" in r]
        return {"api_calls": len(self.records), "per_call_json_ok": f"{ok}/{len(self.records)}", "errors": errs}


async def run_one(effort: str, limit: int, text: str, mapping: dict | None) -> Dict[str, Any]:
    llm = _MeteredOpenAICompat(effort)
    svc = MeetingAnalysisService(llm_client=llm)
    svc.MAX_CHUNK_CONCURRENCY = limit
    t0 = time.perf_counter()
    res = await svc.analyze_transcript(text, speaker_mapping=mapping)
    dt = round(time.perf_counter() - t0, 1)
    s = llm.summary()
    return {
        "reasoning_effort": effort or "(default)",
        "limit": limit,
        "total_sec": dt,
        "chunk_success": res.get("success_chunk_count"),
        "chunk_failure": res.get("failure_chunk_count"),
        **s,
        "summary_chars": len(res.get("summary") or ""),
        "key_points": len(res.get("key_points") or []),
        "decisions": len(res.get("decisions") or []),
    }


async def main() -> None:
    ap = argparse.ArgumentParser(description="会议分析 reasoning_effort 实测（只读、不写库）")
    ap.add_argument("--meeting-id", type=int, required=True, help="会议 ID")
    ap.add_argument("--efforts", nargs="*", default=["minimal"], help="要测的档位，如 minimal low")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    for noisy in ("httpx", "httpcore", "sqlalchemy.engine"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    async with async_session() as db:
        m = (await db.execute(select(Meeting).where(Meeting.id == args.meeting_id))).scalar_one_or_none()
        if m is None:
            raise SystemExit(f"会议 {args.meeting_id} 不存在")
        entries = m.transcript_polished or m.transcript
        if isinstance(entries, str):
            entries = json.loads(entries)
        text = format_for_prompt(entries)
        mapping = m.speaker_mapping if isinstance(m.speaker_mapping, dict) else None

    target = settings.LLM_OPENAI_COMPAT_BASE_URL if settings.LLM_BACKEND == "openai_compat" else settings.CLAUDE_BASE_URL
    print(f"MEETING id={args.meeting_id} chars={len(text)} target={target}", flush=True)

    # 基线：当前生产配置（并发 4，不指定 reasoning_effort）
    baseline = await run_one("", 4, text, mapping)
    print("BASELINE " + json.dumps(baseline, ensure_ascii=False), flush=True)

    results = []
    for eff in args.efforts:
        r = await run_one(eff, 4, text, mapping)
        r["speedup_vs_baseline"] = round(baseline["total_sec"] / r["total_sec"], 2) if r["total_sec"] else None
        results.append(r)
        print("CANDIDATE " + json.dumps(r, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    asyncio.run(main())
