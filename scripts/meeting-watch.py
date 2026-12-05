"""实时盯会议链路: 自动发现最新会议, 每分钟输出关键状态与异常.

在 app 容器内运行 (有 asyncpg + app.config), 通过 stdout 输出, docker logs 可看。
"""
import asyncio
import json
import logging
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, "/app")

from app.config import settings
import asyncpg

POLL_SEC = int(os.getenv("MEETING_WATCH_POLL_SEC", "20"))
HOST_LOG = "/app/logs/meeting-watch-live.log"
SPECIFIC_MEETING_ID = os.getenv("MEETING_WATCH_MEETING_ID", "").strip()
BASELINE_ID = int(os.getenv("MEETING_WATCH_BASELINE_ID", "0") or 0)
WATCH_IDS = [int(x) for x in os.getenv("MEETING_WATCH_IDS", "").split(",") if x.strip().isdigit()]

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger("meeting-watch")
file_handler = logging.FileHandler(HOST_LOG, encoding="utf-8")
file_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
log.addHandler(file_handler)


async def main():
    log.info("meeting-watch started poll_sec=%s meeting_id=%s baseline=%s", POLL_SEC,
             SPECIFIC_MEETING_ID or "next", BASELINE_ID)
    last_sig = None
    dsn = settings.DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://")
    conn = await asyncpg.connect(dsn=dsn)
    try:
        while True:
            try:
                row = None
                if WATCH_IDS:
                    rows = []
                    for wid in WATCH_IDS:
                        r = await conn.fetchrow(
                            """select id,title,status,upload_status,quality_status,
                                      error_reason,last_chunk_index,total_chunks,
                                      media_duration_seconds,updated_at
                               from meetings where id=$1""", wid)
                        if r:
                            rows.append(r)
                    if rows:
                        stages_rows = []
                        for r in rows:
                            stages_rows.extend(await conn.fetch(
                                """select s.stage, s.status, s.error_message
                                   from meeting_processing_runs r
                                   join meeting_processing_stages s on s.run_id=r.id
                                   where r.meeting_id=$1 order by s.id""", r["id"]))
                        for r in rows:
                            counts = await conn.fetchrow(
                                """select
                                    (select count(*) from meeting_chunks where meeting_id=$1) chunks,
                                    (select length(summary) from meetings where id=$1) summary_chars,
                                    (select cardinality(key_points) from meetings where id=$1) keypoints""", r["id"])
                            stage_summary = ",".join(f"{s['stage']}:{s['status']}" for s in stages_rows if True)
                            sig = (
                                f"watch-{r['id']}", r["status"], r["upload_status"], r["quality_status"],
                                r["error_reason"], r["last_chunk_index"], r["total_chunks"],
                                stage_summary,
                                counts["chunks"] if counts else None,
                                counts["summary_chars"] if counts else None,
                                counts["keypoints"] if counts else None,
                            )
                            if sig != last_sig:
                                log.info(
                                    "MEETING %s | %s | status=%s upload=%s quality=%s "
                                    "chunks=%s/%s rag_chunks=%s summary=%s kp=%s error=%s updated=%s",
                                    r["id"], r["title"], r["status"], r["upload_status"],
                                    r["quality_status"] or "-", r["last_chunk_index"], r["total_chunks"],
                                    counts["chunks"] if counts else 0,
                                    counts["summary_chars"] if counts else 0,
                                    counts["keypoints"] if counts else 0,
                                    r["error_reason"] or "-", r["updated_at"])
                                last_sig = sig
                        await asyncio.sleep(POLL_SEC)
                        continue
                if SPECIFIC_MEETING_ID:
                    row = await conn.fetchrow(
                        """select id,title,status,upload_status,quality_status,
                                  error_reason,last_chunk_index,total_chunks,
                                  media_duration_seconds,updated_at
                           from meetings where id=$1""", int(SPECIFIC_MEETING_ID))
                elif BASELINE_ID:
                    row = await conn.fetchrow(
                        """select id,title,status,upload_status,quality_status,
                                  error_reason,last_chunk_index,total_chunks,
                                  media_duration_seconds,updated_at
                           from meetings where id>$1 order by id asc limit 1""", BASELINE_ID)
                else:
                    row = await conn.fetchrow(
                        """select id,title,status,upload_status,quality_status,
                                  error_reason,last_chunk_index,total_chunks,
                                  media_duration_seconds,updated_at
                           from meetings order by id desc limit 1""")
                if not row:
                    log.warning("no meeting row found")
                    await asyncio.sleep(POLL_SEC)
                    continue
                mid = row["id"]
                stages = await conn.fetch(
                    """select s.stage, s.status, s.error_message
                       from meeting_processing_runs r
                       join meeting_processing_stages s on s.run_id=r.id
                       where r.meeting_id=$1 order by s.id""", mid)
                counts = await conn.fetchrow(
                    """select
                        (select count(*) from meeting_chunks where meeting_id=$1) chunks,
                        (select length(summary) from meetings where id=$1) summary_chars,
                        (select cardinality(key_points) from meetings where id=$1) keypoints""", mid)
                stage_summary = ",".join(f"{s['stage']}:{s['status']}" for s in stages)
                sig = (
                    row["status"], row["upload_status"], row["quality_status"],
                    row["error_reason"], row["last_chunk_index"], row["total_chunks"],
                    stage_summary,
                    counts["chunks"] if counts else None,
                    counts["summary_chars"] if counts else None,
                    counts["keypoints"] if counts else None,
                )
                if sig != last_sig:
                    log.info(
                        "MEETING %s | %s | status=%s upload=%s quality=%s "
                        "chunks=%s/%s stages=[%s] rag_chunks=%s summary=%s kp=%s "
                        "error=%s updated=%s",
                        mid, row["title"], row["status"], row["upload_status"],
                        row["quality_status"] or "-",
                        row["last_chunk_index"], row["total_chunks"], stage_summary,
                        counts["chunks"] if counts else 0,
                        counts["summary_chars"] if counts else 0,
                        counts["keypoints"] if counts else 0,
                        row["error_reason"] or "-", row["updated_at"])
                    for s in stages:
                        if s["status"] == "failed" or s["error_message"]:
                            log.error("STAGE_FAIL %s: %s", s["stage"], s["error_message"])
                    if row["error_reason"]:
                        log.error("MEETING_ERROR %s", row["error_reason"])
                    if row["status"] in ("completed", "error"):
                        log.warning("TERMINAL %s %s", row["status"], row["quality_status"] or "-")
                        if not SPECIFIC_MEETING_ID:
                            log.info("watcher exiting after terminal meeting %s", mid)
                            return
                    last_sig = sig
                await asyncio.sleep(POLL_SEC)
            except Exception as exc:
                log.exception("poll failed: %s", exc)
                await asyncio.sleep(POLL_SEC)
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(main())
