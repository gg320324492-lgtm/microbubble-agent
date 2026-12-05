"""失败会议自动恢复（2026-12-04，主指挥拍板「尽量减少人为改动」）。

背景
----
303/307 两场会议的形态都是「分片完整落库 MinIO，但从没 merge / 没进流水线」，
用户在前端看到「处理失败」却没有任何自救入口（失败卡片刻意零按钮，见
CLAUDE.md D2② 订正），只能由运维在容器里手动调 merge_chunks_endpoint。
308/309 则是「录音本身静音」—— 这类**重试永远不会成功**。

设计（零 schema 变更）
--------------------
* 触发：**定时扫描**（不是失败通知）—— 会议通知能力不存在（2026-10-13 裁定不做，
  且 notification_service 只管 file_mentions，FK 指向 knowledge，会议进不去）。
* 分类判据**全部同源**：能自动重跑的一律读 `evaluate_recovery()`，
  不在本模块另写一套（否则必然出现「前端/任务显示可重试、后端回 400」）。
* **内容失败永不重试**：`error_reason` 命中「未检测到可转写的语音 / 全程静音 /
  麦克风未采集 / 无可转写」等 ⇒ 跳过。实测 309 一次 GPU ASR 跑 29 分钟，
  重试两次就是白烧 1 小时 GPU。
* **重试上限 2 次**：数 `meeting_processing_runs`（1 初始 + 2 自动 = 3），
  用现有表，**不改 schema**。
* **孤儿分片未合并**（303/307 模式）：`evaluate_recovery` 给 `merge_first`
  ⇒ 先自动 merge-chunks（复用生产端点，含时长探测与分片保留判定），再派发后处理。

为什么不复用 reprocess_meeting 端点
----------------------------------
它需要 FastAPI 的 current_user / db 依赖且只处理「已有 audio_url」；
本任务在 celery 里跑，需要用 created_by 的 Member 走同一条生产代码路径
（`merge_chunks_endpoint`），保证时长探测、faststart、should_preserve_chunks
等行为与用户手动触发完全一致。
"""
import asyncio
import logging
from datetime import datetime
from types import SimpleNamespace

from app.core.celery import celery_app

logger = logging.getLogger("microbubble.meeting_auto_recovery")

# 1 次初始 + 2 次自动重试 = 3 轮；达到即不再自动重试
MAX_RUNS = 3

# 自动派发次数上限（与 MAX_RUNS 双重把关）：
# runs 表只在流水线跑到 start_run 之后才增行，任务若在它之前失败则计数不动，
# 必须另有「实际派发次数」计数，否则会无限重试。
MAX_AUTO_ATTEMPTS = 2
ATTEMPT_KEY_TMPL = "meeting:auto_recover_attempts:{meeting_id}"
ATTEMPT_KEY_TTL_SEC = 30 * 24 * 3600  # 30 天足够覆盖任何单场会议的恢复窗口


def attempt_key(meeting_id: int) -> str:
    """自动恢复派发计数的 Redis key（零 schema 变更）。"""
    return ATTEMPT_KEY_TMPL.format(meeting_id=meeting_id)

# 内容失败：重试永远不会成功，必须跳过（否则白烧 GPU）
CONTENT_FAILURE_PATTERNS = (
    "未检测到可转写的语音",
    "全程静音",
    "麦克风未采集",
    "无可转写",
    "未收到任何音频",
    "never_uploaded",
)


def is_content_failure(error_reason: str | None) -> bool:
    """按 error_reason 文本判定「内容失败」（重试无意义）。"""
    if not error_reason:
        return False
    return any(p in error_reason for p in CONTENT_FAILURE_PATTERNS)


def should_retry(runs_count: int) -> bool:
    """重试上限：已跑满 MAX_RUNS 轮（1 初始 + 2 自动）就不再自动重试。"""
    return runs_count < MAX_RUNS


