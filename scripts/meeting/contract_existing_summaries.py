#!/usr/bin/env python3
"""把历史会议 summary 收敛到新契约（<=300 字，3-6 句概述）。

默认 dry-run；只有 --apply 才写库。写入前在同事务内建带日期的备份表，
只 UPDATE summary 一列，key_points / decisions 不动；写后回读比对。

DATABASE_URL 必须从环境读取，不接命令行参数，避免口令进入进程列表/日志。
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.meeting_minutes import (  # noqa: E402
    SUMMARY_MAX_CHARS,
    contract_summary,
    summary_contract_violation,
)

try:
    import asyncpg
except ImportError as exc:  # pragma: no cover
    raise SystemExit("需要 asyncpg（容器内已安装）") from exc


BACKUP_TABLE = "meetings_summary_contract_backup_20261218"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ids", help="逗号分隔的 meeting id，例如 322,319")
    parser.add_argument("--all-violations", action="store_true", help="处理所有超过 300 字的会议")
    parser.add_argument("--apply", action="store_true", help="实际写库；默认只 dry-run")
    parser.add_argument("--verbose", action="store_true", help="打印收敛后的完整摘要")
    return parser.parse_args()


def db_url() -> str:
    value = os.environ.get("DATABASE_URL")
    if not value:
        raise SystemExit("DATABASE_URL 未设置（不要在命令行里传口令）")
    # 本仓 .env 常见 SQLAlchemy scheme；asyncpg 只认 postgresql://。
    for prefix in ("postgresql+asyncpg://", "postgres+asyncpg://"):
        if value.startswith(prefix):
            value = "postgresql://" + value[len(prefix):]
            break
    return value


async def run(args: argparse.Namespace) -> None:
    if bool(args.ids) == bool(args.all_violations):
        raise SystemExit("必须且只能指定 --ids 或 --all-violations 之一")

    ids = [int(x) for x in args.ids.split(",") if x.strip()] if args.ids else []
    conn = await asyncpg.connect(db_url())
    try:
        async with conn.transaction():
            if args.apply:
                exists = await conn.fetchval("SELECT to_regclass($1)", f"public.{BACKUP_TABLE}")
                if exists:
                    raise RuntimeError(f"备份表已存在，拒绝覆盖：{BACKUP_TABLE}")

            if args.all_violations:
                rows = await conn.fetch(
                    "SELECT id, summary, key_points, decisions FROM meetings "
                    "WHERE length(coalesce(summary, '')) > $1 ORDER BY id",
                    SUMMARY_MAX_CHARS,
                )
            else:
                rows = await conn.fetch(
                    "SELECT id, summary, key_points, decisions FROM meetings "
                    "WHERE id = ANY($1) ORDER BY id",
                    ids,
                )
            if not rows:
                print("没有需要处理的行")
                return

            plans = []
            for row in rows:
                meeting_id = row["id"]
                old_summary = row["summary"] or ""
                new_summary = contract_summary(old_summary)
                reason = summary_contract_violation(new_summary)
                if reason:
                    raise RuntimeError(f"meeting {meeting_id} 收敛后仍不合规：{reason}")
                plans.append((meeting_id, old_summary, new_summary, row["key_points"], row["decisions"]))
                print(
                    f"meeting={meeting_id} old={len(old_summary)} new={len(new_summary)} "
                    f"key_points={len(row['key_points'] or [])} decisions={len(row['decisions'] or [])}"
                )
                if args.verbose:
                    print(new_summary)

            if not args.apply:
                print("DRY-RUN：未写库；加 --apply 才会备份并更新")
                return

            await conn.execute(
                f"CREATE TABLE public.{BACKUP_TABLE} AS "
                "SELECT id, summary, key_points, decisions, now() AS backed_up_at "
                "FROM meetings WHERE id = ANY($1)",
                [p[0] for p in plans],
            )
            await conn.execute(
                f"ALTER TABLE public.{BACKUP_TABLE} "
                "ADD CONSTRAINT meetings_summary_contract_backup_20261218_pkey PRIMARY KEY (id)"
            )

            for meeting_id, old_summary, new_summary, _, _ in plans:
                result = await conn.execute(
                    "UPDATE meetings SET summary = $1 WHERE id = $2 AND summary = $3",
                    new_summary, meeting_id, old_summary,
                )
                if result != "UPDATE 1":
                    raise RuntimeError(f"meeting {meeting_id} 乐观锁失败，回滚")

            for meeting_id, _, new_summary, old_kp, old_dec in plans:
                got = await conn.fetchrow(
                    "SELECT summary, key_points, decisions FROM meetings WHERE id = $1",
                    meeting_id,
                )
                if not got or got["summary"] != new_summary:
                    raise RuntimeError(f"meeting {meeting_id} 回读 summary 不一致，回滚")
                if got["key_points"] != old_kp or got["decisions"] != old_dec:
                    raise RuntimeError(f"meeting {meeting_id} 回读要点/决议被改动，回滚")

    finally:
        await conn.close()

    if args.apply:
        print(f"APPLIED：已备份到 {BACKUP_TABLE}，仅更新 summary 字段")


def main() -> None:
    asyncio.run(run(parse_args()))


if __name__ == "__main__":
    main()
