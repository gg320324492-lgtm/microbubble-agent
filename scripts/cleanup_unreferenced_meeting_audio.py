#!/usr/bin/env python
"""删除 ``recordings/`` 下没有任何会议认领的音频对象（2026-12-04）。

背景
----
会议 285 的一次一次性上传在 2026-11-29 07:38:06 被 400 拒绝（时长探测失败），
但对象在此之前已经写进 MinIO；会议随后被删除，对象无人认领
（``recordings/90fd805a61da435e8be637115ac9e357.webm``，16 MB / 998 s）。

**根因已在** ``app/api/v1/meeting_recording.py`` 的 ``upload_audio`` 里修掉
（拒绝时删除刚写入的对象）。本脚本只清理存量。

判定（宁可漏删，不可误删）
--------------------------
* ``recordings/<uuid>.<ext>``（顶层）—— 不被任何 ``meetings.audio_url`` 引用 ⇒ 孤儿
* ``recordings/<数字>/...``          —— 该会议**仍存在** ⇒ 保留
  （可能是 ``should_preserve_chunks`` 故意留下的分片证据）；会议已不存在 ⇒ 孤儿

删除必须显式点名
----------------
``--key`` 可重复，``--apply --confirm`` 才会删；**每个 key 都必须在孤儿集合里**，
否则整批拒绝执行 —— 这样 ``--apply`` 不会顺手删掉将来新增的对象。
删除前把每个对象的元数据（key / size / etag / last_modified）写进
``logs/unreferenced-audio-<时间戳>.json``，作为「删了什么」的唯一记录。

用法（容器内）::

    docker cp scripts/cleanup_unreferenced_meeting_audio.py microbubble-agent-app-1:/tmp/
    docker exec -i microbubble-agent-app-1 python /tmp/cleanup_unreferenced_meeting_audio.py
    docker exec -i microbubble-agent-app-1 python /tmp/cleanup_unreferenced_meeting_audio.py \
        --key recordings/xxx.webm --apply --confirm
"""
import argparse
import asyncio
import json
import logging
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, "/app")

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("cleanup_unreferenced_meeting_audio")

PREFIX = "recordings/"
MEETING_SCOPED = re.compile(r"^recordings/(\d+)/")


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--key", action="append", default=[], help="要删除的对象 key（可重复）")
    ap.add_argument("--apply", action="store_true", help="真删除（默认只扫描）")
    ap.add_argument("--confirm", action="store_true", help="与 --apply 一起用，二次确认")
    ap.add_argument("--log-dir", default="/app/logs", help="删除记录写到哪里")
    args = ap.parse_args()

    from sqlalchemy import select
    from app.core.celery_db import create_celery_engine_and_session
    from app.models.meeting import Meeting
    from app.services.file_service import file_service

    engine, Session = create_celery_engine_and_session()
    try:
        async with Session() as db:
            audio_urls = set((await db.execute(
                select(Meeting.audio_url).where(Meeting.audio_url.isnot(None))
            )).scalars().all())
            meeting_ids = set((await db.execute(select(Meeting.id))).scalars().all())

        client = file_service.client
        bucket = file_service.bucket

        # ---- 扫描（只读）----
        total = 0
        orphans = []
        for obj in client.list_objects(bucket, prefix=PREFIX, recursive=True):
            total += 1
            key = obj.object_name
            if key in audio_urls:
                continue
            scoped = MEETING_SCOPED.match(key)
            if scoped and int(scoped.group(1)) in meeting_ids:
                continue  # 属于仍存在的会议（可能是故意保留的分片）
            orphans.append(key)

        logger.info(
            f"{PREFIX} 下共 {total} 个对象；被会议引用 {len(audio_urls)} 个；"
            f"无主对象 {len(orphans)} 个"
        )
        for key in orphans:
            st = client.stat_object(bucket, key)
            logger.info(
                f"  孤儿: {key}  size={st.size}  etag={st.etag}  last_modified={st.last_modified}"
            )

        if not args.apply:
            logger.info("扫描模式：未删除任何对象（加 --key ... --apply --confirm 执行）")
            return 0
        if not args.confirm:
            logger.error("--apply 必须同时带 --confirm")
            return 2
        if not args.key:
            logger.error("删除必须用 --key 显式点名要删的对象")
            return 2

        # ---- 删除：每个 key 都必须在孤儿集合里 ----
        orphan_set = set(orphans)
        not_orphan = [k for k in args.key if k not in orphan_set]
        if not_orphan:
            logger.error(f"以下 key 不是无主对象（被会议引用，或属于仍存在的会议），整批拒绝: {not_orphan}")
            return 3

        record = {
            # 2026-12-04: 记录先写「计划」，删除后再写「结果」。
            # 原实现把记录命名成 unreferenced-audio-*.json 并在删除**之前**落盘，
            # 于是 2026-12-04 第一次运行失败（delete_objects_async 当时从未生效）时，
            # 留下的文件看起来就是一份「已删除」清单 —— 记录本身在说谎。
            "attempted_at": datetime.now(timezone.utc).isoformat(),
            "outcome": "pending",
            "objects": [],
        }
        for key in args.key:
            st = client.stat_object(bucket, key)
            record["objects"].append({
                "key": key,
                "size": st.size,
                "etag": st.etag,
                "last_modified": str(st.last_modified),
                "deleted": None,
            })
        log_dir = Path(args.log_dir)
        log_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        record_path = log_dir / f"unreferenced-audio-attempt-{stamp}.json"
        record_path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        logger.info(f"删除计划已写入 {record_path}（结果会在删除并回读之后更新）")

        def _finish(outcome: str, still_there: list[str]) -> None:
            for entry in record["objects"]:
                entry["deleted"] = entry["key"] not in still_there
            record["outcome"] = outcome
            record["finished_at"] = datetime.now(timezone.utc).isoformat()
            record_path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")

        try:
            removed = await file_service.delete_objects_async(args.key)
        except Exception as exc:  # noqa: BLE001 — 记录真实原因，不让异常只留在 traceback 里
            logger.error(f"删除调用异常：{type(exc).__name__}: {exc}")
            _finish(f"error: {type(exc).__name__}", list(args.key))
            return 4
        if removed != len(args.key):
            logger.error(f"删除数不符：期望 {len(args.key)}，实际 {removed}")
            _finish("count_mismatch", list(args.key))
            return 4
        # 回读：对象必须真的不存在（类 20.220：不看删除调用的返回值，看副作用）
        still_there = [k for k in args.key if await file_service.object_exists(k)]
        if still_there:
            logger.error(f"删除后回读仍存在: {still_there}")
            _finish("still_present", still_there)
            return 5
        _finish("deleted", [])
        logger.info(f"已删除并回读确认 {len(args.key)} 个对象；记录已更新为 deleted: {record_path}")
        return 0
    finally:
        await engine.dispose()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
