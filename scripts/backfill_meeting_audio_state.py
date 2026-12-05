#!/usr/bin/env python
"""把存量会议的音频状态收敛到「单一所有者能产生的形状」（2026-12-04）。

为什么需要
----------
音频六字段（``audio_url`` / ``upload_status`` / ``media_duration_seconds`` /
``audio_duration`` / ``last_chunk_index`` / ``total_chunks``）自 2026-12-04 起只有
一个写入者 ``app/services/meeting_audio.py``。但存量行是历史上多个端点各自写子集
留下的，44 场里有 22 场违反「所有者能产生的形状」：

  A. 没有音频却有媒体时长        —— 质量门会拿它当分母算覆盖率 / drift
     （实测 14 场：13 场 ``orphan_cleaned`` + 会议 85 + 会议 252）
  B. 没有音频但计数不是 -1/0     —— 「无分片」在库里有 -1/NULL 与 -1/0 两种值
  C. 有音频但计数是 -1/NULL      —— ``upload_audio`` 注释里称为「矛盾状态」的组合
     （实测 5 场；272/273 是 staging 整段重传合并后没补计数，已在
      ``merge_chunks_endpoint`` 修掉）

本脚本只做两件事
----------------
1. **选行**：纯 SQL 谓词，表达的是不变量（「没有音频 ⇒ 没有时长」），不是某个具体值；
2. **改行**：调用所有者的函数。它**不直接给任何字段赋值** ——
   ``tests/test_meeting_audio.py::TestSingleOwnerAst`` 会把第二个写入者拦下来，
   所以它不可能写出所有者不认识的形状。

不在范围内、只报告不改的行
--------------------------
* 有音频但 ``upload_status`` 不是 ``completed`` 且计数缺失（语义未知，需人工判断）；
* 计数自相矛盾的行（``last_chunk_index >= total_chunks``，实测会议 265 = 5085/51）——
  它是另一类问题，不能用「整段 1 块」去掩盖。

可重放 / 幂等
-------------
* 默认 dry-run，``--write`` 才写。
* 写前在**同一事务**里建带日期的备份表；备份表已存在而仍有行要改 ⇒ 拒绝执行
  （不覆盖上一次的前态）。DDL 在 PostgreSQL 里是事务性的，回滚时备份表一起消失。
* 写后**回读**：三类违反必须归零，否则以非零码退出（fail-loud，类 20.220）。

用法（容器内）::

    docker cp scripts/backfill_meeting_audio_state.py microbubble-agent-app-1:/tmp/
    docker exec -i microbubble-agent-app-1 python /tmp/backfill_meeting_audio_state.py
    docker exec -i microbubble-agent-app-1 python /tmp/backfill_meeting_audio_state.py --write
"""
import argparse
import asyncio
import logging
import sys

sys.path.insert(0, "/app")

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("backfill_meeting_audio_state")

BACKUP_TABLE = "meetings_backup_pre_audio_state_20261204"

NO_AUDIO = "audio_url IS NULL"
# 谓词描述的是不变量；改这些常量时必须同时改 apply 逻辑与文档。
VIOLATIONS = {
    "A_no_audio_with_duration": (
        NO_AUDIO + " AND (media_duration_seconds IS NOT NULL OR audio_duration IS NOT NULL)"
    ),
    "B_no_audio_but_counters_not_cleared": (
        NO_AUDIO
        + " AND (last_chunk_index IS NULL OR last_chunk_index < 0)"
        + " AND (total_chunks IS NULL OR total_chunks <> 0)"
    ),
    "C_audio_but_counters_missing": (
        "audio_url IS NOT NULL AND upload_status = 'completed'"
        " AND (last_chunk_index IS NULL OR last_chunk_index < 0 OR total_chunks IS NULL)"
    ),
}

# 所有者认识的 upload_status 词汇表（meeting_audio.py 的全部 mark_* 函数）。
KNOWN_UPLOAD_STATUS = {
    "pending", "uploading", "completed", "failed",
    "never_uploaded", "orphan_cleaned", "cancelled",
}


def plan_fix(audio_url, upload_status):
    """纯函数：这一行该由所有者的哪个函数来改；``None`` = 不在本次范围内。

    「没有音频」时按 ``upload_status`` 选那个状态自己的写入函数 —— 不能一律
    ``clear_audio_state``，因为它会把 ``failed`` / ``cancelled`` 这些**失败信号**
    抹成 ``pending``。
    """
    if audio_url:
        # 计数缺失只在 upload_status='completed' 时按「整段 1 块」收敛。
        # 谓词 C 已经限定了 completed，这里再校验一次：纯函数不假设调用方
        # 的选行一定正确 —— 有音频但状态不是 completed 的行语义未知
        # （failed / uploading / never_uploaded），一律不碰。
        if upload_status != "completed":
            return None
        return "mark_oneshot_uploaded"
    return {
        "orphan_cleaned": "mark_orphan_cleaned",
        "never_uploaded": "mark_never_uploaded",
        "cancelled": "mark_cancelled",
        "pending": "clear_audio_state",
    }.get(upload_status)


