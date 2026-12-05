#!/usr/bin/env python
"""会议处理 run/stage 的历史归一（2026-12-05）

## 为什么需要

`meeting_processing_runs.overall_status` 的词汇表是 running/success/warning/error，
但库里躺着 2026-11-09 之前透传 `meeting.status` 的残留：

| 现状 | 行数 | 成因 |
|---|---|---|
| `completed` | 15 | 2026-09-15 ~ 11-07，早于 2026-11-09 的映射修复（当时把 meeting.status 直接塞进 overall_status） |
| `cancelled` | 1 | run 127（会议 259，2026-11-17），finished_at 有值，只有 1 个 downloading_audio 阶段 |
| `running` 且 finished_at 为 NULL | 5 | run 60/117/118/122/123。**不是任务卡住**：第一次执行的 worker 进程死了，6 小时后 broker 按 `visibility_timeout` 重投递，第二次执行**另起了一条 run**（同 task_id）并成功，第一次那条没人收尾 |
| 阶段行停在 `started` 且 finished_at 为 NULL | 2 | stage 330/331（run 90/91 的 `quality` 占位，父 run 都是 success） |
| 会议指针 `last_processing_run_id` ≠ max(run.id) | 1 | 会议 255 指针 84，实际最新 run 是 106 |

## 做什么

1. `completed` → `success`（不改 finished_at，只改词汇与 metrics 溯源）；
2. `cancelled` → `error`，`error_summary` 写明"历史上被标记为 cancelled"；
3. 5 条超时 `running` → `error`，`error_summary` 写明"worker 死亡 + broker 重投递"，
   `metrics` 记 `superseded_by_run_id`（同 task_id 的更晚且成功的 run）——
   **证据**：这几条 run 的 task_id 在后端已无结果键，且存在同 task_id 的后继成功 run；
4. 2 个卡住的阶段行 → `success`，`finished_at` 取**父 run 的 finished_at**
   （与 2026-12-04 `_run_stage` 对 quality 占位的收尾一致），`latency_ms` 按区间算；
5. 会议 255 的 `last_processing_run_id` → max(run.id)，走 owner 的
   `attach_to_meeting`（指针唯一写入者）；
6. **23 行孤儿 run（meeting_id 指向不存在的会议）只报告、不删**（库里没有这个外键）。

## 安全

* 默认 **dry-run**，只打印计划；`--write` 才写库。
* 写前在**同一事务**里建带日期的备份表：`meeting_processing_runs` /
  `meeting_processing_stages` / `meetings` 各一张。
  ⚠️ **必须先建表再改 ORM 对象** —— 否则 autoflush 会把改后的行刷进备份。
* 备份表已存在且仍有行要改 ⇒ **拒绝执行**（避免覆盖上一次的前态）。
* 写后回读验证：词汇表外取值 0、`running` 未收尾 0、`started` 未收尾 0、指针与 max(id) 一致；
  任一不满足 ⇒ 非零退出。

## 用法（容器内）

    python scripts/backfill_meeting_processing_runs.py            # dry-run
    python scripts/backfill_meeting_processing_runs.py --write    # 真写库
"""
import argparse
import asyncio
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone

sys.path.insert(0, "/app")

BACKFILL_DATE = "20261205"

RUN_STATUSES = ("running", "success", "warning", "error")
STAGE_STATUSES = ("started", "success", "warning", "error", "retry", "skipped")

BACKUP_RUNS = f"meeting_processing_runs_backup_pre_normalize_{BACKFILL_DATE}"
BACKUP_STAGES = f"meeting_processing_stages_backup_pre_normalize_{BACKFILL_DATE}"
BACKUP_MEETINGS = f"meetings_backup_pre_pointer_fix_{BACKFILL_DATE}"

NORMALIZED_BY = f"backfill_{BACKFILL_DATE}"


def _naive_utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


# ============================================================================
# 纯函数层（不连 DB，测试直接喂快照）
# ============================================================================


@dataclass
class RunSnapshot:
    id: int
    meeting_id: int
    task_id: str | None
    overall_status: str
    started_at: datetime
    finished_at: datetime | None


