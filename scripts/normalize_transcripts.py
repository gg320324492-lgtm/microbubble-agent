"""把 `meetings.transcript` / `transcript_polished` 归一成规范形状（一次性回填）。

为什么
------
这两个 JSON 列没有 schema, 历史写入方各写各的形状（实测 7 种 raw / 4 种 polished）。
2026-12-04 会议 85 事故：polished 条目只有 `text_polished` 键 ⇒ 写死
`seg.get("text")` 的读方读到 111 段空串 ⇒ 重生成纪要毁掉了旧纪要。

代码侧已由 `app/services/meeting_transcript.py` 统一读写（它是唯一形状权威）；
本脚本把**存量数据**也收敛到同一形状，让脚本与前端都不必再为历史变体兜底。

规范形状：`{"speaker": str, "text": str, "start": float|None, "end": float|None}`
（其余键如 `speaker_label` / `cluster_id` / `time_precision` 原样保留）。
历史别名 `text_polished` / `ts` 读出后落到 `text` / `start`，**不再写回**。

用法（容器内）:
    python scripts/normalize_transcripts.py --dry-run     # 只报告，不写库
    python scripts/normalize_transcripts.py --apply       # 备份后写库
"""
import argparse
import asyncio
import sys

sys.path.insert(0, "/app")

# 备份表名自带判据版本（类 20.220：泛名会分不清是哪一次的前态）
BACKUP_TABLE = "meetings_backup_pre_transcript_normalize_20261204"


def _shape(entries):
    if not isinstance(entries, list):
        return "-"
    keys = set()
    for e in entries:
        if isinstance(e, dict):
            keys.update(e.keys())
    return ",".join(sorted(keys)) or "(空)"


def _raw_chars(entries):
    """raw 正文总字数：只认 `text`（与 raw 读取器同序；`text_polished` 是润色副本）。"""
    if not isinstance(entries, list):
        return 0
    return sum(len(e.get("text") or "") for e in entries if isinstance(e, dict))


def _pol_chars(entries):
    """polished 正文总字数：`text_polished` 优先，回退 `text`（与 polished 读取器同序）。"""
    if not isinstance(entries, list):
        return 0
    total = 0
    for e in entries:
        if not isinstance(e, dict):
            continue
        polished = e.get("text_polished")
        total += len(polished if isinstance(polished, str) and polished else (e.get("text") or ""))
    return total


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="备份后写库（默认只 dry-run）")
    args = ap.parse_args()

    from sqlalchemy import select, text
    from app.core.celery_db import create_celery_engine_and_session
    from app.models.meeting import Meeting
    from app.services.meeting_transcript import (
        build_polished_entries,
        normalize_polished_transcript,
        normalize_raw_transcript,
    )

    engine, sf = create_celery_engine_and_session()
    changed = 0
    try:
        async with sf() as db:
            if args.apply:
                await db.execute(text(
                    f"CREATE TABLE IF NOT EXISTS {BACKUP_TABLE} AS SELECT * FROM meetings"
                ))
                await db.commit()
                print(f"备份表: {BACKUP_TABLE}")

            rows = (await db.execute(
                select(Meeting).where(
                    (Meeting.transcript.isnot(None))
                    | (Meeting.transcript_polished.isnot(None))
                ).order_by(Meeting.id)
            )).scalars().all()

            for m in rows:
                raw, pol = m.transcript, m.transcript_polished

                # raw 里带 text_polished 而 polished 列缺失/为空 ⇒ 先把润色正文救到 polished 列，
                # 否则归一时丢掉 text_polished 就是丢内容。
                rescued = False
                if isinstance(raw, list) and not (isinstance(pol, list) and pol):
                    overrides = {
                        i: e["text_polished"]
                        for i, e in enumerate(raw)
                        if isinstance(e, dict)
                        and isinstance(e.get("text_polished"), str)
                        and e["text_polished"]
                    }
                    if overrides:
                        pol = build_polished_entries(raw, overrides)
                        rescued = True

                new_raw = normalize_raw_transcript(raw) if raw is not None else None
                new_pol = normalize_polished_transcript(pol) if pol is not None else None
                raw_changed = new_raw != raw
                pol_changed = new_pol != pol
                if not (raw_changed or pol_changed):
                    continue
                changed += 1

                # 正文总字数：归一前后必须逐场相等（不等就是有损，必须停下来看）
                raw_before, raw_after = _raw_chars(raw), _raw_chars(new_raw)
                pol_before, pol_after = _pol_chars(pol), _pol_chars(new_pol)
                loss = ""
                if raw_before != raw_after or pol_before != pol_after:
                    loss = "  ⚠️ 正文总字数变化"
                print(
                    f"会议 {m.id}: raw [{_shape(raw)}] -> [{_shape(new_raw)}] "
                    f"({raw_before}->{raw_after} 字)"
                    + (f" | polished [{_shape(pol)}] -> [{_shape(new_pol)}] "
                       f"({pol_before}->{pol_after} 字)" if pol_changed else "")
                    + ("  (救回润色正文)" if rescued else "")
                    + loss,
                    flush=True,
                )
                if args.apply:
                    if raw_changed:
                        m.transcript = new_raw
                    if pol_changed:
                        m.transcript_polished = new_pol

            if args.apply:
                await db.commit()
            print(
                f"\n{'已写库' if args.apply else 'dry-run（未写库）'}: "
                f"{changed} 场需要归一 / 共 {len(rows)} 场有转录"
            )
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
