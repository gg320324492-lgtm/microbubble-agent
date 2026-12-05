"""会议分阶段重跑 service

2026-08-04 Batch C-1: 把脚本里可复用阶段抽到 service
"""
from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, and_, desc

from app.config import settings
from app.models.meeting import Meeting
from app.models.meeting_processing import MeetingProcessingRun, MeetingProcessingStage
# 2026-12-05 底层重写：run/stage 的状态字段只有 meeting_processing_service 能写。
# 本模块此前自己造 MeetingProcessingStage、自己写 status/finished_at/latency_ms、
# 自己写 run.overall_status/finished_at、自己写 meeting.last_processing_run_id ——
# 四个写入方各写子集 ⇒ 字段漂移（类 20.220）。现在全部改走 owner。
from app.services.meeting_processing_service import (
    RUN_STATUS_ERROR,
    RUN_STATUS_SUCCESS,
    RUN_STATUS_WARNING,
    MeetingProcessingService,
)
# 2026-12-04: 墙钟从时间戳算（audio_duration 已镜像媒体时长，不能再当墙钟）
from app.services.meeting_audio import recording_session_seconds
# 2026-12-04: 转录条目形状的唯一权威 + 纪要覆盖守卫
# （会议 85 的 polished 只有 text_polished 键 ⇒ 写死 seg.get("text") 的读方读到 111 段空串，
#   重跑 analysis 把完好的纪要覆盖成「转录里没有可识别的发言正文」）
from app.services.meeting_minutes import MinutesRefused, apply_minutes
from app.services.meeting_transcript import (
    build_polished_entries,
    content_chars,
    display_entries,
    format_for_prompt,
    normalize_raw_transcript,
    to_polish_segments,
)

logger = logging.getLogger("microbubble.reprocessing")


SUPPORTED_STAGES = {
    "title", "polish", "analysis", "speaker_assignment",
    "transcription", "quality",
}


async def recover_audio_gap_evidence(db: AsyncSession, meeting_id: int) -> Dict[str, Any]:
    """从历史阶段的 metrics 里取回音频空窗证据。

    原始流水线的 `downloading_audio` 阶段把 audio_processor 的
    `last_segment_report` 落进了 stage metrics; 重跑路径不重跑音频处理,
    但证据当初已落库 ⇒ 从该会议**任意一次**运行的阶段 metrics 里恢复最新的那一份。

    ⚠️ 必须跨**所有** run 找, 不能只看最近一次 run ——
    2026-10-30 实测: 会议 250 的证据在 run 57 (原始流水线), 而最近一次 run 73
    是重跑 run (没有 downloading_audio 阶段) ⇒ 只看最近一次 ⇒ 证据丢失
    ⇒ 长空窗被误判"疑似漏抓" fail (人工听辨已确认那段是唱歌, 不是漏抓)。
    ⇒ 判据 = **证据在哪个 run 里**, 不是"哪个 run 最新"。
    """
    rows = await db.execute(
        select(MeetingProcessingStage.metrics)
        .join(MeetingProcessingRun, MeetingProcessingRun.id == MeetingProcessingStage.run_id)
        .where(
            MeetingProcessingRun.meeting_id == meeting_id,
            MeetingProcessingStage.status == "success",
            MeetingProcessingStage.metrics.isnot(None),
        )
        .order_by(desc(MeetingProcessingStage.id))
        .limit(50)
    )
    for (metrics,) in rows.all():
        if isinstance(metrics, dict):
            ev = metrics.get("audio_gap_evidence")
            if ev:
                return dict(ev)
    return {}


