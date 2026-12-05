"""Meeting 处理运行/阶段持久化 service —— **run/stage 生命周期的唯一所有者**

2026-08-04 Batch B-2 初版：start_run / start_stage / finish_stage / finish_run。
2026-12-05 底层重写（主指挥拍板「归一 + 收割器 + 启用重试」）：

## 为什么收拢成一个所有者

重写前有**四个写入方**各自写 run/stage 的子集，字段必然漂移（类 20.220）：

| 写入方 | 原来写什么 | 实测后果 |
|---|---|---|
| 本 service | run 全部字段、stage 全部字段 | 基准 |
| `meeting_reprocessing_service` | 自己造 `MeetingProcessingStage(...)`、自己写 status/finished_at/latency_ms、自己写 run.overall_status/finished_at、自己写 meeting.last_processing_run_id | 阶段行绕过了 `finish_stage` ⇒ `latency_ms` 语义两套 |
| `post_meeting_tasks` 失败路径 | 裸写 run.overall_status / finished_at / metrics | 与 owner 的 `finish_run` 两套收尾逻辑 |
| `scripts/reeval_meeting_quality.py` | 裸写 run.metrics | 同名键三种形状（类 20.250 ⑤） |

⇒ 从本版起，**任何模块**都不得直接给下列字段赋值，只能调本模块的方法：
`MeetingProcessingRun.overall_status / started_at / finished_at / warning_count /
error_summary / metrics`、`MeetingProcessingStage.status / started_at / finished_at /
latency_ms / retryable / error_class / error_code / error_message / metrics`、
`Meeting.last_processing_run_id`。
结构守卫见 `tests/test_meeting_processing_single_owner.py`。

## 词汇表（现在同时钉进数据库 CHECK 约束，见 alembic 160）

- run.overall_status: `running / success / warning / error`
- stage.status: `started / success / warning / error / retry / skipped`
  （`warning` 是库里真实存在的合法值 —— 会议 273 的 `generating_analysis` 就是它，
   2026-12-05 实测 stage 分布：success 526 / skipped 113 / error 10 / started 2 / warning 1）
- 不变量：`running` ⇔ `finished_at IS NULL`；`started` ⇔ `finished_at IS NULL`

历史上 `overall_status` 里出现过 `completed`(15 行) 与 `cancelled`(1 行)，
是 2026-11-09 之前把 `meeting.status` 直接塞进来的残留 —— 由
`scripts/backfill_meeting_processing_runs.py` 归一，之后由 CHECK 约束保证不再复发。
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import select, update, desc

from app.models.meeting_processing import MeetingProcessingRun, MeetingProcessingStage


logger = logging.getLogger("microbubble.meeting_processing")

PIPELINE_VERSION = "v2026-08-04-batch-A"

# ---------------------------------------------------------------------------
# 词汇表 —— 唯一权威。数据库 CHECK 约束（alembic 160）与本表同源。
# ---------------------------------------------------------------------------
RUN_STATUS_RUNNING = "running"
RUN_STATUS_SUCCESS = "success"
RUN_STATUS_WARNING = "warning"
RUN_STATUS_ERROR = "error"

RUN_STATUSES = (
    RUN_STATUS_RUNNING,
    RUN_STATUS_SUCCESS,
    RUN_STATUS_WARNING,
    RUN_STATUS_ERROR,
)
RUN_TERMINAL_STATUSES = (RUN_STATUS_SUCCESS, RUN_STATUS_WARNING, RUN_STATUS_ERROR)

STAGE_STATUS_STARTED = "started"
STAGE_STATUS_SUCCESS = "success"
STAGE_STATUS_WARNING = "warning"
STAGE_STATUS_ERROR = "error"
STAGE_STATUS_RETRY = "retry"
STAGE_STATUS_SKIPPED = "skipped"

STAGE_STATUSES = (
    STAGE_STATUS_STARTED,
    STAGE_STATUS_SUCCESS,
    STAGE_STATUS_WARNING,
    STAGE_STATUS_ERROR,
    STAGE_STATUS_RETRY,
    STAGE_STATUS_SKIPPED,
)
STAGE_TERMINAL_STATUSES = tuple(s for s in STAGE_STATUSES if s != STAGE_STATUS_STARTED)

# meeting.status（会议生命周期，varchar(32)）→ run.overall_status（varchar(16)）。
# 2026-11-09 P0（会议 273）：两个字段**不是同一个字段**，取值集合也不同。
# 直接透传 `completed_with_warnings`(23 字符) 会撞 varchar(16)
# ⇒ StringDataRightTruncationError 抛在流水线最后一步，把可恢复 warning 升级成整条 error。
# 本表由 `tests/test_meeting_pipeline_status_mapping.py` 逐项守。
MEETING_TO_RUN_STATUS = {
    "completed": RUN_STATUS_SUCCESS,
    "completed_with_warnings": RUN_STATUS_WARNING,
    "error": RUN_STATUS_ERROR,
}


def _now() -> datetime:
    """naive UTC —— 本仓 DB 列是 timestamp without time zone（类 20.221/20.251）。"""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def validate_run_status(status: str) -> str:
    """校验并返回 run 状态；不在词汇表内就 fail-loud（而不是写进库再说）。"""
    if status not in RUN_STATUSES:
        raise ValueError(
            f"非法的 run.overall_status={status!r}；允许值 {RUN_STATUSES}。"
            "meeting.status 的取值不能直接透传（见 MEETING_TO_RUN_STATUS）"
        )
    return status


def validate_stage_status(status: str) -> str:
    if status not in STAGE_STATUSES:
        raise ValueError(
            f"非法的 stage.status={status!r}；允许值 {STAGE_STATUSES}"
        )
    return status


class MeetingProcessingService:
    """run/stage 状态字段的唯一写入者。所有写方法都不 commit，由调用方决定事务边界。"""

    def __init__(self, db):
        self.db = db

    # ------------------------------------------------------------------
    # run
    # ------------------------------------------------------------------
    async def start_run(
        self,
        meeting_id: int,
        *,
        task_id: Optional[str] = None,
        trigger: str = "initial",
        requested_stages: Optional[list[str]] = None,
        metrics: Optional[dict[str, Any]] = None,
        pipeline_version: Optional[str] = None,
    ) -> MeetingProcessingRun:
        run = MeetingProcessingRun(
            meeting_id=meeting_id,
            task_id=task_id,
            trigger=trigger,
            overall_status=RUN_STATUS_RUNNING,
            started_at=_now(),
            requested_stages=requested_stages,
            pipeline_version=pipeline_version or PIPELINE_VERSION,
            metrics=dict(metrics) if metrics else None,
        )
        self.db.add(run)
        await self.db.flush()
        return run

    async def finish_run(
        self,
        run: MeetingProcessingRun,
        *,
        overall_status: str,
        warning_count: int = 0,
        error_summary: Optional[str] = None,
        metrics: Optional[dict[str, Any]] = None,
        finished_at: Optional[datetime] = None,
    ) -> None:
        """收尾一次运行。

        `metrics` 是**合并**语义（历史键保留），不是替换 ——
        此前 reprocessing 与 post_meeting_tasks 各写一遍合并逻辑，
        reeval 脚本再写第三遍，同一个键在三个写入方下有不同形状（类 20.250 ⑤）。

        `finished_at` 只给**历史归一**用（把一条早已结束的 run 收尾时，终点应是它的
        真实结束时刻，而不是"今天"）—— 生产路径一律留 None。
        """
        run.overall_status = validate_run_status(overall_status)
        run.warning_count = warning_count
        run.error_summary = error_summary
        if metrics:
            run.metrics = {**(run.metrics or {}), **metrics}
        run.finished_at = finished_at or _now()

    async def fail_run(
        self,
        run: MeetingProcessingRun,
        reason: str,
        *,
        metrics: Optional[dict[str, Any]] = None,
        finished_at: Optional[datetime] = None,
    ) -> None:
        """把 run 收尾成 error 并写明原因（重试前的收尾、永久失败、收割器共用）。"""
        await self.finish_run(
            run,
            overall_status=RUN_STATUS_ERROR,
            error_summary=str(reason)[:2000],
            metrics={"error": str(reason)[:500], **(metrics or {})},
            finished_at=finished_at,
        )

    async def update_run_metrics(
        self, run: MeetingProcessingRun, patch: dict[str, Any]
    ) -> None:
        """只改 metrics（合并），不动状态字段。

        `post_meeting_tasks` 写质量结果、`scripts/reeval_meeting_quality.py` 回写
        quality/quality_issues 都走这里 —— 此前它们是裸 `run.metrics = {...}`。
        """
        run.metrics = {**(run.metrics or {}), **patch}

    async def attach_to_meeting(self, meeting_id: int, run_id: int) -> None:
        """把最新一次运行 ID 回写到 `meeting.last_processing_run_id`（唯一写点）。"""
        from app.models.meeting import Meeting

        await self.db.execute(
            update(Meeting)
            .where(Meeting.id == meeting_id)
            .values(last_processing_run_id=run_id)
        )

    # ------------------------------------------------------------------
    # stage
    # ------------------------------------------------------------------
    async def start_stage(
        self,
        run: MeetingProcessingRun,
        stage: str,
        attempt: int = 1,
        started_at: Optional[datetime] = None,
    ) -> MeetingProcessingStage:
        """开一个阶段行.

        `started_at` 让调用方传入**阶段真实开始时刻** —— 阶段体是"先干活、后落库"
        的调用方 (post_meeting_tasks._persist_stage) 必须在开工前自己掐表,
        否则 start/finish 相邻两次调用之间只隔两次 DB round-trip,
        `latency_ms` 会退化成落库耗时 (类 20.220 字段名在说谎)。
        留 None 时保持原行为 (立即开始)。
        """
        st = MeetingProcessingStage(
            run_id=run.id,
            stage=stage,
            attempt=attempt,
            status=STAGE_STATUS_STARTED,
            started_at=started_at or _now(),
        )
        self.db.add(st)
        await self.db.flush()
        return st

    async def finish_stage(
        self,
        stage_row: MeetingProcessingStage,
        *,
        status: str,
        error: Optional[BaseException] = None,
        error_code: Optional[str] = None,
        retryable: Optional[bool] = None,
        metrics: Optional[dict[str, Any]] = None,
        finished_at: Optional[datetime] = None,
    ) -> None:
        """收尾一个阶段, 并按 (finished_at - started_at) 写 `latency_ms`.

        **不变量 (类 20.220)**: `latency_ms` 的语义是**该阶段的真实业务耗时**,
        所以 `started_at` 必须是阶段**开工**时刻, 不是"调用本 service 的时刻"。
        两个调用方必须都遵守:
          - meeting_reprocessing_service: 阶段体执行前掐表 (正确, 现状)
          - post_meeting_tasks._persist_stage: 阶段体执行**前**掐表并透传 (2026-10-13 修复)
        若哪天再出现"毫秒级 latency_ms 但阶段跑了 10 分钟", 先查调用方有没有掐表。

        `finished_at` 只给**历史回填**用（补收一个早已结束的阶段时，终点应是父 run
        的结束时刻，而不是"今天"）—— 生产路径一律留 None。
        """
        finished = finished_at or _now()
        stage_row.finished_at = finished
        # 2026-12-05 修（审核 #10）：回填给一个**早于 started_at** 的 finished_at 时
        # （父 run 先收尾、阶段行后开），旧实现 `max(0, ...)` 把 latency **静默归零**
        # ⇒ 一个真实跑了几分钟的阶段被记成 0ms，而 0ms 正是「毫秒级 = 落库耗时」
        # 那个已经被修掉的假象。算不出真实耗时就写 NULL（列 nullable）并留痕。
        delta_ms = int((finished - stage_row.started_at).total_seconds() * 1000)
        if delta_ms < 0:
            logger.warning(
                "finish_stage: finished_at 早于 started_at（回填），latency_ms 写 NULL "
                "(stage_id=%s, started=%s, finished=%s)",
                getattr(stage_row, "id", "?"), stage_row.started_at, finished,
            )
            stage_row.latency_ms = None
        else:
            stage_row.latency_ms = delta_ms
        stage_row.status = validate_stage_status(status)
        stage_row.metrics = metrics or stage_row.metrics
        if error is not None:
            stage_row.error_class = type(error).__name__
            stage_row.error_code = error_code
            stage_row.error_message = str(error)[:2000]
        if retryable is not None:
            stage_row.retryable = retryable

    # ------------------------------------------------------------------
    # 只读辅助（管理面板 / 重跑服务 / 收割器共用）
    # ------------------------------------------------------------------
    async def get_latest_run(self, meeting_id: int) -> Optional[MeetingProcessingRun]:
        result = await self.db.execute(
            select(MeetingProcessingRun)
            .where(MeetingProcessingRun.meeting_id == meeting_id)
            .order_by(desc(MeetingProcessingRun.started_at))
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def list_failures(self, *, limit: int = 50) -> list[MeetingProcessingRun]:
        result = await self.db.execute(
            select(MeetingProcessingRun)
            .where(MeetingProcessingRun.overall_status.in_(["error", "warning"]))
            .order_by(desc(MeetingProcessingRun.started_at))
            .limit(limit)
        )
        return list(result.scalars().unique().all())

    async def compute_overall_status(self, run: MeetingProcessingRun) -> str:
        """根据阶段错误数 + warning 数推导 run 整体状态"""
        stages = run.stages or []
        if not stages:
            return run.overall_status
        errors = sum(1 for s in stages if s.status == STAGE_STATUS_ERROR)
        warnings = sum(
            1 for s in stages if s.status in (STAGE_STATUS_WARNING, STAGE_STATUS_SKIPPED)
        )
        if errors:
            return RUN_STATUS_ERROR
        if warnings:
            return RUN_STATUS_WARNING
        return RUN_STATUS_SUCCESS