def count_real_runs(runs: list) -> int:
    """数「真正的处理轮次」—— **跳过 Celery 瞬时重试留下的 run**。

    2026-12-05 修（审核 #5）：`_retry_or_fail` 在每次瞬时重试前都把当前 run 收尾成
    error 并标 `metrics.retry_scheduled=True`，下一轮重试又**另起一条** run。
    于是「一次派发内重试 3 次」= 4 条 run 行，而本模块的重试上限是数行数（`MAX_RUNS=3`）
    ⇒ 会议一旦落 error，自动恢复就**永久跳过**它（实测 259 有 22 条 run、246 有 14 条）。

    判据用 `metrics.retry_scheduled`（由 `_retry_or_fail` 写入）。`metrics` 为 NULL 或
    没有这个键的 run 一律计入 —— 宁可少数，不可多数（多数会让本该恢复的会议不再恢复）。
    """
    n = 0
    for r in runs:
        metrics = getattr(r, "metrics", None) or {}
        if isinstance(metrics, dict) and metrics.get("retry_scheduled") is True:
            continue
        n += 1
    return n


@celery_app.task(name="app.services.meeting_auto_recovery.auto_recover_failed_meetings")
def auto_recover_failed_meetings():
    """Celery beat 调度：扫描 status='error' 的会议并按分类自动恢复。"""
    logger.info("开始扫描失败会议")
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        result = loop.run_until_complete(_scan_and_recover())
        logger.info(f"失败会议自动恢复完成: {result}")
        return result
    finally:
        loop.close()