@dataclass
class ReprocessRequest:
    meeting_id: int
    requested_stages: List[str]
    trigger: str = "admin_reprocess"
    force: bool = False
    initiated_by: Optional[int] = None
    # 2026-12-04: analysis 阶段默认**拒绝**用实质性退化的新纪要覆盖旧纪要。
    # 确需接受更短的纪要时显式传 True（每一次接受都应是有意为之）。
    allow_degraded: bool = False
    # 2026-12-05: 重跑由 Celery 任务驱动时带上 task_id，收割器据此判断"这个 run 的任务
    # 是否还活着"（没有 task_id 的 run 由收割器按"无活任务"处理）。
    task_id: Optional[str] = None

    def __post_init__(self):
        unknown = [s for s in self.requested_stages if s not in SUPPORTED_STAGES]
        if unknown:
            raise ValueError(f"unsupported stages: {unknown}")


@dataclass
class ReprocessResult:
    meeting_id: int
    run_id: int
    reused: bool
    skipped_stages: List[str] = field(default_factory=list)
    completed_stages: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    snapshot_path: Optional[str] = None


class MeetingReprocessingService:
    def __init__(self, db: AsyncSession):
        self.db = db
        # run/stage 状态字段的唯一写入者（本模块只负责"跑阶段"）
        self.proc = MeetingProcessingService(db)

    async def get_meeting(self, meeting_id: int) -> Optional[Meeting]:
        result = await self.db.execute(select(Meeting).where(Meeting.id == meeting_id))
        return result.scalar_one_or_none()

    def idempotency_key(self, meeting_id: int, stages: List[str]) -> str:
        from app.services.meeting_processing_service import PIPELINE_VERSION
        payload = f"{meeting_id}|{PIPELINE_VERSION}|{','.join(sorted(stages))}"
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]

    async def find_recent_successful_run(
        self, meeting_id: int, stages: List[str], max_age_minutes: int = 60,
    ) -> Optional[MeetingProcessingRun]:
        key = self.idempotency_key(meeting_id, stages)
        cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=max_age_minutes)
        result = await self.db.execute(
            select(MeetingProcessingRun)
            .where(
                and_(
                    MeetingProcessingRun.meeting_id == meeting_id,
                    MeetingProcessingRun.started_at >= cutoff,
                    MeetingProcessingRun.overall_status.in_(["success", "warning"]),
                )
            )
            .order_by(desc(MeetingProcessingRun.started_at))
            .limit(5)
        )
        for run in result.scalars().unique().all():
            metrics = run.metrics or {}
            if metrics.get("idempotency_key") == key:
                return run
        return None

    async def snapshot_derived_fields(self, meeting: Meeting) -> Dict[str, Any]:
        return {
            "title": meeting.title,
            "summary": meeting.summary,
            "key_points": list(meeting.key_points or []),
            "decisions": list(meeting.decisions or []),
            "transcript_polished": meeting.transcript_polished,
            "speaker_mapping": meeting.speaker_mapping,
            "speaker_stats": meeting.speaker_stats,
            "error_reason": meeting.error_reason,
        }

    def _pipeline_version(self) -> str:
        from app.services.meeting_processing_service import PIPELINE_VERSION
        return PIPELINE_VERSION

    async def start_reprocess_run(self, req: ReprocessRequest) -> tuple[MeetingProcessingRun, bool]:
        existing = await self.find_recent_successful_run(req.meeting_id, req.requested_stages)
        if existing and not req.force:
            return existing, True
        # 2026-12-05: 不再自己造 run 行 —— 走 owner（它会校验词汇表并写 running/started_at）
        run = await self.proc.start_run(
            req.meeting_id,
            task_id=req.task_id,
            trigger=req.trigger,
            requested_stages=req.requested_stages,
            pipeline_version=self._pipeline_version(),
            metrics={
                "idempotency_key": self.idempotency_key(
                    req.meeting_id, req.requested_stages
                )
            },
        )
        return run, False

    async def execute(self, req: ReprocessRequest) -> ReprocessResult:
        meeting = await self.get_meeting(req.meeting_id)
        if meeting is None:
            return ReprocessResult(
                meeting_id=req.meeting_id, run_id=0, reused=False,
                errors=[f"meeting {req.meeting_id} not found"],
            )
        if "transcription" in req.requested_stages and not req.force:
            return ReprocessResult(
                meeting_id=req.meeting_id, run_id=0, reused=False,
                errors=[
                    "transcription 重跑必须显式 force=true, 否则会破坏原始录音数据; "
                    "推荐先在 audio 备份后单独运行 transcribe_only 工具."
                ],
            )
        run, reused = await self.start_reprocess_run(req)
        if reused:
            return ReprocessResult(
                meeting_id=req.meeting_id, run_id=run.id, reused=True,
                completed_stages=req.requested_stages,
                warnings=[f"reused run {run.id} from {run.started_at.isoformat()}"],
            )
        snapshot = await self.snapshot_derived_fields(meeting)
        await self.proc.update_run_metrics(run, {"snapshot": snapshot})
        await self.db.commit()

        result = ReprocessResult(
            meeting_id=req.meeting_id, run_id=run.id, reused=False,
            snapshot_path=f"meeting_processing_runs.metrics[{run.id}].snapshot",
        )
        order = ["polish", "title", "speaker_assignment", "analysis", "transcription", "quality"]
        quality_stage_row = None
        for stage in order:
            if stage not in req.requested_stages:
                continue
            # 阶段开工前掐表（类 20.220：latency_ms 必须是阶段真实耗时）
            stage_started_at = datetime.now(timezone.utc).replace(tzinfo=None)
            stage_row = await self.proc.start_stage(
                run, stage, attempt=1, started_at=stage_started_at
            )
            try:
                await self._run_stage(
                    stage, meeting, run, stage_row,
                    allow_degraded=req.allow_degraded,
                )
                result.completed_stages.append(stage)
            except Exception as e:
                await self.proc.finish_stage(stage_row, status="error", error=e)
                result.errors.append(f"{stage}: {e}")
                break
            else:
                # `quality` 是占位阶段：真正的评估在循环之后统一跑（要读前面阶段刚写出的
                # 字段）⇒ 这里不能收尾，否则 latency_ms 只记了占位的 0ms，而评估失败也
                # 记不到这个阶段行上。留到评估之后再收尾。
                if stage == "quality":
                    quality_stage_row = stage_row
                else:
                    await self.proc.finish_stage(stage_row, status="success")
            finally:
                await self.db.commit()
        try:
            from app.services.meeting_quality_service import evaluate_meeting
            meeting_dict = {
                "audio_url": meeting.audio_url,
                "audio_duration": meeting.audio_duration,
                "media_duration_seconds": getattr(meeting, "media_duration_seconds", None),
                # 2026-12-04: 质量门禁的墙钟来源（两个写入方共用同一函数）
                "recording_duration_seconds": recording_session_seconds(meeting),
                "transcript": meeting.transcript,
                "transcript_polished": meeting.transcript_polished,
                # 2026-10-30: 与 post_meeting_tasks.py 的原始流水线对齐 —— 重跑路径此前漏了
                # 这个键, 于是 ai_polish 被配置关掉时 (MEETING_AI_POLISH_ENABLED=False),
                # transcript_polished 只是原文副本 ⇒ 0 段差异 ⇒ 稳定误报
                # polish_no_effective_change fail, 把每场 >5min 的会议 quality_status 钉死成 fail。
                # (2026-10-09 的修复只覆盖了原始流水线, 重跑路径没跟上。)
                "ai_polish_skipped": not settings.MEETING_AI_POLISH_ENABLED,
                "summary": meeting.summary,
                "key_points": meeting.key_points,
                "decisions": meeting.decisions,
                # 2026-10-30: 同上 —— 音频证据从原始流水线的阶段 metrics 里恢复
                # (重跑路径不重跑音频处理, 但证据当初已落库), 否则长空窗会被
                # "缺少音频证据 ⇒ 疑似漏抓" 判 fail。
                "audio_gap_evidence": await self._recover_audio_gap_evidence(meeting.id),
            }
            qa = evaluate_meeting(meeting_dict)
            meeting.quality_status = qa["status"]
            # ⚠️ 键的形状必须与原始流水线 (post_meeting_tasks.py) 一致:
            # `quality` = 指标字典, `quality_issues` = 问题列表。
            # 此前这里把整个 qa 字典塞进 `quality` ⇒ 同一个键在两个写入方下形状不同
            # (类 20.220: 状态字段在说谎 / 同名不同义)。
            await self.proc.update_run_metrics(run, {
                "quality": qa["metrics"],
                "quality_issues": qa["issues"],
                "quality_status": qa["status"],
            })
        except Exception as e:
            result.warnings.append(f"quality_evaluate_failed: {e}")
        if quality_stage_row is not None:
            if "quality_evaluate_failed" in " ".join(result.warnings):
                await self.proc.finish_stage(
                    quality_stage_row, status="error",
                    error=RuntimeError("quality_evaluate_failed"),
                )
            else:
                await self.proc.finish_stage(quality_stage_row, status="success")
        if result.errors:
            overall = RUN_STATUS_ERROR
        elif result.warnings:
            overall = RUN_STATUS_WARNING
        else:
            overall = RUN_STATUS_SUCCESS
        await self.proc.finish_run(
            run,
            overall_status=overall,
            warning_count=len(result.warnings),
            error_summary=("; ".join(result.errors)[:2000] or None),
        )
        await self.proc.attach_to_meeting(req.meeting_id, run.id)
        await self.db.commit()
        return result

    async def _recover_audio_gap_evidence(self, meeting_id: int) -> Dict[str, Any]:
        return await recover_audio_gap_evidence(self.db, meeting_id)

    async def _run_stage(
        self, stage: str, meeting: Meeting, run: MeetingProcessingRun, stage_row,
        *, allow_degraded: bool = False,
    ) -> None:
        """跑一个阶段；**不写任何状态字段**（由 `execute()` 调 owner 收尾）。

        阶段体抛错就让它冒上去，由调用方的 `finish_stage(status="error")` 落库 ——
        这正是 owner 收拢后 `latency_ms`/error_* 只有一个写入方的意义。
        """
        if stage == "title":
            await self._stage_title(meeting)
        elif stage == "polish":
            await self._stage_polish(meeting)
        elif stage == "analysis":
            await self._stage_analysis(meeting, allow_degraded=allow_degraded)
        elif stage == "speaker_assignment":
            await self._stage_speaker(meeting)
        elif stage == "transcription":
            raise NotImplementedError(
                "transcription stage 尚未在 reprocess service 中实现; "
                "请直接调用 scripts/reprocess_meeting.py --stage transcribe"
            )
        elif stage == "quality":
            # 2026-12-04: 质量评估在 execute() 的阶段循环**之后**统一跑（它要读
            # 前面阶段刚写出的字段），本分支只是占位。原先这里裸 `return`，
            # 阶段行永远停在 status='started'（实测 2 行自 2026-10-30 起卡住）——
            # 状态字段在说谎（类 20.220）。2026-12-05 起占位的收尾也由 owner 做
            # （execute() 的循环结束后统一 finish_stage），本分支只 `return`。
            return
        else:
            raise ValueError(f"unknown stage {stage}")

    async def _stage_title(self, meeting: Meeting) -> None:
        from app.services.meeting_analysis_service import MeetingAnalysisService
        # 2026-12-04: 原先只读 transcript_polished（为空就静默 return，raw 有内容也不看），
        # 且写死 seg.get('text')（会议 85 的 polished 只有 text_polished ⇒ 整场读成空）。
        # 现在统一走 display_entries：polished 优先、回退 raw，且按各自语义归一。
        entries = display_entries(meeting)
        if not entries:
            return
        text = format_for_prompt(entries, limit=200)
        svc = MeetingAnalysisService()
        new_title = await svc.generate_title(text)
        if new_title and new_title != "未命名会议":
            meeting.title = new_title

    async def _stage_polish(self, meeting: Meeting) -> None:
        # 2026-09-15 P0: 与 post_meeting_tasks 一致改用**分批**润色 ——
        # 原实现把整场转录一次性发一个 prompt，长会议必然超模型上下文被截断。
        from app.services.meeting_ai_polish import polish_segments_batched
        # 2026-12-04: raw 先归一（历史形状里有 ts / text_polished / 无时间戳等变体），
        # 润色正文只写进 transcript_polished，**不再往 raw 条目里塞 text_polished**。
        raw = normalize_raw_transcript(meeting.transcript)
        if not raw:
            return
        result = await polish_segments_batched(
            meeting.id, to_polish_segments(raw),
            {"title": meeting.title or "未命名会议", "participants": [], "topic": None, "context": []},
        )
        polished = result.get("polished", []) if isinstance(result, dict) else []
        overrides = {
            i: seg.get("text", raw[i]["text"])
            for i, seg in enumerate(polished)
            if i < len(raw) and isinstance(seg, dict)
        }
        meeting.transcript_polished = build_polished_entries(raw, overrides)

    async def _stage_analysis(self, meeting: Meeting, *, allow_degraded: bool = False) -> None:
        """重跑纪要。**任何会覆盖旧纪要的写入之前**都先过守卫。

        2026-12-04 三处修正（原先都是「静默毁数据」）：
        ① 读方写死 `seg.get('text')` ⇒ 会议 85 的 111 段读成空串，LLM 收到「徐佳乐: \\n…」；
        ② LLM 失败时把 summary/key_points/decisions 写成空再把会议标 error ⇒ 旧纪要没了；
        ③ 新纪要实质性退化（决议 5→0）也照写不误 ⇒ 旧纪要没了。
        现在：正文为空 ⇒ 直接失败；LLM 失败 ⇒ 直接失败；退化 ⇒ 直接失败。
        三种情况都**不动**已有纪要；异常冒到 `execute()`，由 owner 的
        `finish_stage(status="error", error=e)` 落进 stage_row.error_message
        （2026-12-05 起阶段行只由 owner 写）。
        """
        from app.services.meeting_analysis_service import MeetingAnalysisService
        entries = display_entries(meeting)
        if not entries:
            raise ValueError("转录为空，拒绝重生成纪要（现有纪要保持不变）")
        chars = content_chars(entries)
        if chars == 0:
            raise ValueError(
                f"转录 {len(entries)} 段但正文为 0 字，拒绝重生成纪要（现有纪要保持不变）"
            )
        svc = MeetingAnalysisService()
        result = await svc.analyze_transcript(format_for_prompt(entries))
        # 2026-12-04 收拢：纪要三字段只有 meeting_minutes.apply_minutes 一个写入者
        # （LLM 失败 / 退化都抛 MinutesRefused ⇒ 一个字段都不改）。
        try:
            apply_minutes(meeting, result, allow_degraded=allow_degraded)
        except MinutesRefused as e:
            raise RuntimeError(
                f"{e.reason}；旧纪要保持不变"
                + ("" if allow_degraded else "（确需接受请传 allow_degraded=True）")
            ) from e
        if result.get("warning"):
            meeting.status = "completed_with_warnings"
            first_err = (result.get("errors") or [{}])[0]
            meeting.error_reason = f"reprocess analysis partial: {first_err.get('error_class', '?')}: {first_err.get('message', '')[:200]}"
        else:
            meeting.status = "completed"
            meeting.error_reason = None

    async def _stage_speaker(self, meeting: Meeting) -> None:
        from app.services.meeting_analysis_service import MeetingAnalysisService
        # 2026-12-04: 归一后再算（原实现把原始条目直接喂进去，会议 85 的 word_count 会全为 0）；
        # 且不再吞异常 —— speaker_assignment 算失败就该让这个 stage 失败，而不是静默通过。
        entries = display_entries(meeting)
        if not entries:
            return
        svc = MeetingAnalysisService()
        meeting.speaker_stats = svc.compute_speaker_stats(entries)