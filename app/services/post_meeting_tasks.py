"""会议后处理任务 — 7 阶段离线处理

阶段（编号与下文 `# ===== 阶段 N` 注释一致）：
0. downloading_audio — 下载音频 + ffmpeg 转 16kHz WAV + VAD 分段
1. transcribing — MiniMax asr-1.0（VAD 分段）优先、回退 VibeVoice-7B
   （2026-11-17 主拍：回退只保留一个；GPU 7B 已移出会议链路，faster-whisper 仅紧急回滚用）
2. identifying_speakers — 3D-Speaker 声纹识别 + 发言人标注
    2.5 的 AI 润色转录由 MEETING_AI_POLISH_ENABLED 控制，默认关闭
3. generating_analysis — LLM 分析（标题+摘要+要点+决议），后端随 LLM_BACKEND 变
4. creating_tasks — 从决议/要点自动创建任务（ENABLE_AUTO_TASK_FROM_MEETING，默认关闭）
5. storing_results — 存储结果到 DB
6. done — 流程结束

⚠️ **本流程不发任何通知**：全文件无 notify 调用。用户侧唯一的进度信号是
update_progress(DONE) 写 Redis（1h TTL，不持久化），关掉页面即失效。
2026-10-13 主指挥裁定不做，故此处不再声称有（类 20.220：注释别描述不存在的东西）。

`start_run(requested_stages=...)` 列的是 8 个名字，比上面多一个 `ai_polish`
—— 它对应阶段 2.5，不是独立编号阶段。

每步：progress_service.update_progress；Celery `max_retries=3`
（default_retry_delay=60s）。**重试只发生在提交点之前**（见 `_run()` 里的 `committed`），
判据是异常**类型**（`TRANSIENT_ERRORS` / `is_transient_error`），不是异常文本；
提交点之后失败一律不重试 —— 会议已是终态，重跑只会覆盖已落库的产物。
"""

import asyncio
import logging
import io
import wave
from typing import Optional

import numpy as np

from sqlalchemy import select

from celery.exceptions import Retry

from app.core.celery_db import create_celery_engine_and_session
from app.core.celery import celery_app
from app.services.meeting_processing_service import MEETING_TO_RUN_STATUS
from app.services.progress_service import ProgressStage, update_progress
# 2026-12-04: 墙钟从时间戳算（audio_duration 已镜像媒体时长，不能再当墙钟）
from app.services.meeting_audio import recording_session_seconds
# 2026-12-04: 纪要唯一写入者（LLM 失败 / 退化 ⇒ 抛 MinutesRefused，一个字段都不改）
from app.services.meeting_minutes import MinutesRefused, apply_minutes
# 2026-12-04: 转录条目形状的唯一权威（写：规范形状；读：按 raw/polished 语义取正文）
from app.services.meeting_transcript import (
    build_polished_entries,
    format_for_prompt,
    normalize_raw_transcript,
    to_polish_segments,
)

logger = logging.getLogger("microbubble.post_meeting")

# ============================================================================
# meeting.status ↔ meeting_processing_runs.overall_status 的词汇表映射
# ============================================================================
# 2026-11-09 P0 (会议 273): 这两个字段**不是同一个字段**，取值集合也不同：
#   meetings.status                     = scheduled/recording/processing/completed/
#                                         completed_with_warnings/error   (varchar(32))
#   meeting_processing_runs.overall_status = running/success/warning/error (varchar(16))
# 曾把前者直接塞进后者 ⇒ `completed_with_warnings`(23 字符) 撞 varchar(16)
# ⇒ StringDataRightTruncationError 抛在**流水线最后一步**
# ⇒ 一次「2 个分块里 1 个 JSON 解析失败」的可恢复 warning 被升级成整条会议 error。
# ⇒ 必须显式映射，且映射后的值长度 ≤ 16（tests/test_meeting_pipeline_status_mapping.py 守）。
#
# 2026-12-05: 映射表本体在唯一所有者（`meeting_processing_service`）里，
# 本模块从那里 import 后再导出 —— 既有 `from app.services.post_meeting_tasks import
# MEETING_TO_RUN_STATUS` 的调用方与测试不受影响。


# 哪些异常算「瞬时错误」—— 只有它们会走 Celery 重试。
# 判据是**异常类型**，不是异常文本：文本判据会随消息变化漂移（类 20.224 的同族）。
#
# 2026-12-05 修（容器内实测 MRO）：旧实现只有 `(ValueError, IOError, OSError,
# ConnectionError, TimeoutError)` —— 这五个**内置**类型与本栈真实会出现的瞬时异常
# **完全不相交**：
#   asyncpg.ConnectionDoesNotExistError → PostgresConnectionError → PostgresError → Exception
#   sqlalchemy.exc.OperationalError      → DatabaseError → DBAPIError → StatementError → SQLAlchemyError
#   httpx.ConnectError                   → NetworkError → TransportError → RequestError → HTTPError
#   redis.exceptions.ConnectionError     → RedisError → Exception（**与内置 ConnectionError 无关**）
#   minio.error.S3Error                  → MinioException → Exception
# 实测 11 个候选类型**没有一个**是旧元组的子类 ⇒ 重试这条路对真实故障一次都不会触发
# （与 worker 日志 `后处理瞬时错误` 0 次一致）。
#
# 取舍：
# * `sqlalchemy.exc.OperationalError` 覆盖断连/连接池耗尽/锁等待；**不含** 编程错误
#   （那些是 ProgrammingError / DataError，重试无意义且会掩盖 bug）。
# * `httpx.TransportError` 覆盖连接/超时/协议错误；**不含** `HTTPStatusError`
#   （4xx/5xx 是业务响应，重试与否应由调用方决定 —— 实测它不是 TransportError 的子类）。
# * `minio.error.S3Error` 只在 5xx 时算瞬时（见 `is_transient_error`），4xx 不重试。
# * `ValueError` 刻意**移出**：它在本流水线里被用来表达「音频文件下载失败」「内容为空」
#   这类**内容性**失败（重试不会变好），混进瞬时会把内容失败无限重试成风暴。
def _build_transient_errors() -> tuple:
    types: list = [IOError, OSError, ConnectionError, TimeoutError]
    try:
        import asyncpg

        types.extend([
            asyncpg.PostgresConnectionError,  # 含 ConnectionDoesNotExistError
            asyncpg.InterfaceError,
        ])
    except Exception:  # noqa: BLE001 — 缺依赖时退化为内置类型，不阻塞 import
        logger.warning("asyncpg 不可用：瞬时错误判据退化为内置类型")
    try:
        from sqlalchemy.exc import OperationalError

        types.append(OperationalError)
    except Exception:  # noqa: BLE001
        pass
    try:
        import httpx

        types.append(httpx.TransportError)  # 不含 HTTPStatusError（实测）
    except Exception:  # noqa: BLE001
        pass
    try:
        from redis.exceptions import ConnectionError as _RedisConnError
        from redis.exceptions import TimeoutError as _RedisTimeout

        types.extend([_RedisConnError, _RedisTimeout])
    except Exception:  # noqa: BLE001
        pass
    try:
        from minio.error import S3Error

        types.append(S3Error)
    except Exception:  # noqa: BLE001
        pass
    # 去重并保持顺序
    seen, out = set(), []
    for t in types:
        if t not in seen:
            seen.add(t)
            out.append(t)
    return tuple(out)


TRANSIENT_ERRORS = _build_transient_errors()


def is_transient_error(exc: BaseException) -> bool:
    """按类型判「瞬时」，并在类型命中后做**必要的**收窄。

    minio 的 `S3Error` 覆盖 4xx 与 5xx：4xx（NoSuchKey / AccessDenied / InvalidArgument）
    重试永远不会成功，必须排除；5xx（InternalError / SlowDown / ServiceUnavailable）才重试。
    """
    if not isinstance(exc, TRANSIENT_ERRORS):
        return False
    try:
        from minio.error import S3Error

        if isinstance(exc, S3Error):
            code = str(getattr(exc, "code", "") or "")
            if code in {"NoSuchKey", "NoSuchBucket", "AccessDenied", "InvalidArgument",
                        "InvalidBucketName", "SignatureDoesNotMatch", "MethodNotAllowed"}:
                return False
    except Exception:  # noqa: BLE001
        pass
    return True

# 重试间隔（秒）。与 task 的 default_retry_delay 保持一致。
RETRY_COUNTDOWN_SEC = 60

# 异常上的"收尾已完成"标记：内层 handler 已把 run 收尾过时打上，
# 任务级 handler 据此不再重复收（多一次查库 + 一条噪声日志）。
CLEANUP_MARK = "_mnb_run_cleaned"

# 异常上的"提交点已过"标记：流水线已经把会议提交成终态之后才失败。
# 任务级 handler 据此**不再**把会议翻成 error、也**不再**推 `DONE/error` 进度 ——
# 否则一次 Redis 抖动会让前端把一场已完成的会议显示成「处理失败」（类 20.220）。
POST_COMMIT_MARK = "_mnb_post_commit"

# 会议已是终态 ⇒ 流水线跑完过。2026-12-05 修（审核 #1 的同族缺陷）。
TERMINAL_MEETING_STATUSES = ("completed", "completed_with_warnings")


def is_already_finished(status: Optional[str]) -> bool:
    """任务开工时会议已是终态 ⇒ 这次执行是**重投递**，必须跳过。

    成因：`task_acks_late=True` + `visibility_timeout=21600` ⇒ 第一次执行把会议提交成
    completed 之后、ack 之前 worker 死了（OOM / 容器重启），6 小时后 broker 把**同一个
    task_id** 重新投递。旧实现照跑不误：另起一条 run、把整条流水线（下载→转写→声纹→
    LLM 分析）**重跑一遍** —— 双倍 GPU 成本，还会用新结果覆盖已经落库的转录/纪要。

    为什么"终态"是安全判据：**全部 5 个派发点都在 `.delay()` 之前把会议置成 `processing`**
    （stop / stop-recording / reprocess / auto_recovery / orphan_cleanup），
    所以正常派发的任务开工时看到的绝不会是终态；而 `reprocess` 端点本身要求
    `status == 'error'`（`evaluate_recovery`），已完成的会议**没有**重跑入口。
    ⇒ 开工即终态 = 重投递，跳过是唯一正确行为（不是"少跑一次"，是"不该跑第二次"）。
    """
    return status in TERMINAL_MEETING_STATUSES


