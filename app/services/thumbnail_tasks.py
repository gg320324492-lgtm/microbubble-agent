"""thumbnail_tasks — v2 网盘 PR5 Celery 缩略图生成任务（2026-12-05 重写）

异步调用模式 (避免阻塞上传链路):
- POST /upload 完成 → 写 Knowledge 行 → 立刻 fire-and-forget 调 generate_thumbnail_task.delay(...)
- Celery worker 跑缩略图 (Pillow/PyMuPDF/ffmpeg CPU 密集) → 写 thumbnail_path/status
- 前端轮询 /api/v1/drive/files/{id} → 看 thumbnail_status='ready' → 显示 <img>

## 状态

**三个字段的唯一写入者是 `app/services/thumbnail_state.py`**（类 20.264）。
本文件只调它的 `mark_*`，不自己赋值 —— 形状不变量（`ready ⇔ path ⇔ generated_at`）
写在所有者里，DB CHECK 约束兜底，AST 守卫拦第二个写入者。

| 值 | 含义 |
|---|---|
| `pending` | 还没有缩略图（待派发 / 正在生成） |
| `ready` | 成功，`thumbnail_path` 一定有值 |
| `failed` | **本该能生成却失败了**（下载 / 渲染 / 上传失败） |
| `skipped` | **本来就不支持**（扩展名不在白名单）—— 不是失败，不重试 |

没有 `processing`：运行期间保持 `pending`（语义就是「还没有缩略图」，不撒谎），
漏派发的行由周期任务 `thumbnail.sweep_pending` 重新接手。

## 重试语义（容器内实测，celery 5.3.6）

* 任务体里直接 `raise` **不会**触发重试 —— `max_retries` 只在 `self.retry()`
  被调用时生效。必须显式 `raise self.retry(exc=e)`。
* 直接调用（非 worker）时 `self.retry(exc=e)` 抛出的是**原始异常**；
  次数用尽时同样重抛原始异常（`MaxRetriesExceededError` 只在**没传** `exc` 时抛）。
* ⇒ 任务级兜底里 `except Retry: raise` 必须排在 `except Exception` **之前**，
  否则重试被吞、Celery 记 SUCCESS（类 20.270）。

## 不重试的两种情况

* 扩展名不支持 → `skipped`，直接返回。
* 源对象在 MinIO 里不存在（`ThumbnailSourceMissing`）→ `failed`，**不重试**
  （重试不会让对象出现；让它重试只是白占 worker）。

## 派发去重

周期任务每 30 分钟扫一遍 `pending`，若不做去重，同一行会被反复入队。
`dispatch_thumbnail(file_id)` 用 Redis `SET NX` 打一个带 TTL 的标记，
**三处上传派发点与周期任务都走它**（单一入口），Redis 不可达时
**照常派发**（宁可重复，不可漏）—— 去重是优化，不是正确性前提。
"""
import logging

from celery.exceptions import Retry
from sqlalchemy import select

from app.core.celery import celery_app
from app.core.celery_db import create_celery_engine_and_session
from app.models.knowledge import Knowledge
from app.services import thumbnail_state as ts
from app.services.thumbnail_service import (
    ThumbnailError,
    ThumbnailSourceMissing,
    _classify_file,
    delete_thumbnail,
    generate_thumbnail,
)

logger = logging.getLogger(__name__)

# 周期兜底一次最多处理多少行（防止首次全量回填时把队列打爆）
SWEEP_LIMIT = 200

# 派发去重标记的存活时间（秒）。要**大于**一次生成可能花的时间，
# 否则同一个大视频会被周期任务重复入队；小于「漏派发后多久被发现」。
DISPATCH_DEDUP_TTL_SECONDS = 1800
_DISPATCH_KEY_PREFIX = "thumbnail:dispatched:"
# 去重用的 Redis 操作超时（秒）。短超时：去重是优化，不能让上传请求等它。
DISPATCH_REDIS_TIMEOUT_SECONDS = 1


def _create_session_factory():
    """独立引擎 + NullPool (Celery 跨事件循环范式, 与 storage_tasks 同模式)

    返回 (engine, session_factory) — 任务体结束必须 await engine.dispose()。
    """
    return create_celery_engine_and_session()


async def dispatch_thumbnail(file_id: int) -> bool:
    """派发一次缩略图生成（**唯一入口**：三处上传点 + 周期任务都走这里）。

    必须是 async：三个调用点都在 FastAPI 的 async 请求链路里，用同步 Redis 客户端
    会阻塞事件循环（且没设超时时，Redis 不可达会把上传请求挂到 OS 超时）。

    Returns:
        True = 本次真的入队了；False = 去重命中（最近已派发过）或入队失败。
    """
    if not await _claim_dispatch_mark(file_id):
        logger.debug(f"[ThumbnailDispatch] 近期已派发, 跳过 id={file_id}")
        return False
    try:
        generate_thumbnail_task.delay(file_id)
        return True
    except Exception as e:
        # 入队失败 ⇒ 标记还挂着，周期任务也进不来 ⇒ 必须清掉，否则这行被永久跳过
        await _clear_dispatch_mark(file_id)
        logger.warning(f"[ThumbnailDispatch] 入队失败 id={file_id}: {e}")
        return False


