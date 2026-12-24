"""会议分析分块并发回归（2026-12-25）。

会议 324 的 4 块分析串行用了 859s；改为并发（上限 MAX_CHUNK_CONCURRENCY）
后总耗时 ≈ 最慢块。本测试锁定：
- 多块确实并发执行（峰值并发 > 1 且不超过上限）
- 结果与错误仍按 chunk 顺序归位（与串行版本输出一致）
"""

import asyncio

import pytest

from app.services.meeting_analysis_service import MeetingAnalysisService


@pytest.mark.asyncio
async def test_chunks_run_concurrently_and_keep_order(monkeypatch):
    svc = MeetingAnalysisService(llm_client=object())
    monkeypatch.setattr(MeetingAnalysisService, "MAX_CHUNK_CHARS", 60)
    monkeypatch.setattr(MeetingAnalysisService, "MAX_CHUNK_CONCURRENCY", 3)

    inflight = 0
    peak = 0
    seen_indices = []

    async def fake_chunk(chunk_text, chunk_index=0, total_chunks=1, roster=""):
        nonlocal inflight, peak
        inflight += 1
        peak = max(peak, inflight)
        seen_indices.append(chunk_index)
        try:
            # 块间耗时错开，验证结果归位不依赖完成顺序
            await asyncio.sleep(0.05 if chunk_index % 2 == 0 else 0.01)
        finally:
            inflight -= 1
        if chunk_index == 1:
            return None, {"error_class": "boom", "message": "chunk 1 failed"}
        return {
            "summary": f"第{chunk_index}块摘要",
            "key_points": [f"k{chunk_index}"],
            "decisions": [],
            "action_items": [],
        }, None

    async def fake_finalize(chunk_results, chunk_errors):
        return {"chunk_results": chunk_results, "chunk_errors": chunk_errors}

    monkeypatch.setattr(svc, "_analyze_chunk_safe", fake_chunk)
    monkeypatch.setattr(svc, "_finalize_analysis_result", fake_finalize)

    text = "\n".join(f"第{i}行讨论实验方案与后续安排" for i in range(20))
    result = await svc.analyze_transcript(text)

    assert peak > 1, "分块分析应并发执行"
    assert peak <= 3, f"并发数超过上限: {peak}"
    assert sorted(seen_indices) == seen_indices, "块应按 chunk_index 分发"
    # 错误块 1 被排除，剩余结果保持原 chunk 顺序（gather 保序）
    total_chunks = len(seen_indices)
    expected_summaries = [f"第{i}块摘要" for i in range(total_chunks) if i != 1]
    assert [r["summary"] for r in result["chunk_results"]] == expected_summaries
    assert result["chunk_errors"] == [
        {"chunk_index": 1, "error_class": "boom", "message": "chunk 1 failed"}
    ]


@pytest.mark.asyncio
async def test_short_text_single_chunk_still_works(monkeypatch):
    svc = MeetingAnalysisService(llm_client=object())
    monkeypatch.setattr(MeetingAnalysisService, "MAX_CHUNK_CHARS", 10000)

    async def fake_chunk(chunk_text, chunk_index=0, total_chunks=1, roster=""):
        return {"summary": "短摘要", "key_points": [], "decisions": [], "action_items": []}, None

    async def fake_finalize(chunk_results, chunk_errors):
        return {"chunk_results": chunk_results, "chunk_errors": chunk_errors}

    monkeypatch.setattr(svc, "_analyze_chunk_safe", fake_chunk)
    monkeypatch.setattr(svc, "_finalize_analysis_result", fake_finalize)

    result = await svc.analyze_transcript("很短的会议转录")
    assert result["chunk_results"][0]["summary"] == "短摘要"
    assert result["chunk_errors"] == []