async def _close_run_after_commit(
    meeting_id: int,
    *,
    final_status: str,
    warning_count: int,
    error_summary: Optional[str],
    exc: BaseException,
) -> bool:
    """提交点之后失败时，把**仍开着的 run** 收成与会议一致的终态（best-effort）。

    返回是否收尾成功（含"没有开着的 run 可收"）。失败只记日志 ——
    那条 run 会由 `meeting_run_reaper` 在 `visibility_timeout` 之后判活收割
    （此时任务已有终态 ⇒ 判死 ⇒ 收成 error），不会永久 `running`。

    2026-12-05 新增：提交点（`meeting.status = final_status` 那次 commit）之后，
    `attach_to_meeting` / `finish_run` / 第二次 commit 仍可能失败（DB 抖动）。
    这时会议已是终态、run 还在 running —— 既不能重试整条流水线（会双跑），
    也不能把 run 留成 running 等 6 小时。
    """
    from app.models.meeting_processing import MeetingProcessingRun
    from app.services.meeting_processing_service import MeetingProcessingService

    engine, session_factory = create_celery_engine_and_session()
    try:
        async with session_factory() as db:
            owner = MeetingProcessingService(db)
            run_row = (await db.execute(
                select(MeetingProcessingRun)
                .where(
                    MeetingProcessingRun.meeting_id == meeting_id,
                    MeetingProcessingRun.overall_status == "running",
                )
                .order_by(MeetingProcessingRun.id.desc())
                .limit(1)
            )).scalar_one_or_none()
            if run_row is None:
                return True
            mapped_run_status = MEETING_TO_RUN_STATUS.get(final_status, "warning")
            if mapped_run_status == "error":
                await owner.fail_run(
                    run_row,
                    f"提交后收尾失败（会议已 {final_status}）: {type(exc).__name__}: {exc}",
                    metrics={"post_commit_error": f"{type(exc).__name__}: {exc}"[:500]},
                )
            else:
                await owner.finish_run(
                    run_row,
                    overall_status=mapped_run_status,
                    warning_count=warning_count,
                    error_summary=error_summary,
                    metrics={"post_commit_error": f"{type(exc).__name__}: {exc}"[:500]},
                )
            await db.commit()
            logger.warning(
                f"会议 {meeting_id} 提交后收尾失败，已把 run {run_row.id} 收成 {mapped_run_status}"
            )
            return True
    except Exception as close_err:  # noqa: BLE001 — best-effort
        logger.error(f"会议 {meeting_id} 提交后收尾失败，且 run 未能收尾: {close_err}", exc_info=True)
        return False
    finally:
        try:
            await engine.dispose()
        except Exception:  # noqa: BLE001
            pass


def _numpy_to_wav_bytes(audio: np.ndarray, sample_rate: int = 16000) -> bytes:
    """float32 PCM numpy → WAV bytes"""
    pcm_int16 = (audio * 32768).clip(-32768, 32767).astype(np.int16)
    buf = io.BytesIO()
    with wave.open(buf, 'wb') as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_int16.tobytes())
    return buf.getvalue()


def _asr_failure_reason(minimax_ok: bool, gpu_ok: bool, audio_seconds: float) -> str:
    """ASR 没产出任何文本时，给用户/日志一个**正确**的失败原因。

    2026-12-01 会议297：两后端都成功执行但返回 0 段文本（14s 全程静音），
    原实现用空列表的真值判断，误报成「ASR 全部后端不可用」。
    这里把「后端不可用」与「录音里没有语音」分开，纯函数便于单测。
    """
    if minimax_ok or gpu_ok:
        return (
            f"录音中未检测到可转写的语音（{audio_seconds:.1f}s，"
            "全程静音或麦克风未采集到声音），本场无法转写"
        )
    return "ASR 全部后端不可用（MiniMax + VibeVoice-7B），本场无法转写"


def _apply_text_corrections(text: str, corrections: dict) -> str:
    """对文本应用纠错映射"""
    for ck, cv in corrections.items():
        if ck in text:
            text = text.replace(ck, cv)
    return text


def _edit_distance(a: str, b: str) -> int:
    """Levenshtein 编辑距离（用于名字模糊匹配）"""
    la, lb = len(a), len(b)
    dp = list(range(lb + 1))
    for i in range(1, la + 1):
        prev = dp[0]
        dp[0] = i
        for j in range(1, lb + 1):
            temp = dp[j]
            dp[j] = min(
                prev + (0 if a[i - 1] == b[j - 1] else 1),
                dp[j] + 1,
                dp[j - 1] + 1,
            )
            prev = temp
    return dp[lb]


# 2026-08-04 Batch B-3: 持久化阶段记录的薄包装. 主流程仍由 update_progress 推 Redis 实时进度,
# 该函数仅写 DB; 失败 best-effort, 不抛错 (DB 异常不能影响主流程).
#
# 2026-10-13 修复 (类 20.220, 会议 256 验收): 本函数是**阶段跑完之后**才被调用的,
# 原来在这里现调 start_stage + finish_stage, 两次调用紧挨着, 中间只隔两次 DB round-trip
# ⇒ `latency_ms` 记的是**落库耗时**而不是阶段耗时。实测 downloading 18ms / transcribing 59ms /
# 声纹 4ms, 而真实耗时是 60s / 603s / 117s —— 拿它做耗时监控会得到完全错误的结论。
# 现在要求调用方在**阶段开工前**掐表 (`_stage_now()`, 与 service 同一个时钟) 并透传进来;
# 不传则退化成旧行为(仍可用于"我们只关心落库耗时"的场景)。
async def _fail_run_and_meeting(
    meeting_id: int,
    exc: BaseException,
    *,
    stage: str,
    attempt: int,
    push_progress: bool = True,
    finish_run: bool = True,
) -> None:
    """失败路径的唯一收尾入口 —— run / stage / meeting 全部经 owner 写。

    2026-12-05 之前失败路径自己开 engine/session 裸写 `run.overall_status`、
    `run.finished_at`、`run.metrics["error"]`，与 owner 的 `finish_run` 是两套逻辑
    （类 20.220：同一个字段两个写入方 ⇒ 形状漂移）。

    行为：
    1. 把该会议**最新一条 running 的 run** 收尾成 error（`error_summary` 写明阶段与第几次尝试）；
    2. 若该 run 里还有卡在 `started` 的阶段行，一并收尾成 error（否则永远卡住）；
    3. `meetings.status = "error"` + `error_reason`（让 `meeting_auto_recovery` 能接手）；
    4. 推 `DONE/error` 进度（可关）。
    """
    from app.config import settings
    from app.models.meeting import Meeting
    from app.models.meeting_processing import MeetingProcessingRun, MeetingProcessingStage
    from app.services.meeting_processing_service import MeetingProcessingService

    engine, session_factory = create_celery_engine_and_session()
    err_redis = None
    if push_progress:
        import redis.asyncio as aioredis

        err_redis = aioredis.from_url(settings.REDIS_URL, decode_responses=True)
    try:
        async with session_factory() as db2:
            owner = MeetingProcessingService(db2)
            reason = f"阶段 {stage} 第 {attempt} 次尝试失败: {type(exc).__name__}: {exc}"
            if finish_run:
                run_row = (await db2.execute(
                    select(MeetingProcessingRun)
                    .where(
                        MeetingProcessingRun.meeting_id == meeting_id,
                        MeetingProcessingRun.overall_status == "running",
                    )
                    .order_by(MeetingProcessingRun.id.desc())
                    .limit(1)
                )).scalar_one_or_none()
                if run_row:
                    # 卡在 started 的阶段行必须一起收尾（实测有 2 行自 2026-10-30 起卡住）
                    #
                    # ⚠️ 必须**显式查询**，不能用 `run_row.stages`：async session 里惰性关系
                    # 在属性访问时做同步 IO ⇒ `MissingGreenlet`（本仓已踩过同类坑）。
                    stuck_stages = (await db2.execute(
                        select(MeetingProcessingStage).where(
                            MeetingProcessingStage.run_id == run_row.id,
                            MeetingProcessingStage.status == "started",
                            MeetingProcessingStage.finished_at.is_(None),
                        )
                    )).scalars().all()
                    for st in stuck_stages:
                        await owner.finish_stage(st, status="error", error=exc)
                    await owner.fail_run(
                        run_row, reason,
                        metrics={"failed_stage": stage, "attempt": attempt},
                    )
                    logger.info(f"处理轮次 {run_row.id} 已收尾为 error")
                else:
                    logger.warning(
                        f"会议 {meeting_id} 失败但没有 running 的 run 可收尾（stage={stage}）"
                    )

            m2 = (await db2.execute(
                select(Meeting).where(Meeting.id == meeting_id)
            )).scalar_one_or_none()
            if m2:
                # 2026-12-05 修（审核 #2/#3）：**已经成功的会议不许被翻成 error**。
                # 两条会走到这里而会议其实已经完成的路径：
                #   ① 提交之后才失败的收尾步骤（推 DONE 进度 / 摘要 embedding / chunk 索引派发）；
                #   ② broker 按 visibility_timeout 重投递后的第二次执行（第一次早已成功）。
                # 旧实现无条件 `status = "error"` ⇒ 一次 Redis 抖动就把一场已完成的会议
                # 改成「处理失败」，而产物（转录/纪要）全都在库里。
                if m2.status in ("completed", "completed_with_warnings"):
                    logger.error(
                        f"会议 {meeting_id} 已是 {m2.status}，**不翻成 error**"
                        f"（收尾步骤失败: {type(exc).__name__}: {exc}）"
                    )
                else:
                    m2.status = "error"
                    # 2026-12-05 修（审核 #4）：`error_reason` 是**追加**不是覆盖。
                    # 覆盖会把 `meeting_auto_recovery.is_content_failure` 依赖的原文
                    # （如「未检测到可转写的语音」）整段换掉 ⇒ 自动恢复会去重跑一场
                    # 全程静音的会议（实测 309 一次白烧 29 分钟 GPU）。
                    prev = (m2.error_reason or "").strip()
                    now = f"阶段 {stage} 第 {attempt} 次尝试失败: {type(exc).__name__}: {exc}"[:500]
                    m2.error_reason = (f"{prev} | {now}" if prev else now)[:2000]
            await db2.commit()

        if push_progress and err_redis is not None:
            # 2026-08-04 P0: progress DONE 强制 status="done" 会覆盖 error,
            # 改为显式传 status="error", 让前端能看到真实失败.
            await update_progress(
                meeting_id, ProgressStage.DONE,
                detail=f"处理失败: {str(exc)[:80]}",
                status="error",
                redis_override=err_redis,
            )
    finally:
        if err_redis is not None:
            try:
                await err_redis.aclose()
            except Exception:
                pass
        try:
            await engine.dispose()
        except Exception:
            pass


