"""Embedding 全量重算 Celery 任务 (v29 Qwen3-Embedding 切换)

背景:
  v29 把 embedding 模型从 shibing624/text2vec-base-chinese (768d) 切换到
  Qwen3-Embedding-0.6B (1024d)。已通过 alembic 030 迁移加 embedding 列 (双列并存),
  ORM 也加了 embedding 字段。本模块负责把现有数据的 embedding 重算到新列。

策略:
  - recalc_one_embedding(table, row_id): 单条重算 (幂等: WHERE embedding IS NULL)
  - recalc_all_embeddings(table, batch_size): 全表入口, 找 IS NULL 行分批派发
  - 进度写 Redis key embedding_recompute:progress:{table} = {done, total, percent}
  - 重算覆盖率 100% 后手工 ALTER TABLE ... DROP COLUMN embedding + RENAME embedding TO embedding

Celery 跨 event loop 修复:
  reminder_service.py:548-583 的标准模板 — 每个 Celery 任务内创建独立的
  async engine (NullPool) + 独立 redis client, asyncio.run() 后 dispose.
  否则 asyncpg 连接绑旧 loop 会报 "another operation is in progress".

参考:
  - alembic 030_qwen3_embedding_1024.py (迁移)
  - app/services/post_meeting_tasks.py (Celery 任务模板)
  - app/services/reminder_service.py (NullPool 跨 loop 模式)
"""

import asyncio
import json
import logging
import os
from typing import Optional

from app.core.celery import celery_app

logger = logging.getLogger("microbubble.embedding_recalc")


# 3 张表 + 内容字段名映射 (用于提取待重算文本)
TABLE_TO_MODEL = {
    "knowledge": ("Knowledge", "content"),
    "meetings": ("Meeting", "summary"),  # meeting 用 summary 作为嵌入源
    "knowledge_entities": ("KnowledgeEntity", "subject"),  # entity 用三元组拼接
}


def _import_model_class(table: str):
    """懒加载 model class (避免 celery 启动时 import 全部 ORM)"""
    from app.models.knowledge import Knowledge
    from app.models.meeting import Meeting
    from app.models.knowledge_entity import KnowledgeEntity
    from app.models.knowledge_chunk import KnowledgeChunk

    return {
        "knowledge": Knowledge,
        "meetings": Meeting,
        "knowledge_entities": KnowledgeEntity,
        "knowledge_chunks": KnowledgeChunk,
    }[table]


def _get_embedding_text(table: str, row) -> Optional[str]:
    """从行对象提取待重算文本"""
    if table == "knowledge_entities":
        parts = [row.subject, row.predicate, row.object]
        if row.condition:
            parts.append(f"({row.condition})")
        return " ".join([p for p in parts if p])
    elif table == "meetings":
        parts = []
        if row.title:
            parts.append(row.title)
        if row.summary:
            parts.append(row.summary)
        if row.key_points and isinstance(row.key_points, list):
            parts.append(" ".join(row.key_points[:5]))
        return " ".join(parts) if parts else (row.summary or row.title or "")
    else:
        return row.content or ""


def _setup_independent_async_env():
    """为 Celery 任务创建独立的 async engine + redis client (NullPool, 跨 loop 安全)

    模式来自 reminder_service.py:548-583. 必须 with-finally dispose,
    否则 asyncpg 连接泄漏到 Celery worker 主 loop.
    """
    from sqlalchemy.ext.asyncio import (
        create_async_engine,
        AsyncSession,
        async_sessionmaker,
    )
    from sqlalchemy.pool import NullPool
    import redis.asyncio as aioredis
    from app.config import settings

    engine = create_async_engine(
        settings.DATABASE_URL.replace("postgresql://", "postgresql+asyncpg://"),
        poolclass=NullPool,
    )
    redis_client = aioredis.from_url(settings.REDIS_URL, decode_responses=True)
    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    return engine, redis_client, session_factory


async def _update_progress(redis_client, table: str, done: int, total: int) -> None:
    """写 Redis 进度键 (前端可读)"""
    try:
        percent = round(done / total * 100, 1) if total > 0 else 0
        await redis_client.set(
            f"embedding_recompute:progress:{table}",
            json.dumps({"table": table, "done": done, "total": total, "percent": percent}),
            ex=86400,  # 24h TTL
        )
    except Exception as e:
        logger.warning(f"更新进度失败 {table}: {e}")