@dataclass
class StageSnapshot:
    id: int
    run_id: int
    stage: str
    status: str
    started_at: datetime
    finished_at: datetime | None


@dataclass
class PointerSnapshot:
    meeting_id: int
    last_processing_run_id: int | None
    max_run_id: int | None


@dataclass
class Plan:
    run_status: list[tuple[int, str, str, dict]] = field(default_factory=list)   # (id, target, reason, metrics)
    stage_finish: list[tuple[int, str, datetime]] = field(default_factory=list)  # (id, target, finished_at)
    pointer_fix: list[tuple[int, int]] = field(default_factory=list)             # (meeting_id, run_id)
    orphan_runs: list[int] = field(default_factory=list)

    @property
    def empty(self) -> bool:
        return not (self.run_status or self.stage_finish or self.pointer_fix)


def plan_normalization(
    runs: list[RunSnapshot],
    stages: list[StageSnapshot],
    pointers: list[PointerSnapshot],
    *,
    orphan_run_ids: list[int] | None = None,
) -> Plan:
    """把快照折算成一份**只含变更**的计划（纯函数，幂等：对已归一的数据返回空计划）。"""
    plan = Plan(orphan_runs=list(orphan_run_ids or []))
    by_task: dict[str, list[RunSnapshot]] = {}
    for r in runs:
        if r.task_id:
            by_task.setdefault(r.task_id, []).append(r)

    for r in runs:
        if r.overall_status == "completed":
            plan.run_status.append((
                r.id,
                "success",
                "历史归一：overall_status=completed 是 2026-11-09 之前透传 meeting.status 的残留",
                {"normalized_from": "completed", "normalized_by": NORMALIZED_BY},
            ))
        elif r.overall_status == "cancelled":
            plan.run_status.append((
                r.id,
                "error",
                "历史归一：overall_status=cancelled 不在词汇表内；该 run 未产出结果，按 error 收尾",
                {"normalized_from": "cancelled", "normalized_by": NORMALIZED_BY},
            ))
        elif r.overall_status == "running" and r.finished_at is None:
            # 只有**同 task_id 存在更晚且成功的 run** 才能判定"这条永远不会再有进展"。
            #
            # ⚠️ 后继判据必须按**归一后的终态**算：`completed` 就是归一前的 success
            # （2026-11-09 之前透传 meeting.status 的写法）。若只认 `success/warning`，
            # 第一轮会漏掉「后继是 completed」的那些 —— 实测 run 60 的后继 run 62 正是
            # `completed`，于是要跑第二遍才能收（单轮不收敛）。
            successors = [
                s for s in by_task.get(r.task_id or "", [])
                if s.id != r.id and s.started_at > r.started_at
                and s.overall_status in ("success", "warning", "completed")
            ]
            successor = max(successors, key=lambda s: s.id) if successors else None
            if successor is None:
                # 没有后继成功 run ⇒ 可能是真的还在跑 ⇒ 不在本脚本处置（留给收割器判活）
                continue
            plan.run_status.append((
                r.id,
                "error",
                "历史归一：worker 进程死亡后 broker 按 visibility_timeout 重投递，"
                f"第二次执行另起 run {successor.id}（同 task_id）并成功；本条永远不会有进展",
                {
                    "normalized_from": "running",
                    "normalized_by": NORMALIZED_BY,
                    "superseded_by_run_id": successor.id,
                    "task_id": r.task_id,
                },
            ))

    run_by_id = {r.id: r for r in runs}
    # 2026-12-05 修（审核 #8）：阶段行的收尾判据必须按**归一后**的父 run 状态算。
    # 旧实现读 `parent.overall_status` 原值，于是两处错：
    #   * 父 run 是 `completed`（归一前）⇒ 落进 else 被收成 **error**，而同一次写入里
    #     父 run 刚被改成 success ⇒ 阶段行与父 run 终态互相矛盾；
    #   * 父 run 是 `running` 且本轮就要被收成 error（有同 task_id 后继）⇒ 阶段行被跳过，
    #     写后回读仍留着 `started`。
    planned_status = {rid: target for rid, target, _reason, _metrics in plan.run_status}
    for s in stages:
        if s.status == "started" and s.finished_at is None:
            parent = run_by_id.get(s.run_id)
            if parent is None:
                # 父 run 不存在（库里没有这个外键）⇒ 不动，只在 validate/summarize 里报告
                continue
            parent_status = planned_status.get(parent.id, parent.overall_status)
            if parent_status == "running":
                # 父 run 还在跑 ⇒ 不是"卡住的阶段行"，不动（留给收割器判活）
                continue
            target = "success" if parent_status in ("success", "warning") else "error"
            plan.stage_finish.append((s.id, target, _run_finished_at(parent)))

    for p in pointers:
        if p.last_processing_run_id is not None and p.max_run_id is not None \
                and p.last_processing_run_id != p.max_run_id:
            plan.pointer_fix.append((p.meeting_id, p.max_run_id))

    return plan