async def _retry_or_fail(task, meeting_id: int, exc: BaseException) -> None:
    """瞬时错误的重试入口 —— **先收尾当前 run，再让 Retry 穿过任务级 handler**。

    2026-12-05 之前的两处缺陷（worker 日志实证 `后处理瞬时错误` 0 次）：
    ① `raise self.retry(...)` 抛出的 `Retry` 被**任务级** `except Exception` 接住
       ⇒ 推一个 error 进度 + `return {"status": "error"}` ⇒ Celery 记 SUCCESS、
       run 停在 running、会议停在 processing；
    ② 重试耗尽的分支 `except self.MaxRetriesExceededError` 是死代码 ——
       `Task.retry(exc=e)` 次数用尽时 `raise_with_context(exc)` 重抛**原始异常**。

    现在的行为（对应主指挥批准的设计 §2）：
    * **每次**瞬时失败都先把当前 run 收尾成 error（原因写明第几次重试），
      会议**保持 processing** —— 下一轮重试会另起一条 run；
    * 次数没用尽 ⇒ `raise task.retry(exc=exc, countdown=60)`，`Retry` 一路穿到
      任务级 `except Retry: raise`，由 Celery 重新调度（**沿用同一个 task id**，
      `trace.build_tracer` 的 `except Retry` 分支实测）；
    * 次数用尽 ⇒ `task.retry` 抛**原始异常** ⇒ 本函数不再捕获，交给调用方走永久错误路径
      （收尾 run + 会议 error + 推进度 + raise，让 Celery 记 FAILURE）。

    ⚠️ 收割器不能把「已排期重试」当死任务：重试期间结果后端的状态是 `RETRY`
    （`mark_as_retry`），且 `celery-task-meta-<task_id>` 仍存在 ⇒ 见
    `meeting_run_reaper.evaluate_liveness`。

    ⚠️ 2026-12-05 修（审核 #5）：**重试的每一轮都会新建一条 run**，而
    `meeting_auto_recovery` 的重试上限是数 `meeting_processing_runs` 的**行数**
    （`MAX_RUNS=3`）。于是一次派发内的 `max_retries=3` 能让行数到 4 ⇒ 会议落 error
    之后自动恢复**永久跳过**它（实测 259 有 22 条 run、246 有 14 条）。
    「派发次数」与「run 行数」被耦合成了同一个计数。
    ⇒ 本函数在重试前把这一轮的 run 标记为 `retry_scheduled`，
    `meeting_auto_recovery` 数行数时**跳过**这类行（见 `count_real_runs`）。
    """
    from app.models.meeting_processing import MeetingProcessingRun, MeetingProcessingStage
    from app.services.meeting_processing_service import MeetingProcessingService

    retries = getattr(task.request, "retries", 0)
    engine, session_factory = create_celery_engine_and_session()
    try:
        async with session_factory() as db:
            owner = MeetingProcessingService(db)
            run_row = (await db.execute(
                select(MeetingProcessingRun)
                .where(
                    MeetingProcessingRun.meeting_id == meeting_id,
                    MeetingProcessingRun.overall_status == "running",
                )
                .order_by(MeetingProcessingRun.id.desc())
                .limit(1)
            )).scalar_one_or_none()
            if run_row:
                # 显式查询，不用 `run_row.stages`（async 惰性关系 ⇒ MissingGreenlet）
                stuck_stages = (await db.execute(
                    select(MeetingProcessingStage).where(
                        MeetingProcessingStage.run_id == run_row.id,
                        MeetingProcessingStage.status == "started",
                        MeetingProcessingStage.finished_at.is_(None),
                    )
                )).scalars().all()
                for st in stuck_stages:
                    await owner.finish_stage(
                        st, status="retry", error=exc, retryable=True,
                    )
                await owner.fail_run(
                    run_row,
                    f"瞬时错误，准备第 {retries + 1} 次重试: {type(exc).__name__}: {exc}",
                    metrics={"retry_scheduled": True, "retry_attempt": retries + 1},
                )
            # 会议**保持 processing** —— 还有重试在路上（不能置 error，
            # 否则 auto_recovery 会把它当成"可恢复失败"再派发一次，双重处理）。
            await db.commit()
    finally:
        try:
            await engine.dispose()
        except Exception:
            pass

    # 次数用尽时 `retry(exc=...)` 抛的是**原始异常**，这里不捕获 ——
    # 让它冒到 `_run()` 的 except 里走永久错误路径。
    raise task.retry(exc=exc, countdown=RETRY_COUNTDOWN_SEC)


async def _persist_stage(proc_svc, run, stage_name: str, status: str, *, error=None, metrics=None,
                          started_at=None):
    try:
        stage_row = await proc_svc.start_stage(run, stage_name, started_at=started_at)
        await proc_svc.finish_stage(
            stage_row, status=status, error=error, metrics=metrics,
        )
        await proc_svc.db.commit()
    except Exception as e:
        logger.warning(f"持久化阶段 {stage_name}/{status} 失败: {e}")