def _dedup_key(file_id: int) -> str:
    return f"{_DISPATCH_KEY_PREFIX}{file_id}"


def _redis_client():
    """自建异步客户端（**不**用 app.core.redis 的共享 pool）：要能设 1 秒超时。

    去重是优化不是正确性前提 —— 所以超时必须短：宁可重复派发，也不能让上传请求
    因为 Redis 抖动而卡住。
    """
    import redis.asyncio as aioredis

    from app.config import settings

    return aioredis.from_url(
        settings.REDIS_URL,
        decode_responses=True,
        socket_connect_timeout=DISPATCH_REDIS_TIMEOUT_SECONDS,
        socket_timeout=DISPATCH_REDIS_TIMEOUT_SECONDS,
    )


async def _claim_dispatch_mark(file_id: int) -> bool:
    """打去重标记。Redis 不可达 ⇒ 返回 True（照常派发，宁可重复不可漏）。"""
    try:
        r = _redis_client()
        try:
            return bool(
                await r.set(_dedup_key(file_id), "1", nx=True, ex=DISPATCH_DEDUP_TTL_SECONDS)
            )
        finally:
            await r.aclose()
    except Exception as e:
        logger.warning(f"[ThumbnailDispatch] 去重标记失败(照常派发) id={file_id}: {e}")
        return True


async def _clear_dispatch_mark(file_id: int) -> None:
    try:
        r = _redis_client()
        try:
            await r.delete(_dedup_key(file_id))
        finally:
            await r.aclose()
    except Exception:
        pass


@celery_app.task(name="thumbnail.generate", bind=True, max_retries=2, default_retry_delay=60)
def generate_thumbnail_task(self, file_id: int):
    """Celery 异步生成缩略图

    Args:
        file_id: Knowledge.id (storage_mode='drive')

    流程:
    1. 查 Knowledge 行 (拿 file_path + file_name)
    2. 不支持的类型 → `skipped`（不重试）
    3. 调 generate_thumbnail (download → PIL/ffmpeg → upload → 回读)
    4. 成功 → `ready` + path + generated_at
    5. 失败 → `failed` + `raise self.retry(exc=e)`（源对象不存在则不重试）

    重试期间这一行保持 `failed`（**状态不许说谎**：终态语义是「重试到上限仍失败」，
    过程中同样是失败）。重试结束后若仍失败，Celery 记 FAILURE。
    """
    import asyncio

    async def _run():
        engine, session_factory = _create_session_factory()
        try:
            async with session_factory() as db:
                stmt = select(Knowledge).where(
                    Knowledge.id == file_id,
                    Knowledge.storage_mode == "drive",
                    Knowledge.deleted_at.is_(None),
                )
                k = (await db.execute(stmt)).scalar_one_or_none()
                if not k:
                    logger.warning(f"[ThumbnailTask] 文件不存在/已删: id={file_id}")
                    return

                # 已生成过 → 跳过 (幂等)
                if k.thumbnail_status == ts.STATE_READY and k.thumbnail_path:
                    logger.debug(f"[ThumbnailTask] 已有缩略图: id={file_id}")
                    return

                if not k.file_path:
                    logger.warning(f"[ThumbnailTask] 文件无 MinIO path: id={file_id}")
                    ts.mark_failed(k)
                    await db.commit()
                    return

                # 不支持的类型 → skipped（不是 failed，不重试）
                if _classify_file(k.file_name or "") == "unsupported":
                    logger.info(
                        f"[ThumbnailTask] 不支持类型, 跳过: id={file_id} name={k.file_name!r}"
                    )
                    ts.mark_skipped(k)
                    await db.commit()
                    return

                try:
                    thumb_obj = await generate_thumbnail(
                        file_id=file_id,
                        source_object_name=k.file_path,
                        file_name=k.file_name or "",
                    )
                except ThumbnailSourceMissing as e:
                    # 源对象不在了 ⇒ 重试也不会出现，直接收尾（不重试）
                    logger.warning(f"[ThumbnailTask] 源对象缺失 id={file_id}: {e}")
                    ts.mark_failed(k)
                    await db.commit()
                    return
                except Exception as e:
                    ts.mark_failed(k)
                    await db.commit()
                    logger.warning(
                        f"[ThumbnailTask] 生成失败 id={file_id} "
                        f"(attempt {self.request.retries + 1}/{self.max_retries + 1}): {e}"
                    )
                    if self.request.retries >= self.max_retries:
                        # 最后一次也失败 ⇒ 清去重标记，否则这行被永久跳过
                        await _clear_dispatch_mark(file_id)
                    # 必须显式 retry —— 直接 raise 不会重试（见模块 docstring 实测）
                    raise self.retry(exc=e, countdown=self.default_retry_delay)

                if not thumb_obj:
                    # generate_thumbnail 只在「不支持」时返回 None，上面已拦截 ⇒ 不可达。
                    # 仍然 fail-loud：宁可这次任务失败，也不要静默标 ready。
                    ts.mark_failed(k)
                    await db.commit()
                    raise RuntimeError(
                        f"generate_thumbnail 返回空（不应发生）file_id={file_id}"
                    )

                ts.mark_ready(k, thumb_obj)
                await db.commit()
                logger.info(f"[ThumbnailTask] OK id={file_id} → {thumb_obj}")
        finally:
            await engine.dispose()

    try:
        asyncio.run(_run())
    except Retry:
        # Retry 是 Exception 的子类 —— 必须先于 except Exception 接住并原样抛出
        raise
    except Exception as e:
        # 到这里说明重试次数已用尽（self.retry 重抛原始异常）或出了意料之外的错
        logger.error(f"[ThumbnailTask] 最终失败 id={file_id}: {e}", exc_info=True)
        raise