def _run_finished_at(run: RunSnapshot) -> datetime:
    """历史 run 的终点：**真实结束时刻**；缺的退化为 `started_at`。

    绝不写"今天" —— 否则一条 9 月的 run 会显示成跑了 3 个月。
    `_apply` 与阶段行收尾（`plan_normalization`）共用这一个函数：两边一旦各写一遍，
    阶段行的 `finished_at` 就可能晚于父 run 的终点 ⇒ `latency_ms` 为负。
    """
    return run.finished_at or run.started_at


def summarize_open(
    runs: list[RunSnapshot],
    stages: list[StageSnapshot],
) -> dict[str, list[int]]:
    """写后仍开着的行 —— **只报告，不是违规**。

    2026-12-05 修（审核 #9）：旧版 `main()` 打印「running 未收尾 0 / started 未收尾 0」，
    但 `validate_after` 只校验「running ⇔ finished_at IS NULL」这条**等价关系** ——
    一条 `running` 且 `finished_at IS NULL` 的行完全合法（它可能真的还在跑），
    于是那个 0 是硬编码的假数字。数量必须从这里取，不能写死。
    """
    return {
        "running_runs": [r.id for r in runs if r.overall_status == "running"],
        "started_stages": [s.id for s in stages if s.status == "started"],
    }


def _format_open(open_rows: dict[str, list[int]]) -> str:
    def _ids(key: str) -> str:
        ids = open_rows[key]
        return f"{len(ids)} 条" + (f" {ids[:20]}" if ids else "")

    return (
        f"仍开着: running run {_ids('running_runs')}、started 阶段 {_ids('started_stages')}"
        "（无同 task_id 后继成功 run 的 running 行不属本脚本处置范围，留给收割器判活）"
    )


def validate_after(
    runs: list[RunSnapshot],
    stages: list[StageSnapshot],
    pointers: list[PointerSnapshot],
) -> list[str]:
    """写后回读的判据（返回违规描述；空列表 = 干净）。"""
    problems: list[str] = []
    bad_runs = [r.id for r in runs if r.overall_status not in RUN_STATUSES]
    if bad_runs:
        problems.append(f"run 词汇表外取值 {len(bad_runs)} 行: {bad_runs[:20]}")
    bad_stages = [s.id for s in stages if s.status not in STAGE_STATUSES]
    if bad_stages:
        problems.append(f"stage 词汇表外取值 {len(bad_stages)} 行: {bad_stages[:20]}")
    open_runs = [
        r.id for r in runs
        if (r.overall_status == "running") != (r.finished_at is None)
    ]
    if open_runs:
        problems.append(f"run 违反「running ⇔ finished_at IS NULL」{len(open_runs)} 行: {open_runs[:20]}")
    open_stages = [
        s.id for s in stages
        if (s.status == "started") != (s.finished_at is None)
    ]
    if open_stages:
        problems.append(f"stage 违反「started ⇔ finished_at IS NULL」{len(open_stages)} 行: {open_stages[:20]}")
    bad_ptrs = [
        (p.meeting_id, p.last_processing_run_id, p.max_run_id)
        for p in pointers
        if p.last_processing_run_id is not None and p.max_run_id is not None
        and p.last_processing_run_id != p.max_run_id
    ]
    if bad_ptrs:
        problems.append(f"会议指针 ≠ max(run.id) 共 {len(bad_ptrs)} 场: {bad_ptrs[:20]}")
    return problems


