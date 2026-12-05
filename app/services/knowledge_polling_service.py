"""``pending`` 知识行的定时处理器 —— **薄适配层**，不含任何入库实现。

2026-12-05 重写：本模块此前是一条**独立实现**的路径，只做 LLM 分析然后把
``analysis_status`` 置 ``done``，不产 chunk / 向量 / tsvector / BM25。它与
``rag_auto_ingest_service`` 抢同一批行（同谓词 ``pending + storage_mode='kb'``），
谁先跑谁把行标成 ``done``，另一条就再也看不到它 —— 实测后果是 25 条 kb 行
**永远没有 chunk、没有父向量**，28 条**永远没有摘要**。

现在它只做一件事：按自己的节奏（``KB_POLLING_INTERVAL_SEC``，默认 300s）
调 ``rag_auto_ingest_service.run_pending_batch``，也就是**同一条管线**。
保留这个入口而不是删掉 beat 条目，是因为 300s 的节奏对新上传的卡片更友好，
而两条入口共用 ``claim_for_ingest`` 的原子认领，同时跑也不会重复处理同一行。

状态机的词汇表、合法转移、管线阶段**全部**在 ``rag_auto_ingest_service`` 里，
本模块一个都不复制（复制必然漂移，见类 20.219）。
"""
import asyncio
import logging
from typing import Any, Dict, Optional

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.celery import celery_app
from app.core.celery_db import create_celery_engine_and_session
from app.services.rag_auto_ingest_service import (
    INGESTABLE_STORAGE_MODE,
    _bounded_limit,
    _ingestable_rows_clause,
    run_pending_batch,
)

logger = logging.getLogger("microbubble.knowledge_polling")

DEFAULT_LIMIT = 50
MAX_LIMIT = 50

#: 只保留给 admin 面板计算「滞留」窗口（``KB_POLLING_INTERVAL_SEC * MAX_ATTEMPTS``）。
#: 注意语义已经变了：管线**不再**把失败行丢回 ``pending`` 无限重试，失败会落到
#: ``failed``/``partial`` 并带原因；因此「滞留 pending」现在只可能是「一直没被认领」
#: （队列积压 / worker 没起），而不是「反复失败」。
MAX_ATTEMPTS = 3


async def process_pending_knowledge(
    limit: int = DEFAULT_LIMIT,
    *,
    db: Optional[AsyncSession] = None,
    sleep=asyncio.sleep,
) -> Dict[str, Any]:
    """处理一批 ``pending`` 的 kb 行（委托给唯一管线）。

    Args:
        limit: 本轮最多认领多少行（<=0 表示只统计不处理）
        db: 可注入会话（单测/已持有会话的调用方）；缺省自建 Celery 安全引擎
        sleep: 注入给管线的退避函数（单测用）

    Returns:
        ``{processed, succeeded, failed, skipped, remaining, quarantined}``
    """
    bounded = _bounded_limit(limit)
    stats = await run_pending_batch(limit=bounded, db=db, sleep=sleep)
    return {
        "processed": stats["processed"],
        "succeeded": stats["succeeded"],
        "failed": stats["failed"],
        "skipped": stats["skipped"],
        "remaining": stats["remaining"],
        "quarantined": stats["quarantined"],
    }


@celery_app.task(name="app.services.knowledge_polling_service.process_pending_knowledge_task")
def process_pending_knowledge_task(limit: int = DEFAULT_LIMIT) -> dict:
    """Celery wrapper；单条失败已在管线内折算成行状态，这里只返回统计。

    engine/session 必须与 ``asyncio.run`` **在同一个 loop 里**创建与释放 ——
    跨 ``asyncio.run`` 复用 asyncpg 连接会得到 "Future attached to a different loop"
    （本仓 ``celery_db`` 模块头部的铁律 ①）。
    """

    async def _run() -> dict:
        engine, session_factory = create_celery_engine_and_session()
        db = session_factory()
        try:
            return await process_pending_knowledge(limit=limit, db=db)
        finally:
            await db.close()
            await engine.dispose()

    return asyncio.run(_run())


__all__ = [
    "DEFAULT_LIMIT",
    "INGESTABLE_STORAGE_MODE",
    "MAX_ATTEMPTS",
    "MAX_LIMIT",
    "_bounded_limit",
    "_ingestable_rows_clause",
    "process_pending_knowledge",
    "process_pending_knowledge_task",
]