@celery_app.task(bind=True, max_retries=3, default_retry_delay=60)
def post_meeting_process(self, meeting_id: int):
    """
    Celery 任务：6 阶段离线后处理

    阶段 4 修复（2026-06-12）：阶段 0/1-5 失败时真实调用 self.retry()
    让 Celery 真正重试（之前 max_retries 形同虚设，失败直接落 error）。

    2026-08-04 Batch B-3: 持久化阶段记录 (DB) + 与 Redis 实时进度协同.
    """
    logger.info(f"开始后处理: meeting_id={meeting_id}")

    async def _run():
        import redis.asyncio as aioredis
        from app.config import settings
        redis_client = aioredis.from_url(settings.REDIS_URL, decode_responses=True)
        engine, session_factory = create_celery_engine_and_session()

        async with session_factory() as db:
            from app.models.meeting import Meeting
            result = await db.execute(select(Meeting).where(Meeting.id == meeting_id))
            meeting = result.scalar_one_or_none()
            if not meeting:
                logger.error(f"会议不存在: {meeting_id}")
                return

            # 2026-12-05 修（审核 #1 同族）：**重投递不再重跑整条流水线**。
            # 见 `is_already_finished` 的说明：acks_late + visibility_timeout 会让
            # 「已提交成功但没 ack」的任务 6 小时后被同一个 task_id 再执行一次。
            # 旧实现照跑 ⇒ 双倍 GPU + 用新结果覆盖已落库的转录/纪要。
            if is_already_finished(meeting.status):
                logger.warning(
                    f"会议 {meeting_id} 已是 {meeting.status}（流水线跑完过），"
                    f"本次执行（task_id={getattr(self.request, 'id', None)}, "
                    f"retries={getattr(self.request, 'retries', 0)}）判定为 broker 重投递，"
                    "直接跳过 —— 不建 run、不重跑"
                )
                return {"status": "skipped", "reason": "already_finished"}

            # 2026-08-04 Batch B-3: 持久化阶段记录 (DB, 与 Redis 实时进度协同)
            from app.services.meeting_processing_service import MeetingProcessingService
            # 类 20.220: latency_ms 要记真实阶段耗时, 各阶段开工前必须掐表。
            # 直接复用 service 的 _now() (naive UTC), 避免两处时钟各自漂移 (类 20.221)。
            from app.services.meeting_processing_service import _now as _stage_now
            proc_svc = MeetingProcessingService(db)
            run = await proc_svc.start_run(
                meeting_id,
                task_id=getattr(self.request, "id", None),
                trigger="initial",
                requested_stages=[
                    "downloading_audio", "transcribing", "identifying_speakers",
                    "ai_polish", "generating_analysis", "creating_tasks",
                    "storing_results", "done",
                ],
            )

            # 提交点：`meeting.status = final_status` 那次 commit 之后置 True。
            # 之后任何失败都**不能**再走 `_retry_or_fail`（重试 = 整条流水线重跑一遍）。
            committed = False
            try:
                # ===== 阶段 0: 下载音频 + VAD 分段 =====
                await update_progress(meeting_id, ProgressStage.DOWNLOADING_AUDIO, detail="下载音频并转码", redis_override=redis_client)
                _t_stage_download = _stage_now()  # 类 20.220: 阶段真实开工时刻
                from app.services.audio_processor import audio_processor
                from app.services.file_service import file_service

                audio_data = await file_service.download_file(meeting.audio_url)
                if not audio_data:
                    raise ValueError("音频文件下载失败")

                audio_pcm, segments, sample_rate = await audio_processor.convert_and_segment(audio_data)
                logger.info(f"音频转码+VAD 分段完成: {len(segments)} 段, 总时长 {len(audio_pcm)/sample_rate:.1f}s")
                # 2026-09-16: 取音频证据（长空窗分类），供质量门禁判"长间隔是真实静音
                # 还是漏抓"。见 audio_processor._rescue_low_energy_windows 注释。
                gap_evidence = dict(getattr(audio_processor, "last_segment_report", None) or {})
                if gap_evidence:
                    logger.info(
                        f"音频证据: 长空窗 {gap_evidence.get('long_gap_count')} 个, "
                        f"其中语音样 {gap_evidence.get('speech_like_gap_count')} 个, "
                        f"地板 {gap_evidence.get('floor_db')}dB"
                    )
                await _persist_stage(proc_svc, run, "downloading_audio", "success", started_at=_t_stage_download, metrics={"segment_count": len(segments), "media_seconds": round(len(audio_pcm)/sample_rate, 2), "audio_gap_evidence": gap_evidence})

                # ===== 阶段 1: ASR 转写 =====
                _t_stage_transcribe = _stage_now()  # 类 20.220: 两条后端共用同一开工时刻
                from app.config import settings as _settings
                audio_total_sec = len(audio_pcm) / sample_rate
                minimax_segments = None
                gpu_segments = None
                # 2026-12-01 会议297：用「后端是否成功执行」与「有没有文本」两个维度
                # 分别判定。空列表是**成功但无语音**，不等于后端不可用。
                minimax_ok = False
                gpu_ok = False

                # 2026-11-17 主拍: MiniMax asr-1.0 为主力; 失败/未配 key 时
                # **只回退 VibeVoice-7B**（这次被替换下来的本地主力）。
                if _settings.MEETING_ASR_BACKEND == "minimax":
                    try:
                        from app.services.minimax_asr_service import transcribe_full_audio
                        await update_progress(
                            meeting_id, ProgressStage.TRANSCRIBING,
                            detail=f"MiniMax 云端转写 ({audio_total_sec:.0f}s, ≤480s/片)",
                            redis_override=redis_client)
                        # 2026-11-17 主拍: 优先 **VAD 分段**模式 —— 时间戳是声学边界,
                        # 声纹能正常切音频 (片级模式下 259 实测未识别 45.1% vs 2.9%)。
                        # 没有 VAD 段时才回退 480s 片级模式。
                        if segments:
                            from app.services.minimax_asr_service import transcribe_segments
                            minimax_segments, mm_meta = await transcribe_segments(
                                segments, sample_rate=sample_rate,
                                on_progress=lambda d, t: (
                                    logger.info(f"  [minimax-asr] seg {d}/{t}")
                                    if d % 50 == 0 or d == t else None))
                        else:
                            # ⚠️ 传 float32 数组, 不传 .tobytes() —— 按 int16 解释会得到噪声
                            # (2026-11-17 会议 259 实测: 15 片全返回空文本)
                            minimax_segments, mm_meta = await transcribe_full_audio(
                                audio_pcm,
                                sample_rate=sample_rate, language="zh",
                                on_clip_done=lambda d, t: logger.info(f"  [minimax-asr] clip {d}/{t}"))
                        minimax_ok = True
                        logger.info(
                            f"[minimax-asr] {mm_meta['clips']} 片, {len(minimax_segments)} 段文本, "
                            f"{mm_meta['elapsed_sec']}s, last_err={mm_meta.get('last_error')}")
                    except Exception as mm_err:
                        logger.warning(
                            f"MiniMax ASR 链路失败, 回退 VibeVoice-7B: "
                            f"{type(mm_err).__name__}: {mm_err}")
                        minimax_segments = None

                # 唯一回退: VibeVoice-7B（被替换下来的本地主力）。
                # 不再走 SenseVoice —— 2026-11-17 主拍「回退只保留一个」。
                if not minimax_segments and _settings.GPU_ASR_ENABLED:
                    try:
                        from app.services.gpu_asr_client import get_gpu_asr_client
                        gpu_client = get_gpu_asr_client()
                        if await gpu_client.healthy():
                            await update_progress(
                                meeting_id, ProgressStage.TRANSCRIBING,
                                detail=f"回退 GPU 7B 转写整场会议 ({audio_total_sec:.0f}s)",
                                redis_override=redis_client)
                            gpu_segments = await asyncio.wait_for(
                                gpu_client.transcribe_meeting(
                                    audio_pcm, sr=sample_rate, meeting_id=meeting_id,
                                    progress_cb=lambda msg: logger.info(f"  [gpu-asr] {msg}")),
                                timeout=_settings.GPU_ASR_TIMEOUT)
                            gpu_ok = True
                            logger.info(
                                f"GPU 7B 回退转写完成: {len(gpu_segments or [])} 段")
                        else:
                            logger.error(
                                f"MiniMax 失败且 GPU ASR 不可用 "
                                f"({getattr(gpu_client, 'health_detail', 'unknown')})")
                    except Exception as gpu_err:
                        logger.error(
                            f"GPU 7B 回退也失败: {type(gpu_err).__name__}: {gpu_err}")
                        gpu_segments = None

                transcript_segments = []
                # 2026-11-17 主拍: 回退只保留**一个** —— MiniMax 失败 ⇒ VibeVoice-7B
                # （被替换下来的本地主力）。SenseVoice 已退出会议链路。
                if minimax_segments:
                    # MiniMax 按切片返回整段文本, 时间戳为切片边界; 每片一段
                    for s in minimax_segments:
                        if (s.get("text") or "").strip():
                            transcript_segments.append({
                                "text": s["text"].strip(),
                                "start": s["start"],
                                "end": s["end"],
                                "speaker_label": (
                                    f"seg_{s.get('idx', 0)}" if s.get("time_precision") == "vad"
                                    else f"clip_{s.get('clip', 0)}"
                                ),
                                # vad = 声学边界(质量门正常判覆盖率/空档);
                                # clip = 480s 片边界(判据失真, 质量门跳过并记 warn)
                                "time_precision": s.get("time_precision", "clip"),
                            })
                elif gpu_segments:
                    # 7B 自带时间戳与说话人标签; 后续声纹聚类照常复用
                    for s in gpu_segments:
                        if (s.get("content") or "").strip():
                            transcript_segments.append({
                                "text": s["content"].strip(),
                                "start": round(s["start"], 2),
                                "end": round(s["end"], 2),
                                "speaker_label": s.get("speaker_label") or "gpu_unknown",
                            })
                else:
                    # 2026-12-01 会议297：必须区分两种「0 段文本」——
                    #   ① 后端**不可用**（异常/未配 key/不健康）：fail loud
                    #   ② 后端**成功执行**但整段音频没有语音（静音/麦克风没采到）：
                    #      报明确的「未检测到语音」，不要误报成后端故障。
                    raise RuntimeError(
                        _asr_failure_reason(minimax_ok, gpu_ok, audio_total_sec)
                    )

                _mm_mode = (mm_meta or {}).get("mode", "clip") if minimax_segments else None
                backend_tag = (
                    f"minimax-asr-1.0-{_mm_mode}" if minimax_segments
                    else "gpu-vibevoice-7b"
                )
                logger.info(f"ASR 转写完成 [{backend_tag}]: {len(transcript_segments)} 段有文本")
                await _persist_stage(proc_svc, run, "transcribing", "success", started_at=_t_stage_transcribe, metrics={"backend": backend_tag, "raw_segments": len(segments), "with_text": len(transcript_segments)})

                # ===== 阶段 1.3: 语义断句（基于规则的对话切换检测） =====
                import re

                # 检测对话切换的模式：
                # 1. 问答模式：第一个问号/感叹号后可能是不同人
                # 2. 转折词："不过"、"但是"、"可"、"那"等开头可能是不同人
                # 3. 回应词："嗯嗯"、"好的"、"行"开头可能是不同人
                SPEAKER_CUT_PATTERNS = [
                    (r'(?<=[？?!！。])\s*(?!.*[？?!！。])(.+$)', '问答切分'),
                    (r'(?<=[。])\s*(?=那[你我他她])', '转折切分'),
                    (r'(?<=[。])\s*(?=好的|嗯|行|对|是的)', '回应切分'),
                    (r'(?<=[。])\s*(?=不过|但是|可|所以|那)', '转折切分'),
                ]

                def _split_by_semantics(text: str, segment_start: float, segment_end: float, seg_index: int) -> list:
                    """基于规则的语义断句：检测对话切换点"""
                    # 模式1：问答 - 最后一个？或！后拆开
                    # 找最后一个问号（"怎么了？"）
                    last_q = max(text.rfind('？'), text.rfind('?'))
                    last_excl = max(text.rfind('！'), text.rfind('!'))

                    # 如果有问号且有后续内容，在问号后切分
                    cut_positions = []
                    if last_q >= 0 and last_q < len(text) - 3:
                        # 问号后面有内容，可能是回答
                        after_q = text[last_q + 1:].strip()
                        if after_q and len(after_q) >= 3:
                            cut_positions.append(last_q + 1)
                    if last_excl >= 0 and last_excl < len(text) - 3:
                        after_ex = text[last_excl + 1:].strip()
                        if after_ex and len(after_ex) >= 3:
                            cut_positions.append(last_excl + 1)

                    # 模式2：检测"好的"、"那"、"嗯"等开头的切换
                    for m in re.finditer(r'[。]?(好的|嗯嗯|行吧|那[你我他她]|不过|但是|可问题是|所以)', text):
                        pos = m.start() + (1 if text[m.start()] == '。' else 0)
                        if pos > 3 and pos not in cut_positions:  # 不在开头
                            cut_positions.append(pos)

                    if not cut_positions:
                        return [{"text": text, "start": segment_start, "end": segment_end,
                                 "speaker_label": f"speaker_{seg_index}"}]

                    # 排序切分点
                    cut_positions = sorted(set(cut_positions))
                    # 过滤太近的切分点（< 5 字间隔）
                    filtered = []
                    prev = -100
                    for pos in cut_positions:
                        if pos - prev >= 5:
                            filtered.append(pos)
                            prev = pos

                    if not filtered:
                        return [{"text": text, "start": segment_start, "end": segment_end,
                                 "speaker_label": f"speaker_{seg_index}"}]

                    # 按切分点拆分
                    parts = []
                    last_cut = 0
                    for cut in filtered:
                        part_text = text[last_cut:cut].strip()
                        if part_text:
                            parts.append(part_text)
                        last_cut = cut
                    part_text = text[last_cut:].strip()
                    if part_text:
                        parts.append(part_text)

                    if len(parts) <= 1:
                        return [{"text": text, "start": segment_start, "end": segment_end,
                                 "speaker_label": f"speaker_{seg_index}"}]

                    total_len = sum(len(p) for p in parts)
                    result = []
                    current_start = segment_start
                    for i, part in enumerate(parts):
                        ratio = len(part) / total_len if total_len > 0 else 0
                        dur = (segment_end - segment_start) * ratio
                        result.append({
                            "text": part,
                            "start": round(current_start, 2),
                            "end": round(current_start + dur, 2),
                            "speaker_label": f"speaker_{seg_index}_{i}",
                        })
                        current_start += dur
                    return result

                semantic_split_segments = []
                for i, seg in enumerate(transcript_segments):
                    text = seg["text"]
                    if len(text) <= 15:
                        semantic_split_segments.append(seg)
                        continue
                    parts = _split_by_semantics(text, seg["start"], seg["end"], i)
                    if len(parts) > 1:
                        logger.debug(f"语义断句: [{seg['start']:.1f}-{seg['end']:.1f}s] {len(text)}字→{len(parts)}段")
                    semantic_split_segments.extend(parts)

                if len(semantic_split_segments) > len(transcript_segments):
                    logger.info(f"语义断句: {len(transcript_segments)}→{len(semantic_split_segments)} 段")
                    transcript_segments = semantic_split_segments

                # ===== 阶段 1.5: ASR 文本纠错 =====
                TEXT_CORRECTIONS = {
                    "小七助手": "小气助手",
                    "小西助手": "小气助手",
                    "小汽助手": "小气助手",
                    "小器助手": "小气助手",
                    "小气驻守": "小气助手",
                    "小七驻守": "小气助手",
                    "约纳米气泡": "微纳米气泡",
                    "拆GPT": "ChatGPT",
                    "多通科": "杜同贺",
                    "宋阳": "宋洋",
                    "纬纳米气泡": "微纳米气泡",
                    "臭氧纬纳米": "臭氧微纳米",
                }
                for ck, cv in TEXT_CORRECTIONS.items():
                    for seg in transcript_segments:
                        if ck in seg["text"]:
                            seg["text"] = seg["text"].replace(ck, cv)

                # ===== 阶段 2: 发言人分离（声纹 + 停顿 + 内容） =====
                await update_progress(meeting_id, ProgressStage.IDENTIFYING_SPEAKERS, detail="识别发言人", redis_override=redis_client)
                _t_stage_speakers = _stage_now()  # 类 20.220: 阶段真实开工时刻
                from app.services.voiceprint_service import VoiceprintService
                from app.services.speaker_assignment import (
                    SpeakerMatch,
                    correct_speaker_name,
                    cosine_similarity,
                    finalize_cluster_speakers,
                    should_force_split,
                )
                import torch

                vp_service = VoiceprintService()
                speaker_mapping = {}
                speaker_assignment_result = None

                # 2.1 对长段音频做细粒度 VAD，检测发言人切换点
                def _detect_speaker_changes(audio: np.ndarray, sr: int, min_gap_sec: float = 0.4) -> list[tuple[int, int]]:
                    """检测音频中的发言人切换点（基于停顿）
                    返回 [(start_sample, end_sample), ...] 的语音片段列表"""
                    audio_tensor = torch.from_numpy(audio.copy())
                    try:
                        vad_model, vad_utils = torch.hub.load(
                            repo_or_dir="snakers4/silero-vad", model="silero_vad",
                            source="local", force_reload=False, trust_repo=True,
                        )
                        get_timestamps = vad_utils[0]
                        speeches = get_timestamps(
                            audio_tensor, vad_model, threshold=0.5,
                            min_speech_duration_ms=300, min_silence_duration_ms=200,
                            return_seconds=False, sampling_rate=sr,
                        )
                    except Exception:
                        # VAD 失败时回退：整段作为一个片段
                        return [(0, len(audio))]

                    if not speeches:
                        return [(0, len(audio))]

                    # 基于停顿切分（间隔 >= min_gap_sec 视为发言人可能切换）
                    result = []
                    for seg in speeches:
                        start, end = seg["start"], seg["end"]
                        if result and (start - result[-1][1]) >= sr * min_gap_sec:
                            # 停顿足够长，可能是发言人切换
                            result.append((start, end))
                        elif result:
                            # 停顿短，合并到上一段
                            result[-1] = (result[-1][0], end)
                        else:
                            result.append((start, end))
                    return result

                # 2.2 对所有转录段提取声纹 embedding（GPU batch 加速）
                # 2026-06-18 优化：3368 段 CPU 串行要 84 分钟，GPU batch=32 几秒搞定
                seg_audios = []  # 与 transcript_segments 等长，None 表示跳过
                for seg in transcript_segments:
                    start_sample = int(seg["start"] * sample_rate)
                    end_sample = int(seg["end"] * sample_rate)
                    seg_audio = audio_pcm[start_sample:end_sample]
                    if len(seg_audio) < sample_rate * 0.5:
                        seg_audios.append(None)
                    else:
                        seg_audios.append(seg_audio)

                # 一次性 batch 推理
                logger.info(f"开始批量声纹提取：{len(seg_audios)} 段")
                seg_embeddings = vp_service.batch_extract_embeddings(
                    seg_audios, batch_size=32
                )
                logger.info(f"批量声纹提取完成：{sum(1 for e in seg_embeddings if e is not None)} 段有效")

                # 2.3 统一聚类所有段的声纹（v2026-06-27 改进：用 smart_select_k 选最优 K）
                from collections import Counter
                from app.services.voiceprint_voting import smart_select_k

                # 注意: ctx_names 在 line 472 才定义（python 闭包 lazy 求值）
                # 这里只能用常数 3 作为 n_expected 默认值
                n_expected = 3
                logger.info(f"v2026-06-27 smart_select_k 启动, n_expected={n_expected}")

                labels, optimal_k, opt_score, all_scores = smart_select_k(
                    seg_embs=seg_embeddings,
                    n_expected=n_expected,
                    min_k=2,
                    max_k=8,
                )
                logger.info(
                    f"smart_select_k 选定 K={optimal_k} (composite={opt_score:.3f}, n_expected={n_expected})"
                )

                clusters = list(labels)
                unique_clusters = sorted(set(c for c in clusters if c >= 0))

                # 用均值 + L2 normalize 作 cluster_center（更鲁棒）
                cluster_centers = [None] * (max(unique_clusters) + 1) if unique_clusters else []
                cluster_representatives = [None] * (max(unique_clusters) + 1) if unique_clusters else []
                for cid in unique_clusters:
                    members = [seg_embeddings[i] for i in range(len(seg_embeddings)) if clusters[i] == cid]
                    valid_members = [m for m in members if m is not None and not np.all(np.array(m) == 0)]
                    if valid_members:
                        center = np.mean(valid_members, axis=0)
                        norm = np.linalg.norm(center)
                        if norm > 0:
                            center = center / norm
                        cluster_centers[cid] = center
                        cluster_representatives[cid] = valid_members[0]

                # 2.4 识别每个段落的发言人（用声纹查询，不依赖聚类）
                unique_clusters = set(c for c in clusters if c >= 0)
                seg_names = []
                # 2026-10-14: 人工听辨裁决优先 (迁移 146)。
                # 命中 meeting_speaker_adjudications 的段直接采用裁决结果, 不再过声纹匹配 ——
                # 同音色的段 (实测会议 256 有 51 段距赵航佳质心仅 0.07-0.33, 阈值 0.65)
                # 算法改不动, 重跑会把裁决判回去。裁决表绑定音频时间区间, 转录重建也不丢。
                from app.services.speaker_adjudication_service import build_resolver
                adjudicator = await build_resolver(db, meeting_id)
                if len(adjudicator):
                    logger.info(
                        "说话人识别: 命中 %d 条人工裁决, 命中区间跳过声纹匹配" % len(adjudicator)
                    )
                # 2026-10-31 [迁移 148]: **簇级命名裁决** (粒度=簇, 独立表)。
                # 段级裁决优先, 簇级只填段级没覆盖的段 (裁决更细 ⇒ 优先, 类 20.244)。
                # 表为空时 cluster_resolver.lookup 恒 None ⇒ 生产行为零变化。
                from app.services.cluster_naming_service import (
                    build_cluster_resolver,
                    build_combined_resolver,
                )
                cluster_resolver = await build_cluster_resolver(db, meeting_id)
                if len(cluster_resolver):
                    logger.info(
                        "说话人识别: 命中 %d 条簇级命名裁决(迁移148), 段级优先" % len(cluster_resolver)
                    )
                adjudicator = build_combined_resolver(adjudicator, cluster_resolver)
                adjudicated = 0
                # 先为每个段单独识别
                for i, seg in enumerate(transcript_segments):
                    if clusters[i] < 0:
                        seg_names.append("发言人?")
                        continue
                    decided = adjudicator.lookup(seg.get("start"), seg.get("end"))
                    if decided:
                        seg_names.append(decided)
                        adjudicated += 1
                        continue
                    # 用原始音频段做识别（不是 embedding）
                    # 2026-09-07: identify_speaker → identify_speaker_anchored
                    # (只与已确认 anchor 比较, 杜绝未确认/污染向量造成的误认)
                    start_sample = int(seg["start"] * sample_rate)
                    end_sample = int(seg["end"] * sample_rate)
                    seg_audio = audio_pcm[start_sample:end_sample]
                    if len(seg_audio) < sample_rate * 0.5:
                        seg_names.append(None)
                        continue
                    name, member_id, conf = await vp_service.identify_speaker_anchored(db, seg_audio)
                    if name and conf > 0.35:
                        seg_names.append(name)
                    else:
                        seg_names.append(None)  # 暂时留空，后面统一处理
                if adjudicated:
                    logger.info("说话人识别: %d 段采用人工裁决结果" % adjudicated)

                # 2.4.5 兜底：聚类数=1 但有多个明显不同的说话模式时强制分裂
                if len(unique_clusters) == 1 and len(seg_embeddings) >= 3:
                    # 计算段间声纹相似度统计
                    sims = []
                    for i in range(len(seg_embeddings)):
                        for j in range(i+1, len(seg_embeddings)):
                            if seg_embeddings[i] is not None and seg_embeddings[j] is not None:
                                sims.append(cosine_similarity(seg_embeddings[i], seg_embeddings[j]))
                    if sims:
                        import statistics
                        mean_sim = statistics.mean(sims)
                        std_sim = statistics.stdev(sims) if len(sims) > 1 else 0
                        max_sim = max(sims)
                        min_sim = min(sims)
                        logger.info(f"聚类统计: 平均={mean_sim:.3f}, 标准差={std_sim:.3f}, max={max_sim:.3f}, min={min_sim:.3f}")

                        # 标准差大说明确实有不同说话人
                        if should_force_split(seg_embeddings):
                            logger.info(f"检测到声纹分布发散（标准差={std_sim:.3f}），强制分裂聚类")
                            # 用 KMeans 硬分 2 聚类
                            from sklearn.cluster import KMeans
                            valid_embs = np.array([e for e in seg_embeddings if e is not None])
                            if len(valid_embs) >= 2:
                                km = KMeans(n_clusters=2, random_state=42, n_init=10).fit(valid_embs)
                                # 重新赋值 clusters
                                idx = 0
                                new_clusters = list(clusters)
                                for i in range(len(seg_embeddings)):
                                    if seg_embeddings[i] is not None:
                                        new_clusters[i] = int(km.labels_[idx])
                                        idx += 1
                                clusters = new_clusters
                                # 重置聚类中心和代表
                                valid_cids = sorted(cid for cid in set(clusters) if cid >= 0)
                                cluster_centers = [None] * (max(valid_cids) + 1)
                                cluster_representatives = [None] * (max(valid_cids) + 1)
                                for cid in valid_cids:
                                    members = [seg_embeddings[i] for i in range(len(seg_embeddings)) if clusters[i] == cid]
                                    if members:
                                        cluster_centers[cid] = members[0]
                                        cluster_representatives[cid] = members[0]
                                logger.info(f"强制分裂后: 聚类数={len(valid_cids)}")
                                # 同步重新识别（用更新后的聚类数）
                                seg_names = []
                                for i, seg in enumerate(transcript_segments):
                                    if clusters[i] < 0:
                                        seg_names.append("发言人?")
                                        continue
                                    start_sample = int(seg["start"] * sample_rate)
                                    end_sample = int(seg["end"] * sample_rate)
                                    seg_audio = audio_pcm[start_sample:end_sample]
                                    if len(seg_audio) < sample_rate * 0.5:
                                        seg_names.append(None)
                                        continue
                                    name, member_id, conf = await vp_service.identify_speaker_anchored(db, seg_audio)
                                    if name and conf > 0.35:
                                        seg_names.append(name)
                                    else:
                                        seg_names.append(None)

                                # 2.4.6 立即把 seg["speaker"] 也更新到分裂后聚类
                                for i, seg in enumerate(transcript_segments):
                                    if clusters[i] >= 0 and i < len(seg_names) and seg_names[i]:
                                        seg["speaker"] = seg_names[i]

                # 2.5 聚类 + 声纹结果协调
                unique_clusters = sorted(set(c for c in clusters if c >= 0))
                cluster_votes = {
                    cid: [
                        seg_names[i] for i in range(len(transcript_segments))
                        if clusters[i] == cid and seg_names[i] is not None
                    ]
                    for cid in unique_clusters
                }
                representative_matches = {}
                for cid in unique_clusters:
                    if cid >= len(cluster_representatives) or cluster_representatives[cid] is None:
                        continue
                    name, member_id, conf = await vp_service.identify_speaker_by_embedding(
                        db, cluster_representatives[cid]
                    )
                    representative_matches[cid] = SpeakerMatch(name=name, member_id=member_id, confidence=conf)

                # 2026-06-26 优化: 加载 context (summary + history) 提升 vote 准确率
                from app.services.voiceprint_voting import (
                    extract_context_speakers, resolve_context_to_names,
                    get_recent_meeting_speakers,
                )
                ctx_raw = extract_context_speakers(meeting)
                ctx_names = await resolve_context_to_names(ctx_raw, db) if ctx_raw else set()
                history_ctx = await get_recent_meeting_speakers(meeting_id, db, lookback_count=10, lookback_days=90)
                if history_ctx:
                    ctx_names = ctx_names | history_ctx
                if ctx_names:
                    logger.info(f"[vote] 用 context 过滤 enrolled: {ctx_names}")

                # 2026-06-26 优化: 用新 vote_with_quality_gates 替代 finalize_cluster_speakers
                # 加载 enrolled 4-tuple (含 sample_count)
                from app.models.member import Member
                # 注: select 已在模块顶部 (line 22) 导入, 这里**不要**重复 from sqlalchemy import select
                # 否则 Python 把 select 当函数局部变量, line 89 select(Meeting) 会报 UnboundLocalError
                enrolled_result = await db.execute(
                    select(Member).where(Member.voice_embedding.isnot(None))
                )
                enrolled_members = enrolled_result.scalars().all()
                enrolled = [
                    (m.id, m.name, np.array(m.voice_embedding, dtype=np.float32), m.voice_sample_count or 1)
                    for m in enrolled_members if m.voice_embedding is not None
                ]
                if ctx_names:
                    enrolled_filtered = [e for e in enrolled if e[1] in ctx_names]
                    if enrolled_filtered:
                        enrolled = enrolled_filtered

                # 构造 seg_embs (从 cluster_representatives 推, 不全精度但够 vote)
                # 实际是: 每段 embedding 已经在 seg_embeddings 里, 直接用
                from app.services.voiceprint_voting import vote_with_quality_gates
                # 段级 vote (cluster 内每段 vs enrolled 找最近邻) 用 vote_with_quality_gates
                # labels = clusters
                cluster_names_v2 = vote_with_quality_gates(
                    seg_embeddings, clusters, enrolled,
                    context_names=None,  # 已经手动过滤 enrolled
                    center_dist_threshold=0.75, min_votes=3, votes_ratio_threshold=0.30,
                )
                # 合并 representative_matches (如果 v2 没找到但 representative 有)
                for cid, match in representative_matches.items():
                    if cid in cluster_names_v2 and cluster_names_v2[cid][0] is None and match.name and match.confidence > 0.35:
                        cluster_names_v2[cid] = (match.name, match.confidence, 1, sum(1 for c in clusters if c == cid))
                # 兼容旧逻辑
                speaker_assignment_result = finalize_cluster_speakers(
                    cluster_ids=unique_clusters,
                    cluster_votes=cluster_votes,
                    representative_matches=representative_matches,
                )
                # 优先用 v2 结果, fallback 旧结果
                cluster_to_name = {}
                for cid in unique_clusters:
                    v2 = cluster_names_v2.get(cid, (None, 0.0, 0, 0))
                    if v2[0]:
                        cluster_to_name[cid] = v2[0]
                    else:
                        cluster_to_name[cid] = speaker_assignment_result.cluster_to_name.get(cid, f"发言人{chr(65+cid)}")
                known_names_set = {
                    name for name in cluster_to_name.values()
                    if name and not name.startswith("发言人")
                }

                logger.info(f"聚类调试: 聚类数={len(unique_clusters)}, 标签={cluster_to_name}")
                if speaker_assignment_result.ambiguous_clusters:
                    logger.warning(
                        "声纹存在歧义聚类: %s",
                        speaker_assignment_result.ambiguous_clusters,
                    )

                # 2.9 分配发言人到每个段
                # 2026-10-30: **人工裁决逐段优先于聚类投票** ——
                # 裁决表的语义就是「重跑说话人识别时直接采用裁决结果, 不再过声纹匹配」
                # (speaker_adjudication_service 的 docstring 原文)。
                # 原实现在**逐段识别**时跳过了裁决段, 但最终标签由 v2 聚类投票
                # (原始 embedding 直接投票) 决定, 且 v2 优先于逐段结果
                # ⇒ 裁决实际从未生效, 重跑会把裁决判回去 (类 20.220 的老问题,
                #    2026-10-30 实测确认: 会议 256 的 51 条裁决全部挡不住)。
                # ⇒ 现在在**最终赋值**处再查一次裁决, 裁决赢。
                adjudicated_final = 0
                for i, seg in enumerate(transcript_segments):
                    decided = adjudicator.lookup(seg.get("start"), seg.get("end"))
                    if decided:
                        seg["speaker"] = decided
                        speaker_mapping[seg.get("speaker_label", f"speaker_{i}")] = decided
                        adjudicated_final += 1
                        continue
                    if clusters[i] >= 0:
                        seg["speaker"] = cluster_to_name[clusters[i]]
                        if not seg["speaker"].startswith("发言人"):
                            speaker_mapping[seg.get("speaker_label", f"speaker_{i}")] = seg["speaker"]
                    else:
                        seg["speaker"] = "发言人?"
                if adjudicated_final:
                    logger.info(
                        "说话人最终赋值: %d 段采用人工裁决(优先于聚类投票)" % adjudicated_final
                    )

                logger.info(f"声纹聚类完成 (v2 优化): {len(known_names_set)} 位发言人, 已知={[n for n in known_names_set if not n.startswith('发言人')]}")

                # 后处理：统计确认
                speaker_set = set(seg.get("speaker", "?") for seg in transcript_segments)
                speaker_counts = Counter(seg.get("speaker", "?") for seg in transcript_segments)
                known = [s for s in speaker_set if not s.startswith("发言人") and s != "?"]
                unknown = [s for s in speaker_set if s.startswith("发言人")]
                logger.info(f"发言人确认: {len(known)} 位已知({', '.join(known)}), {len(unknown)} 位未知({', '.join(unknown)}), 共{len(speaker_set)}位")

                # 2.7 校对发言人名字（与成员管理中的真实姓名比对）
                from app.models.member import Member as MemberModel
                from sqlalchemy import select as sa_select2

                member_list = await db.execute(
                    sa_select2(MemberModel.id, MemberModel.name).where(MemberModel.is_active == True)
                )
                all_members = {row[1]: row[0] for row in member_list.fetchall()}  # name → id

                name_corrections = {}
                all_speakers = set(seg.get("speaker", "") for seg in transcript_segments)
                for sp in all_speakers:
                    if sp.startswith("发言人") or not sp:
                        continue

                    corrected = correct_speaker_name(sp, all_members)
                    if corrected != sp:
                        name_corrections[sp] = corrected
                        logger.info(f"名字校对: '{sp}' → '{corrected}'")

                # 应用名字修正
                if name_corrections:
                    for seg in transcript_segments:
                        sp = seg.get("speaker", "")
                        if sp in name_corrections:
                            seg["speaker"] = name_corrections[sp]
                    # 同步更新 cluster_to_name
                    for cid in cluster_to_name:
                        if cluster_to_name[cid] in name_corrections:
                            cluster_to_name[cid] = name_corrections[cluster_to_name[cid]]
                    logger.info(f"名字校对完成: 纠正了 {len(name_corrections)} 个名字")

                # 更新 speaker_mapping
                for seg in transcript_segments:
                    sp = seg.get("speaker", "")
                    if not sp.startswith("发言人") and seg.get("speaker_label"):
                        speaker_mapping[seg["speaker_label"]] = sp

                logger.info(f"声纹识别完成: {len(set(seg.get('speaker','') for seg in transcript_segments))} 位发言人")
                await _persist_stage(proc_svc, run, "identifying_speakers", "success", started_at=_t_stage_speakers, metrics={"speaker_count": len(set(seg.get("speaker","") for seg in transcript_segments))})

                # ===== 阶段 1.7: 低占比发言人过滤（2026-06-30 铁律: 王天志只言片语误识） =====
                # 触发条件（任一）:
                #   - 单段最大时长 < 1.5s
                #   - 总发言时长  < 3.0s
                #   - 总时长占比  < 5%
                # 同步回写 transcript_segments[].speaker = "发言人?"，删 speaker_mapping 中被过滤 cluster.
                # 早于 AI polish / MeetingParticipant 自增 / transcript 落盘 (plan: 15-17-18-cozy-bengio.md Part 2).
                # 见 app/services/low_occupancy_filter.py + plan: 15-17-18-cozy-bengio.md
                from app.services.low_occupancy_filter import apply_low_occupancy_filter
                _filtered_cids = apply_low_occupancy_filter(
                    transcript_segments, speaker_mapping, meeting_id=meeting_id
                )
                if _filtered_cids:
                    logger.info(
                        f"低占比发言人过滤命中: {sorted(_filtered_cids)}, "
                        f"speaker_mapping 现有 {len(speaker_mapping)} 人"
                    )

                # ===== 阶段 1.8: 规则标点补充（兜底 AI 润色失败的情况） =====
                def _add_punctuation(text: str) -> str:
                    """给中文文本添加基本标点符号"""
                    import re
                    # 已有标点的不处理
                    if re.search(r'[，。？！、；：]', text):
                        return text
                    # 按空格/中文分词边界处加逗号
                    # 问句特征词后加问号
                    text = re.sub(r'([吗呢吧啊])\s*$', r'\1？', text)
                    text = re.sub(r'([吗呢吧啊])\s+', r'\1？', text)
                    # 句末加句号
                    if not re.search(r'[。？！]$', text):
                        text += '。'
                    # 中间长连串加逗号（每隔约 10-15 字加一个）
                    if len(text) > 15 and '，' not in text and '？' not in text:
                        # 在常见连接词后加逗号
                        text = re.sub(r'(然后|所以|但是|不过|而且|因为|或者)', r'，\1', text)
                    return text

                for seg in transcript_segments:
                    seg["text"] = _add_punctuation(seg["text"])

                # ===== 阶段 2.5: AI 润色转录 =====
                await update_progress(meeting_id, ProgressStage.IDENTIFYING_SPEAKERS, detail="AI 润色转录文本", redis_override=redis_client)
                _t_stage_polish = _stage_now()  # 类 20.220: 阶段真实开工时刻 (skip 路径也会立刻落库)

                # 类 20.146 W2+N 修复: 显式初始化避免 UnboundLocalError（skip / 异常两条路径共用）
                polished_segments = []
                # 2026-12-04: 润色正文只存在这里（{raw 下标: 润色后正文}），
                # **不再**回写成 raw 条目里的 `text_polished` 键 —— 那个键是历史形状，
                # 读方写死 `seg.get("text")` 时会把整场读成空（会议 85 事故）。
                polished_texts = {}

                # 2026-10-09 主指挥决策: AI 润色默认关闭（MEETING_AI_POLISH_ENABLED=false）。
                # 实测: 会议 255 (3331 段) 切 68 批耗时 ~50-60min, 而产物 100% 被
                # "差异超过 10% 回退原文" 兜底丢弃（polish_real_change_ratio=0.0）。
                # 关闭时不调 LLM、不进批次循环, 只留 skipped 阶段记录, 流水线继续往下走。
                # 恢复润色: .env 设 MEETING_AI_POLISH_ENABLED=true（润色代码本体保留未删）。
                if not settings.MEETING_AI_POLISH_ENABLED:
                    logger.info("润色已按配置跳过（MEETING_AI_POLISH_ENABLED=false）")
                    await _persist_stage(
                        proc_svc, run, "ai_polish", "skipped",
                        started_at=_t_stage_polish,
                        metrics={"skipped": True, "reason": "MEETING_AI_POLISH_ENABLED=false"},
                    )
                else:
                    # 2026-09-15 P0（会议 250 润色 0 变化事故）: 改用分批润色。
                    # 原实现把整场 1904 段一次性发一个 prompt → 63,545 tokens，
                    # 远超 ollama num_ctx=16386（服务端日志明确 truncating），
                    # 截断后撞 10 分钟超时 → 整场降级为原文 → 0 段变化。
                    from app.services.meeting_ai_polish import polish_segments_batched

                    # 准备润色上下文
                    participant_names = list(speaker_mapping.values())
                    polish_context = {
                        "title": meeting.title or "未命名会议",
                        "participants": participant_names,
                        "topic": None,
                        "context": [],
                    }

                    # 为润色准备入参（润色服务读 `ts` 键 —— 走它唯一的入口 to_polish_segments）
                    segments_for_polish = to_polish_segments(transcript_segments)

                    try:
                        polish_result = await polish_segments_batched(
                            meeting_id, segments_for_polish, polish_context,
                            on_progress=lambda done, total: logger.info(
                                f"  AI 润色进度: {done}/{total} 批"),
                        )
                        polished_segments = polish_result.get("polished", []) or []
                        if polished_segments:
                            # 将润色后的文本回写到 transcript_segments
                            changed = 0
                            for i, polished in enumerate(polished_segments):
                                if i < len(transcript_segments):
                                    new_text = polished.get("text", transcript_segments[i]["text"])
                                    polished_texts[i] = new_text
                                    if new_text != transcript_segments[i]["text"]:
                                        changed += 1
                            logger.info(
                                f"AI 润色完成: {len(polished_segments)} 段, "
                                f"其中 {changed} 段实际发生变化"
                            )
                            if changed == 0:
                                logger.warning(
                                    "AI 润色完成但 0 段发生变化 —— 极可能是 LLM 侧失败降级"
                                    "（超时/上下文超限），请检查 ollama 日志的 truncating 记录"
                                )
                        else:
                            logger.warning("AI 润色返回空结果，使用原文")
                    except Exception as e:
                        polished_segments = []  # 类 20.146 W2+N 修复: 显式初始化避免 UnboundLocalError
                        logger.warning(f"AI 润色失败（降级为原文）: {e}")
                    await _persist_stage(proc_svc, run, "ai_polish", "success", started_at=_t_stage_polish, metrics={"polished_segments": len(polished_segments) if polished_segments else 0})

                # 将识别出的发言人添加为会议参与者
                from app.models.meeting import MeetingParticipant
                from sqlalchemy import select as sa_select
                identified_member_ids = set(
                    speaker_assignment_result.known_member_ids
                    if speaker_assignment_result is not None else []
                )
                for seg in transcript_segments:
                    if seg.get("speaker") and not seg["speaker"].startswith("发言人"):
                        member_id = all_members.get(seg["speaker"])
                        if member_id:
                            identified_member_ids.add(member_id)

                # 去重：检查已有参与者
                existing = await db.execute(
                    sa_select(MeetingParticipant.member_id).where(MeetingParticipant.meeting_id == meeting_id)
                )
                existing_ids = {row[0] for row in existing.fetchall()}

                for mid in identified_member_ids:
                    if mid not in existing_ids:
                        db.add(MeetingParticipant(meeting_id=meeting_id, member_id=mid, role="participant"))
                        logger.info(f"自动添加参与者: member_id={mid}")

                # ===== 阶段 3: AI 分析 =====
                await update_progress(meeting_id, ProgressStage.GENERATING_ANALYSIS, detail="AI 分析会议内容", redis_override=redis_client)
                _t_stage_analysis = _stage_now()  # 类 20.220: 阶段真实开工时刻
                from app.services.meeting_analysis_service import meeting_analysis

                # 优先使用润色后的文本进行分析
                # 2026-12-04: 走 meeting_transcript 的构造器与格式化器（规范形状），
                # 不再自造 `text_polished` / `ts` 键。
                transcript_text = format_for_prompt(
                    build_polished_entries(transcript_segments, polished_texts)
                )

                # 2026-08-04 P0: 占位标题判断扩展, 兼容"正在听会（ID N）"格式
                # 之前只识别 startswith("听会")/空/精确等于"未命名会议",
                # 会留下"正在听会（ID 242）"这种占位文本, 导致从未触发生成逻辑.
                # 2026-09-13: 占位判断抽取为共享 helper (粘贴分析流同款语义)
                from app.services.meeting_analysis_service import is_placeholder_meeting_title
                _title_raw = (meeting.title or "").strip()
                if is_placeholder_meeting_title(_title_raw):
                    logger.info(f"开始生成标题，当前标题: '{meeting.title}'")
                    new_title = await meeting_analysis.generate_title(transcript_text)
                    logger.info(f"标题生成结果: '{new_title}'")
                    if new_title and new_title != "未命名会议":
                        meeting.title = new_title
                    else:
                        logger.warning(f"标题生成返回无效: '{new_title}'，保留原标题")

                # 分析摘要/要点/决议
                # 2026-08-04 P0: 返回结构化结果 (success/failure/warning + errors),
                # 决定最终状态, 不能再用空白纪要伪装成功。
                analysis = await meeting_analysis.analyze_transcript(
                    transcript_text, speaker_mapping=speaker_mapping
                )
                analysis_failure = bool(analysis.get("failure"))
                analysis_warning = bool(analysis.get("warning"))
                analysis_errors = analysis.get("errors") or []
                await _persist_stage(
                    proc_svc, run, "generating_analysis",
                    "error" if analysis_failure else ("warning" if analysis_warning else "success"),
                    started_at=_t_stage_analysis,
                    metrics={
                        "success_chunk_count": analysis.get("success_chunk_count", 0),
                        "failure_chunk_count": analysis.get("failure_chunk_count", 0),
                    },
                    error=analysis_errors[0] if analysis_errors else None,
                )

                # 对 AI 输出也做文本纠错（"小七助手"→"小气助手" 等）
                # 2026-12-04 收拢：纪要三字段只有 meeting_minutes.apply_minutes 一个写入者。
                # 拒绝时（LLM 失败 / 新纪要实质性退化）**一个字段都不改**，旧纪要保持原样；
                # 原先这里是"先写空再标 error"，重跑场景下等于把已有纪要删掉。
                minutes_refused: Optional[str] = None
                try:
                    apply_minutes(
                        meeting, analysis,
                        transform=lambda t: _apply_text_corrections(t, TEXT_CORRECTIONS),
                    )
                except MinutesRefused as e:
                    minutes_refused = e.reason
                    logger.error(f"拒绝写入纪要（会议 {meeting_id}）: {e.reason}")

                # 2026-06-27 谐音清洗 hook：对每段 transcript text 跑 name_aliases
                # 把 ASR 误识的"铜鹤/同客/铜棍"等替换为真实成员名"杜同贺"
                from app.services.name_aliases import clean_text as _name_clean
                for seg in transcript_segments:
                    if seg.get("text"):
                        seg["text"] = _name_clean(seg["text"])
                # 2026-12-04: 润色正文在 polished_texts 里（不再塞回 raw 条目的 text_polished）
                for _i in list(polished_texts):
                    polished_texts[_i] = _name_clean(polished_texts[_i])

                # 保存转写结果（原始 + 润色版）
                # 2026-08-04 Batch B-5: 落库前强制清洗 SenseVoice 控制 token,
                # 持久化前必须 0 泄漏 (会议 242 实测 236/591 段含 <|EMO_UNKNOWN|>).
                from app.services.meeting_quality_service import sanitize_text as _sanitize_seg
                for _seg in transcript_segments:
                    if isinstance(_seg.get("text"), str):
                        _seg["text"] = _sanitize_seg(_seg["text"])
                for _i in list(polished_texts):
                    polished_texts[_i] = _sanitize_seg(polished_texts[_i])
                # 2026-12-04: 落库前归一成规范形状（speaker/text/start/end），
                # 读方从此不必再为 ts / text_polished / 缺时间戳这些历史变体兜底。
                transcript_segments = normalize_raw_transcript(transcript_segments)
                meeting.transcript = transcript_segments
                meeting.speaker_mapping = speaker_mapping

                # 构建润色版转录（用于前端显示）
                # 2026-12-04: 走 meeting_transcript 的唯一写入形状，不再自造 ts / text_polished 键
                transcript_polished = build_polished_entries(transcript_segments, polished_texts)
                meeting.transcript_polished = transcript_polished
                logger.info(f"保存转录: {len(transcript_segments)} 段原始 + {len(transcript_polished)} 段润色")

                # 计算发言统计
                try:
                    speaker_stats = meeting_analysis.compute_speaker_stats(transcript_polished)
                    meeting.speaker_stats = speaker_stats
                    logger.info(f"发言统计完成: {len(speaker_stats)} 人")
                except Exception as e:
                    logger.warning(f"发言统计计算失败: {e}")

                # ===== 阶段 4: 自动创建任务（2026-06-19 默认关闭，决策不再自动变任务） =====
                from app.config import settings
                # 掐表放在 if 之外: 落库那行 _persist_stage("creating_tasks") 也在 if 之外
                # (status 恒为 "skipped"), 开关打开与否都要有真实区间。
                _t_stage_tasks = _stage_now()  # 类 20.220: 阶段真实开工时刻
                if settings.ENABLE_AUTO_TASK_FROM_MEETING:
                    await update_progress(meeting_id, ProgressStage.CREATING_TASKS, detail="自动创建任务", redis_override=redis_client)
                    from app.services.meeting_service import MeetingService
                    svc = MeetingService(db)

                    for decision in analysis.get("decisions", []):
                        # decisions 可能是字符串或字典，统一转为字典格式
                        if isinstance(decision, str):
                            task_info = {"title": decision}
                        elif isinstance(decision, dict):
                            task_info = decision
                        else:
                            continue
                        await svc._auto_create_task_from_meeting(meeting, task_info)
                else:
                    logger.info(
                        f"会议 {meeting_id} 后处理: 跳过自动建任务"
                        f"（{len(analysis.get('decisions', []))} 个 decisions 未创建任务；"
                        f"ENABLE_AUTO_TASK_FROM_MEETING=False）"
                    )
                await _persist_stage(proc_svc, run, "creating_tasks", "skipped", started_at=_t_stage_tasks, metrics={"enabled": settings.ENABLE_AUTO_TASK_FROM_MEETING})

                # ===== 阶段 5: 存储结果 =====
                await update_progress(meeting_id, ProgressStage.STORING_RESULTS, detail="保存结果", redis_override=redis_client)
                _t_stage_store = _stage_now()  # 类 20.220: 阶段真实开工时刻

                # 2026-08-04 P0: 决定最终状态.
                # - 转录 + 润色落库成功但分析 0/N 失败 → 不能标 completed, 改为 error 并把原因写入 error_reason.
                # - 分析部分成功 (warning) → completed_with_warnings, error_reason 记录首条错误.
                # - 全部成功 → completed.
                if analysis_failure or minutes_refused:
                    final_status = "error"
                    err_msg = "; ".join(
                        f"chunk{e.get('chunk_index', '?')}:{e.get('error_class','?')}:{e.get('message','')[:120]}"
                        for e in analysis_errors[:5]
                    ) or "meeting analysis 0 chunk 成功"
                    reason = f"analysis failed: {err_msg}" if analysis_failure else minutes_refused
                    meeting.error_reason = (meeting.error_reason or "")[:200] + f" | {reason}"[:500]
                    # 2026-12-04：不再清空纪要 —— apply_minutes 拒绝时旧纪要原样保留
                    # （旧版这里写 None/[]，对已有纪要的会议就是毁数据）。
                elif analysis_warning:
                    final_status = "completed_with_warnings"
                    first_err = analysis_errors[0] if analysis_errors else {}
                    meeting.error_reason = (
                        f"analysis partial: {first_err.get('error_class', '?')}: "
                        f"{first_err.get('message', '')[:200]}"
                    )[:500]
                else:
                    final_status = "completed"

                meeting.status = final_status
                # 2026-08-04 Batch B-4: 落库前质量评估, 写 meeting.quality_status + run.metrics
                from app.services.meeting_quality_service import evaluate_meeting as _eval_quality
                meeting_dict = {
                    "audio_url": meeting.audio_url,
                    "audio_duration": meeting.audio_duration,
                    "media_duration_seconds": getattr(meeting, "media_duration_seconds", None),
                    # 2026-12-04: 质量门禁的墙钟来源（两个写入方共用同一函数）
                    "recording_duration_seconds": recording_session_seconds(meeting),
                    "transcript": meeting.transcript,
                    "transcript_polished": meeting.transcript_polished,
                    # 2026-10-09: 告诉质量门禁润色是被配置关掉的（而非"润色了但 0 段变化"），
                    # 否则 transcript_polished=原文副本 会稳定误报 polish_no_effective_change fail。
                    "ai_polish_skipped": not settings.MEETING_AI_POLISH_ENABLED,
                    "summary": meeting.summary,
                    "key_points": meeting.key_points,
                    "decisions": meeting.decisions,
                    # 2026-09-16: 音频证据 —— 让质量门禁能区分"真实静音"与"漏抓"，
                    # 避免长会议上的真实静音被永久判 fail（原来只有一句
                    # "需用音频证据分类" 的提示，但证据从未传进来）。
                    "audio_gap_evidence": gap_evidence,
                }
                qa_result = _eval_quality(meeting_dict)
                meeting.quality_status = qa_result["status"]
                # 2026-12-05: 不再裸写 run.metrics —— 走 owner 的合并写（唯一写点）
                await proc_svc.update_run_metrics(
                    run,
                    {"quality": qa_result["metrics"], "quality_issues": qa_result["issues"]},
                )
                await db.commit()
                # ⬇️ **提交点**。此后会议已是终态（completed / completed_with_warnings / error），
                # 失败只影响收尾记录（阶段行 / 会议指针 / run 终态 / Redis 进度 / RAG 索引），
                # 不影响已落库的转录与纪要 ⇒ 绝不能靠"重试整条流水线"来补。
                committed = True
                await _persist_stage(proc_svc, run, "storing_results", "success", started_at=_t_stage_store, metrics={"final_status": final_status, "quality_status": qa_result["status"]})
                await proc_svc.attach_to_meeting(meeting_id, run.id)
                # 2026-11-09 P0 (会议 273): `meeting_processing_runs.overall_status` 是
                # varchar(16), 而 meeting.status 的取值里有 `completed_with_warnings`
                # (23 字符) —— 直接把 meeting.status 塞进去会在**流水线最后一步**
                # 抛 StringDataRightTruncationError, 把「分析 1/2 分块失败」这种可恢复的
                # warning 升级成整条会议 error (实测会议 273: 转录/声纹/质量全过,
                # 却因为这一个字段超长被判处理失败)。
                # ⇒ 两个字段的词汇表本来就不同 (见 models/meeting_processing.py:
                #   overall_status = running/success/warning/error), 必须显式映射。
                _run_overall_status = MEETING_TO_RUN_STATUS.get(final_status, "warning")
                await proc_svc.finish_run(
                    run,
                    overall_status=_run_overall_status,
                    warning_count=int(analysis_warning),
                    error_summary=meeting.error_reason,
                )
                await db.commit()

                # ===== 阶段 6: 完成 =====
                done_detail = {
                    "completed": "处理完成",
                    "completed_with_warnings": "处理完成（含部分警告）",
                    "error": "处理失败",
                }.get(final_status, "处理完成")
                await update_progress(
                    meeting_id,
                    ProgressStage.DONE,
                    detail=done_detail,
                    status=final_status,
                    redis_override=redis_client,
                )

                # ===== WP1 (2026-09-02): 会议内容入 RAG =====
                # 1) 摘要 embedding — compute_and_store_embedding 此前零调用方 (从未接线)
                try:
                    from app.services.meeting_service import compute_and_store_embedding
                    await compute_and_store_embedding(db, meeting_id)
                    logger.info(f"[wp1] meeting 摘要 embedding 已写入 (meeting_id={meeting_id})")
                except Exception as emb_e:
                    logger.warning(f"[wp1] meeting 摘要 embedding 失败 (meeting_id={meeting_id}): {emb_e}")
                # 2) 转录 chunk 索引 (Celery 异步, 失败可由回填脚本补)
                try:
                    from app.services.meeting_chunk_service import index_meeting_chunks_task
                    index_meeting_chunks_task.delay(meeting_id)
                    logger.info(f"[wp1] meeting 转录索引任务已派发 (meeting_id={meeting_id})")
                except Exception as idx_e:
                    logger.warning(f"[wp1] meeting 转录索引 dispatch 失败 (meeting_id={meeting_id}): {idx_e}")

                logger.info(
                    f"后处理完成: meeting_id={meeting_id}, 转写{len(transcript_segments)}段, "
                    f"标题={meeting.title}, status={final_status}, "
                    f"chunk_success={analysis.get('success_chunk_count', 0)}, "
                    f"chunk_failure={analysis.get('failure_chunk_count', 0)}"
                )

            except Exception as e:
                # 2026-12-05 底层重写：这里**只做分类**，收尾全部交给
                # `_fail_run_and_meeting()`（它走唯一所有者），重试则交给
                # `_retry_or_fail()`。三个原因：
                #   ① 旧实现自己开 engine/session 裸写 run.overall_status/finished_at/metrics，
                #      与 owner 的 finish_run 是两套收尾逻辑（字段形状会漂移）；
                #   ② `except self.MaxRetriesExceededError` 是**死代码** ——
                #      `Task.retry(exc=e)` 次数用尽时 `raise_with_context(exc)` 重新抛出
                #      **原始异常**，永远不抛 MaxRetriesExceededError（celery 5.3.6 源码实测）；
                #   ③ 旧实现把「瞬时错误」判在 `_run()` 里并 `raise self.retry(...)`，
                #      而外层任务级 `except Exception` 又把 Retry 当成普通异常吞掉
                #      ⇒ 推一个 error 进度 + `return {"status": "error"}` ⇒ Celery 记
                #      **SUCCESS**、run 永远 running、会议永远 processing。
                #      worker 日志实证：`后处理瞬时错误` 0 次 / `重试耗尽` 0 次
                #      ⇒ 瞬时重试这条路**从未真正跑过**。
                try:
                    await redis_client.aclose()
                except Exception:
                    pass
                try:
                    await engine.dispose()
                except Exception:
                    pass

                if committed:
                    # 2026-12-05 修（审核 #1 引入的风险）：**提交点之后失败不重试**。
                    # 会议已是终态、产物已落库；此时 `is_transient_error(e)` 为真也
                    # 不能 `self.retry()` —— 那会让整条流水线（下载→转写→声纹→LLM）
                    # 对一场已完成的会议重跑一遍，并覆盖已落库的转录/纪要。
                    # 正确动作：把仍开着的 run 收成与会议一致的终态，然后 raise
                    # （Celery 记 FAILURE，失败可见），不再推 error 进度、不翻会议状态。
                    logger.error(
                        f"提交点之后失败（不重试）: meeting_id={meeting_id}, "
                        f"final_status={final_status}, error={e}",
                        exc_info=True,
                    )
                    closed = await _close_run_after_commit(
                        meeting_id,
                        final_status=final_status,
                        warning_count=int(analysis_warning),
                        error_summary=meeting.error_reason,
                        exc=e,
                    )
                    setattr(e, POST_COMMIT_MARK, True)
                    if closed:
                        setattr(e, CLEANUP_MARK, True)
                    raise

                if is_transient_error(e):
                    logger.warning(
                        f"后处理瞬时错误: meeting_id={meeting_id}, "
                        f"retry_count={getattr(self.request, 'retries', 0)}, error={e}"
                    )
                    try:
                        # 次数没用尽 ⇒ 抛 Retry（一路穿到任务级 `except Retry: raise`）
                        await _retry_or_fail(self, meeting_id, e)
                    except Retry:
                        raise
                    except BaseException:
                        # 次数用尽：`_retry_or_fail` 已把当前 run 收尾成 error。
                        # 在异常上打标记，让任务级 handler 不再收一次 run
                        # （否则会多一次查库 + 一条"没有 running run 可收尾"的噪声日志）。
                        setattr(e, CLEANUP_MARK, True)
                        raise
                    # 不可达：`_retry_or_fail` 要么抛 Retry，要么抛原始异常
                    raise AssertionError("unreachable")

                # 非瞬时错误：收尾 run + 会议 + 进度，然后原样抛出
                logger.error(
                    f"后处理阶段失败（永久错误）: meeting_id={meeting_id}, error={e}",
                    exc_info=True,
                )
                await _fail_run_and_meeting(
                    meeting_id, e, stage="pipeline", attempt=getattr(self.request, "retries", 0) + 1,
                )
                setattr(e, CLEANUP_MARK, True)
                # 2026-08-04 P0: 永久错误必须 raise, 让 Celery 记 FAILURE.
                # 原代码 `return` 让 Celery 视为 SUCCESS, 无法在 Flower / 监控发现.
                raise

        await redis_client.aclose()
        await engine.dispose()

    try:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            return loop.run_until_complete(_run())
        finally:
            loop.close()
    except Retry:
        # ⛔ **必须先于 `except Exception`** —— `Retry` 是 Exception 的子类
        # （celery.exceptions.Retry ← CeleryError ← Exception，5.3.6 实测）。
        # 放后面会被吞掉 ⇒ Celery 认为任务成功、run 停在 running。
        # 2026-12-05 之前正是被这个 `except Exception` 接住后 `return {"status": "error"}`
        # ⇒ worker 日志里 `后处理瞬时错误` 0 次、Celery 记 SUCCESS。
        raise
    except Exception as e:
        # 走到这里说明 `_run()` 抛了异常。三类来源：
        #   ① `_run()` 的内层 handler 已收尾过 run（永久错误 / 重试耗尽）—— 异常上带标记；
        #   ② `_run()` 在**进入内层 try 之前**就失败（开会话/查会议）—— 还没人收尾；
        #   ③ **提交点之后**失败（会议已是终态）—— 绝不能翻成 error、也不能推 error 进度。
        # ①② 仍然要收尾会议，然后原样抛出（让 Celery 记 FAILURE）。
        post_commit = bool(getattr(e, POST_COMMIT_MARK, False))
        if post_commit:
            # 会议已是终态、产物已落库：只 raise（失败可见），**不碰**会议状态与进度。
            # 若内层没能把 run 收尾（`CLEANUP_MARK` 未打上），那条 run 留 running，
            # 由 `meeting_run_reaper` 在 visibility_timeout 后判活收割。
            logger.error(
                f"提交点之后失败，会议保持终态不变: meeting_id={meeting_id}, error={e}",
                exc_info=True,
            )
            raise
        already_cleaned = bool(getattr(e, CLEANUP_MARK, False))
        logger.error(f"后处理失败: meeting_id={meeting_id}, error={e}", exc_info=True)
        try:
            err_loop = asyncio.new_event_loop()
            asyncio.set_event_loop(err_loop)
            try:
                err_loop.run_until_complete(
                    _fail_run_and_meeting(
                        meeting_id, e, stage="pipeline-bootstrap",
                        attempt=getattr(self.request, "retries", 0) + 1,
                        # 进度在下面用独立 redis 推（避免同一 loop 里重入，也避免推两遍）
                        push_progress=False,
                        finish_run=not already_cleaned,
                    )
                )
            finally:
                err_loop.close()
        except Exception as cleanup_err:
            logger.error(f"收尾失败路径也失败: {cleanup_err}")
        try:
            err_loop = asyncio.new_event_loop()
            asyncio.set_event_loop(err_loop)
            try:
                err_loop.run_until_complete(update_progress(
                    meeting_id, ProgressStage.DONE,
                    detail=f"处理失败: {str(e)[:80]}",
                    status="error",
                ))
            finally:
                err_loop.close()
        except Exception as push_err:
            logger.error(f"推送 error 状态也失败: {push_err}")
        # ⛔ 不再 `return {"status": "error"}` —— 那会让 Celery 记 SUCCESS。
        raise