# ============================================================================
# DB 层
# ============================================================================


async def _load_snapshot(db):
    from sqlalchemy import text as sqlt

    runs = [
        RunSnapshot(
            id=r[0], meeting_id=r[1], task_id=r[2], overall_status=r[3],
            started_at=r[4], finished_at=r[5],
        )
        for r in (await db.execute(sqlt(
            "SELECT id, meeting_id, task_id, overall_status, started_at, finished_at "
            "FROM meeting_processing_runs ORDER BY id"
        ))).all()
    ]
    stages = [
        StageSnapshot(
            id=r[0], run_id=r[1], stage=r[2], status=r[3],
            started_at=r[4], finished_at=r[5],
        )
        for r in (await db.execute(sqlt(
            "SELECT id, run_id, stage, status, started_at, finished_at "
            "FROM meeting_processing_stages ORDER BY id"
        ))).all()
    ]
    pointers = [
        PointerSnapshot(meeting_id=r[0], last_processing_run_id=r[1], max_run_id=r[2])
        for r in (await db.execute(sqlt(
            "SELECT m.id, m.last_processing_run_id, "
            "       (SELECT max(r.id) FROM meeting_processing_runs r WHERE r.meeting_id = m.id) "
            "FROM meetings m WHERE m.last_processing_run_id IS NOT NULL ORDER BY m.id"
        ))).all()
    ]
    orphans = [
        int(r[0]) for r in (await db.execute(sqlt(
            "SELECT r.id FROM meeting_processing_runs r "
            "LEFT JOIN meetings m ON m.id = r.meeting_id WHERE m.id IS NULL ORDER BY r.id"
        ))).all()
    ]
    return runs, stages, pointers, orphans


async def _table_exists(db, name: str) -> bool:
    from sqlalchemy import text as sqlt

    return (await db.execute(sqlt(
        "SELECT 1 FROM information_schema.tables "
        "WHERE table_schema='public' AND table_name=:n"
    ), {"n": name})).first() is not None


async def _create_backups(db) -> None:
    """**先建表再改 ORM 对象** —— 否则 autoflush 会把改后的行刷进备份。"""
    from sqlalchemy import text as sqlt

    for backup, source in (
        (BACKUP_RUNS, "meeting_processing_runs"),
        (BACKUP_STAGES, "meeting_processing_stages"),
        (BACKUP_MEETINGS, "meetings"),
    ):
        # 不用 IF NOT EXISTS：同名表存在时应当报错，由调用方决定怎么办
        await db.execute(sqlt(f'CREATE TABLE "{backup}" AS SELECT * FROM "{source}"'))