def _shape(m):
    return (
        f"audio_url={m.audio_url!r} upload_status={m.upload_status!r} "
        f"media={m.media_duration_seconds!r} audio={m.audio_duration!r} "
        f"idx={m.last_chunk_index!r} total={m.total_chunks!r}"
    )


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--write", action="store_true", help="真写库（默认只报告）")
    args = ap.parse_args()

    from sqlalchemy import select, text
    from app.core.celery_db import create_celery_engine_and_session
    from app.models.meeting import Meeting
    from app.services import meeting_audio as owner

    engine, Session = create_celery_engine_and_session()
    try:
        async with Session() as db:
            # ---- 1) 普查（只读）----
            ids = set()
            for name, where in VIOLATIONS.items():
                rows = (await db.execute(
                    select(Meeting).where(text(where)).order_by(Meeting.id)
                )).scalars().all()
                logger.info(f"{name}: {len(rows)} 场 -> {[m.id for m in rows]}")
                ids.update(m.id for m in rows)

            unknown = (await db.execute(
                select(Meeting.upload_status).distinct()
            )).scalars().all()
            bad_vocab = sorted(set(unknown) - KNOWN_UPLOAD_STATUS - {None})
            if bad_vocab:
                logger.warning(f"upload_status 出现所有者不认识的取值（只报告，不改）: {bad_vocab}")

            inconsistent = (await db.execute(
                select(Meeting.id, Meeting.last_chunk_index, Meeting.total_chunks)
                .where(Meeting.audio_url.isnot(None),
                       Meeting.last_chunk_index.isnot(None),
                       Meeting.total_chunks.isnot(None),
                       Meeting.last_chunk_index >= Meeting.total_chunks)
                .order_by(Meeting.id)
            )).all()
            if inconsistent:
                logger.warning(
                    "计数自相矛盾（last_chunk_index >= total_chunks），不在本次范围、只报告: "
                    + ", ".join(f"{i}(idx={idx}/total={t})" for i, idx, t in inconsistent)
                )

            if not ids:
                logger.info("没有违反不变量的行 —— 无需回填")
                return 0

            rows = (await db.execute(
                select(Meeting).where(Meeting.id.in_(sorted(ids))).order_by(Meeting.id)
            )).scalars().all()

            to_fix, unhandled = [], []
            for m in rows:
                action = plan_fix(m.audio_url, m.upload_status)
                (to_fix if action else unhandled).append((m, action))

            for m, action in unhandled:
                logger.warning(f"未处理（不在本次范围，需人工判断）: 会议 {m.id}  {_shape(m)}")

            if not to_fix:
                logger.info("选中的行都不在本次可改范围 —— 不写库")
                await db.rollback()
                return 0

            before = {m.id: _shape(m) for m, _ in to_fix}

            def apply_all():
                for m, action in to_fix:
                    getattr(owner, action)(m)

            if not args.write:
                # ---- 2) 试改 + 报告（会话内改 ORM 对象，随后整体回滚）----
                apply_all()
                logger.info(f"将修改 {len(to_fix)} 场；逐场前后对照：")
                for m, action in to_fix:
                    logger.info(f"  会议 {m.id} via {action}\n      前: {before[m.id]}\n      后: {_shape(m)}")
                await db.rollback()
                logger.info("dry-run：未写库（加 --write 执行）")
                return 0

            # ---- 3) 备份 + 写（同一个事务：要么备份与改动一起生效，要么都不生效）----
            # 顺序纪律：**先建备份表，再改 ORM 对象**。反过来写的话，
            # SQLAlchemy 的 autoflush 会在执行 CREATE TABLE ... AS SELECT 之前
            # 把待定改动刷进 meetings ⇒ 备份表里存的是「改后」的行，备份等于没有。
            exists = (await db.execute(
                text("SELECT to_regclass(:t) IS NOT NULL"), {"t": f"public.{BACKUP_TABLE}"}
            )).scalar()
            if exists:
                logger.error(
                    f"备份表 {BACKUP_TABLE} 已存在而仍有 {len(to_fix)} 场要改 —— "
                    "拒绝执行：不能覆盖上一次的前态。请先人工确认该表内容。"
                )
                await db.rollback()
                return 2
            params = {f"id{i}": m.id for i, (m, _) in enumerate(to_fix)}
            placeholders = ", ".join(f":{k}" for k in params)
            await db.execute(
                text(f'CREATE TABLE "{BACKUP_TABLE}" AS SELECT * FROM meetings WHERE id IN ({placeholders})'),
                params,
            )
            apply_all()
            logger.info(f"已建备份表 {BACKUP_TABLE}（{len(to_fix)} 行，变更前快照）；逐场对照：")
            for m, action in to_fix:
                logger.info(f"  会议 {m.id} via {action}\n      前: {before[m.id]}\n      后: {_shape(m)}")
            await db.commit()

            # ---- 4) 回读验证：不看退出码，看库里的状态 ----
            remaining = {}
            for name, where in VIOLATIONS.items():
                remaining[name] = (await db.execute(
                    select(Meeting.id).where(text(where)).order_by(Meeting.id)
                )).scalars().all()
            still_bad = {k: v for k, v in remaining.items() if v}
            if still_bad:
                logger.error(f"写后回读仍有违反: {still_bad}")
                return 3
            logger.info("写后回读：三类违反全部归零")
            return 0
    finally:
        await engine.dispose()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
