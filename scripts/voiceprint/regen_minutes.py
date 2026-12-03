"""重标发言人后**刷新纪要**, 让 summary/key_points/decisions 与新标签一致。

为什么需要
----------
说话人标签变了, 纪要里的「【某人】」署名就与转录对不上了
(实测: 会议 256 重标后 王天志 1854 → 262 段, 而纪要里大量署名王天志)。

走**生产路径**: `meeting_reprocessing_service.MeetingReprocessingService.execute`
的 `analysis` 阶段 (= `MeetingAnalysisService.analyze_transcript`,
分块分析 + 汇总合并, 支持 3h+ 长会议), 而不是自己另写一套。

⚠️ 2026-12-04: 服务层的 `analysis` 阶段现在会**拒绝**三种情况并保留旧纪要
（转录正文为空 / LLM 失败 / 新纪要实质性退化）。本脚本相应地
**先自查正文、逐场报告错误**，不再「跑完就算」——
2026-12-04 之前它就是靠「跑完」把会议 12/85 的纪要写坏的（根因是
`transcript_polished` 条目只有 `text_polished` 键, 读方读到 111 段空串）。

用法 (容器内):
    python scripts/voiceprint/regen_minutes.py --meetings 250,255,256
    python scripts/voiceprint/regen_minutes.py --meetings 85 --allow-degraded
"""
import argparse
import asyncio
import sys

sys.path.insert(0, "/app")


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--meetings", required=True, help="逗号分隔的会议 id")
    ap.add_argument(
        "--allow-degraded", action="store_true",
        help="接受实质性退化的新纪要（默认拒绝并保留旧纪要）",
    )
    args = ap.parse_args()
    ids = [int(x) for x in args.meetings.split(",") if x.strip()]

    from sqlalchemy import select
    from app.core.celery_db import create_celery_engine_and_session
    from app.models.meeting import Meeting
    from app.services.meeting_reprocessing_service import (
        MeetingReprocessingService, ReprocessRequest,
    )
    from app.services.meeting_transcript import content_chars, display_entries

    engine, Session = create_celery_engine_and_session()
    async with Session() as db:
        svc = MeetingReprocessingService(db)
        for mid in ids:
            m = (await db.execute(select(Meeting).where(Meeting.id == mid))).scalar_one()
            before = {
                "summary_len": len(m.summary or ""),
                "key_points": len(m.key_points or []),
                "decisions": len(m.decisions or []),
            }
            # 先自查：转录有没有正文（stub / 只有说话人标签的转录只会让 LLM 产出
            # 「转录里没有内容」）。服务层也会拒绝，这里提前给出可读的原因。
            entries = display_entries(m)
            chars = content_chars(entries)
            if chars == 0:
                print(f"[vp] 会议 {mid}: 转录 {len(entries)} 段但正文 0 字 —— 跳过, 纪要保持不变", flush=True)
                continue

            req = ReprocessRequest(
                meeting_id=mid, requested_stages=["analysis"],
                trigger="voiceprint_relabel_2026-10-30", force=True,
                allow_degraded=args.allow_degraded,
            )
            res = await svc.execute(req)
            await db.refresh(m)
            after = {
                "summary_len": len(m.summary or ""),
                "key_points": len(m.key_points or []),
                "decisions": len(m.decisions or []),
            }
            if res.errors:
                print(f"[vp] 会议 {mid}: **未写库** —— {res.errors[0]}", flush=True)
                print(f"[vp]   纪要规模 {before} -> {after}（应与 before 相同）", flush=True)
                continue
            print("[vp] 会议 %d: 完成阶段=%s 警告=%s" % (
                mid, res.completed_stages, res.warnings[:1]), flush=True)
            print("[vp]   纪要规模 %s -> %s" % (before, after), flush=True)
    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