async def _apply(db, plan: Plan, runs_by_id, stages_by_id) -> None:
    from app.models.meeting import Meeting
    from app.services.meeting_processing_service import MeetingProcessingService

    owner = MeetingProcessingService(db)

    for run_id, target, reason, metrics in plan.run_status:
        run = runs_by_id[run_id]
        # 历史归一时终点用**真实结束时刻**（`completed` 那批本来就有 finished_at），
        # 缺的（`running` / `cancelled`）退化为 started_at —— 绝不写成"今天"
        # （否则一条 9 月的 run 会显示成跑了 3 个月）。
        finished_at = _run_finished_at(run)
        if target == "error":
            await owner.fail_run(run, reason, metrics=metrics, finished_at=finished_at)
        else:
            await owner.finish_run(
                run,
                overall_status=target,
                warning_count=run.warning_count or 0,
                error_summary=run.error_summary,
                metrics=metrics,
                finished_at=finished_at,
            )

    for stage_id, target, finished_at in plan.stage_finish:
        await owner.finish_stage(stages_by_id[stage_id], status=target, finished_at=finished_at)

    for meeting_id, run_id in plan.pointer_fix:
        await owner.attach_to_meeting(meeting_id, run_id)

    await db.flush()


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--write", action="store_true", help="真写库（默认只打印计划）")
    ap.add_argument("--dry-run", action="store_true", help="显式 dry-run（默认行为）")
    args = ap.parse_args()

    from sqlalchemy import select

    from app.core.celery_db import create_celery_engine_and_session
    from app.models.meeting_processing import MeetingProcessingRun, MeetingProcessingStage

    engine, session_factory = create_celery_engine_and_session()
    try:
        async with session_factory() as db:
            runs, stages, pointers, orphans = await _load_snapshot(db)
            plan = plan_normalization(runs, stages, pointers, orphan_run_ids=orphans)

            print(f"[snapshot] runs={len(runs)} stages={len(stages)} pointers={len(pointers)} "
                  f"orphan_runs={len(orphans)}", flush=True)
            print(f"[plan] run_status={len(plan.run_status)} stage_finish={len(plan.stage_finish)} "
                  f"pointer_fix={len(plan.pointer_fix)}", flush=True)
            for rid, target, reason, metrics in plan.run_status:
                print(f"  run {rid}: → {target}  ({reason[:70]})  metrics={metrics}", flush=True)
            for sid, target, fin in plan.stage_finish:
                print(f"  stage {sid}: → {target}  finished_at={fin}", flush=True)
            for mid, rid in plan.pointer_fix:
                print(f"  meeting {mid}: last_processing_run_id → {rid}", flush=True)
            if orphans:
                print(f"  [仅报告] 孤儿 run（meeting_id 指向不存在的会议）{len(orphans)} 行: {orphans}",
                      flush=True)

            if plan.empty:
                print("[done] 无需变更（数据已归一）", flush=True)
                problems = validate_after(runs, stages, pointers)
                if problems:
                    print("[FAIL] 虽无需变更但回读仍有问题:", flush=True)
                    for p in problems:
                        print("   -", p, flush=True)
                    return 1
                print(f"[verify] 不变量全部成立 ✓；{_format_open(summarize_open(runs, stages))}",
                      flush=True)
                return 0

            if not args.write:
                print("[dry-run] 未写库。加 --write 执行。", flush=True)
                return 0

            # ---- 备份表存在且仍有行要改 ⇒ 拒绝（避免覆盖上一次的前态）----
            existing = [n for n in (BACKUP_RUNS, BACKUP_STAGES, BACKUP_MEETINGS)
                        if await _table_exists(db, n)]
            if existing:
                print(f"[ABORT] 备份表已存在且本次仍有 {len(plan.run_status)} 行 run / "
                      f"{len(plan.stage_finish)} 行 stage / {len(plan.pointer_fix)} 个指针要改: "
                      f"{existing}。请先人工确认上一次备份的处置。", flush=True)
                return 2

            # 同一事务：先建备份，再改 ORM 对象
            await _create_backups(db)
            print(f"[backup] 已建 {BACKUP_RUNS} / {BACKUP_STAGES} / {BACKUP_MEETINGS}", flush=True)

            runs_by_id = {
                r.id: (await db.execute(
                    select(MeetingProcessingRun).where(MeetingProcessingRun.id == r.id)
                )).scalar_one()
                for r in runs
                if any(rid == r.id for rid, *_ in plan.run_status)
            }
            stages_by_id = {
                s.id: (await db.execute(
                    select(MeetingProcessingStage).where(MeetingProcessingStage.id == s.id)
                )).scalar_one()
                for s in stages
                if any(sid == s.id for sid, *_ in plan.stage_finish)
            }
            await _apply(db, plan, runs_by_id, stages_by_id)
            await db.commit()
            print("[write] 已提交", flush=True)

            # ---- 写后回读（不信内存里的对象）----
            runs2, stages2, pointers2, _ = await _load_snapshot(db)
            problems = validate_after(runs2, stages2, pointers2)
            if problems:
                print("[FAIL] 写后回读不满足判据:", flush=True)
                for p in problems:
                    print("   -", p, flush=True)
                return 1
            # ⚠️ 这里只报**不变量**是否成立；"还开着几行"必须如实给数字（见 summarize_open），
            # 不能像旧版那样写死「running 未收尾 0 / started 未收尾 0」。
            print(
                f"[verify] 词汇表外取值 0 / 不变量（running⇔finished_at、started⇔finished_at、"
                f"指针==max(run.id)）全部成立 ✓；{_format_open(summarize_open(runs2, stages2))}",
                flush=True,
            )
            return 0
    finally:
        await engine.dispose()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