@celery_app.task(name="thumbnail.sweep_pending")
def sweep_pending_thumbnails_task(limit: int = SWEEP_LIMIT):
    """周期兜底：把仍停在 `pending` 的 drive 行重新派发一次。

    为什么需要：上传时只 fire-and-forget 派发**一次**。Celery 不可达、消息丢失、
    worker 被杀（`task_acks_late` 下 6 小时后才重投递）都会让那一行永远停在
    `pending`，而**没有任何东西会再看它一眼**（类 20.220 的同型：自动化失败没人看见）。

    本任务**不生成缩略图**，只做两件事：
    1. `pending` 且扩展名不支持 → 落 `skipped`（走所有者），不再占着 pending；
    2. `pending` 且支持 → 调 `dispatch_thumbnail(id)`（带去重）。

    `ready` / `failed` / `skipped` 一律不动（终态）。`failed` 需要人工重派
    （把状态重置回 `pending` 后由本任务接手），刻意不自动重试 —— 永久性失败
    会被无限重试成风暴。

    Returns:
        ``{"scanned": n, "dispatched": n, "deduped": n, "skipped": n, "broken": n}``
    """
    import asyncio

    async def _run():
        engine, session_factory = _create_session_factory()
        try:
            async with session_factory() as db:
                stmt = (
                    select(Knowledge)
                    .where(
                        Knowledge.storage_mode == "drive",
                        Knowledge.deleted_at.is_(None),
                        Knowledge.thumbnail_status == ts.STATE_PENDING,
                    )
                    .order_by(Knowledge.id)
                    .limit(limit)
                )
                rows = (await db.execute(stmt)).scalars().all()

                to_dispatch, skipped, broken = [], 0, 0
                for k in rows:
                    if not k.file_path:
                        # 坏数据（没有对象键）—— 不动，只计数；生成任务自己会把它标 failed
                        broken += 1
                        continue
                    if _classify_file(k.file_name or "") == "unsupported":
                        ts.mark_skipped(k)
                        skipped += 1
                        continue
                    to_dispatch.append(k.id)
                if skipped:
                    await db.commit()
                return {
                    "scanned": len(rows),
                    "dispatch_ids": to_dispatch,
                    "skipped": skipped,
                    "broken": broken,
                }
        finally:
            await engine.dispose()

    result = asyncio.run(_run())
    dispatch_ids = result.pop("dispatch_ids")

    async def _dispatch_all():
        n = 0
        for kid in dispatch_ids:
            if await dispatch_thumbnail(kid):
                n += 1
        return n

    dispatched = asyncio.run(_dispatch_all()) if dispatch_ids else 0
    result["dispatched"] = dispatched
    result["deduped"] = len(dispatch_ids) - dispatched
    if any(result.values()):
        logger.info(f"[ThumbnailSweep] {result}")
    return result


@celery_app.task(name="thumbnail.delete", bind=True, max_retries=1, default_retry_delay=30)
def delete_thumbnail_task(self, thumb_object_name: str):
    """删除缩略图

    2026-12-05: 本任务此前**全仓零调用方**（死代码）。文件的物理删除现在由
    `drive_object_gc.collect_object_keys` 统一收集缩略图对象、`purge_minio_keys`
    统一删除 —— 不走 Celery（删除是同步链路，异步只会留下窗口期）。
    保留这个 task 只为不破坏可能存在的外部调用；它**抛异常**而不是吞掉失败。
    """
    import asyncio
    asyncio.run(delete_thumbnail(thumb_object_name))