@celery_app.task(bind=True, max_retries=3, default_retry_delay=30, name="app.services.embedding_recalc.recalc_one_embedding")
def recalc_one_embedding(self, table: str, row_id: int):
    """单条 embedding 重算 (幂等: WHERE embedding IS NULL)

    Args:
        table: 表名 (knowledge / meetings / knowledge_entities)
        row_id: 主键 ID

    Returns:
        {"status": "done"|"skipped", "table": str, "row_id": int}
    """
    from app.services.embedding_service import generate_embedding

    async def _run():
        Model = _import_model_class(table)
        engine, redis_client, session_factory = _setup_independent_async_env()
        try:
            async with session_factory() as db:
                row = await db.get(Model, row_id)
                if row is None:
                    return {"status": "skipped", "table": table, "row_id": row_id, "reason": "not_found"}
                # 2026-11-17: 切 embedding_mm (1536d, MiniMax embo-01) — 判空与写列都走新列
                if row.embedding_mm is not None:
                    return {"status": "skipped", "table": table, "row_id": row_id, "reason": "already_done"}
                text = _get_embedding_text(table, row)
                if not text:
                    logger.warning(f"{table}:{row_id} 文本为空, 跳过")
                    return {"status": "skipped", "table": table, "row_id": row_id, "reason": "empty_text"}
                from app.services.embedding_truncation_policy import truncate_for_embedding
                text = truncate_for_embedding(text)
                embedding = await generate_embedding(text)
                if embedding:
                    row.embedding_mm = embedding
                    await db.commit()
                    return {"status": "done", "table": table, "row_id": row_id, "dim": len(embedding)}
                else:
                    return {"status": "skipped", "table": table, "row_id": row_id, "reason": "embedding_failed"}
        finally:
            await engine.dispose()
            await redis_client.aclose()

    try:
        return asyncio.run(_run())
    except Exception as e:
        logger.error(f"recalc_one_embedding({table}:{row_id}) 失败: {e}", exc_info=True)
        raise self.retry(exc=e)


@celery_app.task(name="app.services.embedding_recalc.recalc_all_embeddings")
def recalc_all_embeddings(table: str, batch_size: int = 50):
    """全表重算入口: 找出 embedding IS NULL 的行, 分批派发到 recalc_one_embedding.

    Args:
        table: 表名 (字符串, 必填)
        batch_size: 一次派发多少条任务 (整数, 默认 50)

    Returns:
        {"dispatched": int, "table": str, "total": int, "pending": int}
    """
    from sqlalchemy import select, func

    async def _run():
        Model = _import_model_class(table)
        engine, redis_client, session_factory = _setup_independent_async_env()
        try:
            async with session_factory() as db:
                # 2026-12-05: knowledge 表只给 kb 行算父向量 —— drive 行的 content 是
                # ``[drive upload] <文件名>`` 占位串，给占位串算向量等于把文件名塞进
                # 父向量索引（drive 的检索走 chunk 向量，父向量对它没有意义）。
                scope_filters = []
                if table == "knowledge":
                    scope_filters.append(Model.storage_mode == "kb")
                    scope_filters.append(Model.deleted_at.is_(None))
                total = await db.scalar(select(func.count(Model.id)))
                # 2026-11-17: 切 embedding_mm (1536d, MiniMax embo-01) — 统计与选行走新列
                pending = await db.scalar(
                    select(func.count(Model.id)).where(
                        Model.embedding_mm.is_(None), *scope_filters
                    )
                )
                result = await db.execute(
                    select(Model.id)
                    .where(Model.embedding_mm.is_(None), *scope_filters)
                    .limit(batch_size)
                )
                row_ids = [r[0] for r in result.fetchall()]
                for row_id in row_ids:
                    recalc_one_embedding.delay(table, row_id)
                # 写初始进度 (done = 还没人更新过)
                await _update_progress(
                    redis_client, table,
                    done=(total - pending) if total else 0,
                    total=total or 0,
                )
                logger.info(
                    f"recalc_all_embeddings({table}): 派发 {len(row_ids)} 条 "
                    f"(总 {total}, 待 {pending}, batch_size={batch_size})"
                )
                return {
                    "dispatched": len(row_ids),
                    "table": table,
                    "total": total or 0,
                    "pending": pending or 0,
                }
        finally:
            await engine.dispose()
            await redis_client.aclose()

    try:
        return asyncio.run(_run())
    except Exception as e:
        logger.error(f"recalc_all_embeddings({table}) 失败: {e}", exc_info=True)
        return {"error": str(e), "table": table}