async def _scan_and_recover() -> dict:
    from sqlalchemy import func, select
    from app.core.celery_db import create_celery_engine_and_session
    from app.models.meeting import Meeting
    from app.models.member import Member
    from app.models.meeting_processing import MeetingProcessingRun
    from app.services.meeting_recovery import evaluate_recovery

    engine, session_factory = create_celery_engine_and_session()
    recovered, skipped_content, skipped_cap, skipped_not_retryable, errors = [], [], [], [], []

    # Redis 只用于数派发次数（见 MAX_AUTO_ATTEMPTS 注释）；不可用时降级为仅按 runs 判定
    redis_client = None
    try:
        import redis.asyncio as aioredis
        from app.config import settings
        redis_client = aioredis.from_url(settings.REDIS_URL, decode_responses=True)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"自动恢复: Redis 不可用, 派发计数降级为仅 runs: {e}")

    try:
        async with session_factory() as db:
            rows = (await db.execute(
                select(Meeting).where(Meeting.status == "error")
            )).scalars().all()

            for m in rows:
                try:
                    # ---- 分类 1：内容失败永不重试 ----
                    if is_content_failure(m.error_reason):
                        skipped_content.append(m.id)
                        continue

                    # ---- 分类 2：重试上限（双重把关，零 schema 变更）----
                    # ① runs 表：数真实跑过的流水线轮次（1 初始 + 2 自动 = 3）。
                    #    2026-12-05：必须跳过 Celery 瞬时重试留下的 run，否则一次派发内
                    #    重试 3 次就把上限烧掉了（见 count_real_runs）。
                    run_rows = (await db.execute(
                        select(MeetingProcessingRun.metrics)
                        .where(MeetingProcessingRun.meeting_id == m.id)
                    )).scalars().all()
                    runs = count_real_runs(
                        [SimpleNamespace(metrics=mm) for mm in run_rows]
                    )
                    if not should_retry(runs):
                        skipped_cap.append(f"{m.id}:runs={runs}")
                        continue
                    # ② Redis 派发计数（2026-12-04 自查补）：
                    #    `start_run`（创建 runs 行）在 post_meeting_process 开头第 166 行，
                    #    任务若在它**之前**失败（DB 写入失败 / 会议行读不到等），
                    #    runs 计数不会增加 ⇒ ① 的上限**永远不触发**，
                    #    会每 15 分钟无限重试。故用 Redis 数**实际派发次数**兜底。
                    #    Redis 不可用时只记 warning 不阻断 —— 此时 .delay() 也会失败，
                    #    由派发失败回滚逻辑兜住，不会形成循环。
                    attempts = 0
                    if redis_client is not None:
                        try:
                            raw = await redis_client.get(attempt_key(m.id))
                            attempts = int(raw) if raw else 0
                        except Exception as redis_err:  # noqa: BLE001
                            logger.warning(
                                f"会议 {m.id} 读取派发计数失败, 仅按 runs 判定: {redis_err}"
                            )
                    if attempts >= MAX_AUTO_ATTEMPTS:
                        skipped_cap.append(f"{m.id}:attempts={attempts}")
                        continue

                    # ---- 分类 3：同源判定，不另写判据 ----
                    recovery = evaluate_recovery(m)
                    action = recovery["recommended_action"]

                    if action == "merge_first":
                        # 303/307 模式：分片完整但从未 merge ⇒ 先自动合并
                        user = (await db.execute(
                            select(Member).where(Member.id == m.created_by)
                        )).scalar_one_or_none()
                        if user is None:
                            errors.append(f"{m.id}: created_by={m.created_by} 成员不存在")
                            continue
                        from app.api.v1.meeting_recording import merge_chunks_endpoint
                        await merge_chunks_endpoint(
                            meeting_id=m.id, mode="auto", source="live",
                            auto_stop=False, allow_gaps=False,
                            current_user=user, db=db,
                        )
                        await db.refresh(m)
                        recovery = evaluate_recovery(m)
                        action = recovery["recommended_action"]

                    if action != "reprocess" or not recovery["can_reprocess"]:
                        # 其余动作（reupload / resume / none）需要人补传，不自动做
                        skipped_not_retryable.append(f"{m.id}:{action}")
                        continue

                    # ---- 自动重跑：与手动 reprocess 同链路 ----
                    # 2026-12-04 自查修两处（都是本模块引入的）：
                    # ① 并发：必须用条件 UPDATE 抢状态，不能 ORM 读-改-写 ——
                    #    否则用户同时手动点 reprocess 会**双派发**（会议被处理两次，
                    #    双倍 GPU 成本）。与 reprocess_meeting 端点同一写法。
                    # ② 派发失败不能把会议留在 processing：孤儿清理只扫 recording，
                    #    卡在 processing 没人会再救 ⇒ 必须回滚成 error 等下一轮。
                    from sqlalchemy import update as sqlalchemy_update
                    from app.services.post_meeting_tasks import post_meeting_process
                    claim = await db.execute(
                        sqlalchemy_update(Meeting)
                        .where(Meeting.id == m.id)
                        .where(Meeting.status == "error")
                        .values(status="processing", error_reason=None)
                    )
                    claimed = getattr(claim, "rowcount", 1)
                    if isinstance(claimed, int) and claimed == 0:
                        # 已被别的请求（用户手动 / 上一轮任务）抢走，本轮不重复派发
                        skipped_not_retryable.append(f"{m.id}:concurrent_claim")
                        continue
                    await db.commit()
                    try:
                        post_meeting_process.delay(m.id)
                    except Exception as dispatch_err:  # noqa: BLE001
                        # 派发失败 ⇒ 回滚成 error，否则会议永久卡在 processing
                        await db.execute(
                            sqlalchemy_update(Meeting)
                            .where(Meeting.id == m.id)
                            .where(Meeting.status == "processing")
                            .values(status="error")
                        )
                        await db.commit()
                        errors.append(f"{m.id}: dispatch 失败已回滚: {dispatch_err}")
                        logger.warning(
                            f"会议 {m.id} 自动重跑派发失败, 已回滚为 error: {dispatch_err}"
                        )
                        continue
                    # 派发成功才递增（失败回滚的那次不计数，留给下一轮重试）
                    if redis_client is not None:
                        try:
                            await redis_client.incr(attempt_key(m.id))
                            await redis_client.expire(
                                attempt_key(m.id), ATTEMPT_KEY_TTL_SEC
                            )
                        except Exception as redis_err:  # noqa: BLE001
                            logger.warning(
                                f"会议 {m.id} 写入派发计数失败: {redis_err}"
                            )
                    recovered.append(m.id)
                    logger.warning(
                        f"会议 {m.id} 自动重跑 (runs={runs}, attempts={attempts + 1}, "
                        f"action={action})"
                    )
                except Exception as e:  # noqa: BLE001 — 单场失败不影响其余
                    errors.append(f"{m.id}: {type(e).__name__}: {e}")
                    logger.warning(f"会议 {m.id} 自动恢复失败: {e}", exc_info=True)

        return {
            "scanned": len(rows),
            "recovered": recovered,
            "skipped_content": skipped_content,
            "skipped_cap": skipped_cap,
            "skipped_not_retryable": skipped_not_retryable,
            "errors": errors,
            "at": datetime.utcnow().isoformat(),
        }
    finally:
        await engine.dispose()
        if redis_client is not None:
            try:
                await redis_client.aclose()
            except Exception:  # noqa: BLE001
                pass