@celery_app.task(
    name="app.services.embedding_recalc.recalc_missing_embeddings_task",
    bind=True,
    max_retries=1,
)
def recalc_missing_embeddings_task(self, batch_size: int = 50, chunk_batch_size: int = 200):
    """定期兜底：把「缺向量」的行/块补上，**不需要人工跑 scripts/reindex_all.py**。

    2026-12-05 之前 ``recalc_all_embeddings`` 虽然注册在 celery imports 里，却
    **没有任何 beat 条目** —— 只有手动执行 ``scripts/reindex_all.py`` 才会跑。
    于是任何一次 embedding 后端抖动留下的空洞都不会自愈（实测 25 条 kb 行无父向量、
    70 条 drive chunk 无 chunk 向量，躺了一个多月）。

    本任务只**派发**（``recalc_one_embedding.delay``），真正的编码在单条任务里做，
    因此单条失败不影响整批，也不会长时间占住 beat worker。

    选行口径（两处都不能少）：
      * ``knowledge``：``embedding_mm IS NULL`` 且 ``storage_mode='kb'``
        —— drive 行的正文是占位串，给占位串算向量等于把文件名塞进向量索引。
      * ``knowledge_chunks``：``embedding_mm IS NULL`` 且父行未软删；
        drive 与 kb 的 chunk 都算（两者都是真实解析正文）。

    Returns:
        ``{"knowledge": n, "knowledge_chunks": m}``
    """

    async def _run():
        from sqlalchemy import select

        from app.models.knowledge import Knowledge
        from app.models.knowledge_chunk import KnowledgeChunk

        engine, redis_client, session_factory = _setup_independent_async_env()
        try:
            async with session_factory() as db:
                k_ids = [
                    r[0]
                    for r in (
                        await db.execute(
                            select(Knowledge.id)
                            .where(
                                Knowledge.embedding_mm.is_(None),
                                Knowledge.storage_mode == "kb",
                                Knowledge.deleted_at.is_(None),
                            )
                            .order_by(Knowledge.id.asc())
                            .limit(max(0, batch_size))
                        )
                    ).fetchall()
                ]
                c_ids = [
                    r[0]
                    for r in (
                        await db.execute(
                            select(KnowledgeChunk.id)
                            .join(Knowledge, Knowledge.id == KnowledgeChunk.knowledge_id)
                            .where(
                                KnowledgeChunk.embedding_mm.is_(None),
                                Knowledge.deleted_at.is_(None),
                            )
                            .order_by(KnowledgeChunk.id.asc())
                            .limit(max(0, chunk_batch_size))
                        )
                    ).fetchall()
                ]
        finally:
            await engine.dispose()
            await redis_client.aclose()

        for kid in k_ids:
            recalc_one_embedding.delay("knowledge", kid)
        for cid in c_ids:
            recalc_one_embedding.delay("knowledge_chunks", cid)
        logger.info(
            "recalc_missing_embeddings: 派发 knowledge=%d knowledge_chunks=%d",
            len(k_ids),
            len(c_ids),
        )
        return {"knowledge": len(k_ids), "knowledge_chunks": len(c_ids)}

    try:
        return asyncio.run(_run())
    except Exception as exc:  # 兜底任务失败不该无限重试（下一轮 beat 会再来）
        logger.error("recalc_missing_embeddings_task 失败: %s", exc, exc_info=True)
        return {"error": str(exc)}


@celery_app.task(name="app.services.embedding_recalc.get_progress")
def get_progress(table: str):
    """查询某表的重算进度 (从 Redis)"""
    async def _run():
        engine, redis_client, session_factory = _setup_independent_async_env()
        try:
            data = await redis_client.get(f"embedding_recompute:progress:{table}")
            if data:
                return json.loads(data)
            return {"table": table, "status": "no_data"}
        finally:
            await engine.dispose()
            await redis_client.aclose()

    try:
        return asyncio.run(_run())
    except Exception as e:
        return {"table": table, "error": str(e)}
