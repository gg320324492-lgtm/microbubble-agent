#!/usr/bin/env python
"""知识入库存量回填（2026-12-05）—— 默认 dry-run，``--write`` 才写库。

## 为什么需要它

「知识入库」在 2026-12-05 之前有三条互相抢行的实现，谁先把行标 ``done``，
另外两条就再也看不到它。实测留下的缺口（只读 SQL 复核过）：

| 缺口 | 数量 | 来源 |
|---|---|---|
| kb 行没有 chunk | 25 | polling 只做 LLM 分析就标 done |
| kb 行没有父向量 | 25 | 同上 |
| kb 行没有 summary | 28 | 21 条 auto_research 直写 done、2 条 drive_extracted、2 条 failed、1 条 partial、2 条其它 |
| drive chunk 没有 ``embedding_mm`` | 70 | 索引时 embedding 后端抖动 |
| drive 行永远停在 ``pending`` | 20 | drive 索引跑完从不回写状态 |
| drive 占位行的垃圾分析字段 | 278 | LLM 拿 ``[drive upload] <文件名>`` 占位串分析 |

## 它做什么

1. **kb 行**：调用唯一管线 ``rag_auto_ingest_service.ingest_one``（``claimed=False``）。
   管线只补缺失的阶段（已有向量跳过、chunk 齐了跳过、已有摘要跳过），因此一次调用
   能同时修 chunk / 父向量 / summary / tsvector / BM25。补不出来的（content 为空等）
   由管线如实落 ``failed``/``partial`` 并写原因。
2. **drive chunk 向量**：逐 chunk 批量 embedding，失败如实记录。
3. **drive pending 行**：先回填缺向量的 chunk；0 chunk 的调 ``index_drive_content``
   重新下载解析；最后按「chunk 齐全且全有向量 = done / 有 chunk 缺向量 = partial /
   0 chunk = failed（写原因）」收尾。**2997 是 ``[file_request] token=...`` 占位行，
   永远不打印 content**（只打印 id / 文件名 / 是否占位）。
4. **drive 占位行垃圾字段**：清掉 summary / category / topic / tags / key_concepts /
   related_topics / knowledge_type / entities / quality_score。判据是
   ``content LIKE '[drive upload]%'`` —— 实测这类行**没有一条**有真实解析正文
   （有真实正文的 drive 行其分析是有效的，不能一并清）。

## 关于 ``search_text IS NULL``（订正一个前提）

任务书里「191 行 ``search_text IS NULL`` ⇒ 全文检索召不到」**这个前提不成立**：
``knowledge.content_tsvector``（由 ``search_text`` 生成的 GENERATED 列）
**全仓没有任何查询消费它** —— 实测 grep 全部 ``content_tsvector`` /
``plainto_tsquery`` / ``@@`` 引用，命中的只有 ``knowledge_page_transcripts``
那条独立召回路（``page_transcript_retriever.py``）；
``paragraph_retriever`` 的「tsvector」臂实际是 ``knowledge_chunks.content``
上的 ``ILIKE``。⇒ **NULL 的 ``search_text`` 在现役检索链路里不降级任何东西**。

本脚本仍然会补 kb 行的 ``search_text``（它是未来 tsvector 路的输入，且写起来便宜），
但**不再把它当缺口**；另外**软删除的 kb 行里 ``search_text IS NULL`` 的条数只在
dry-run 里报告、不修**（软删行不进任何检索语料，`knowledge_polling` /
`rag_auto_ingest` / 本脚本的选行谓词都带 ``deleted_at IS NULL``）。

## 安全约定（照任务书）

* 默认 dry-run：只统计与打印，**不调用 embedding / LLM**（dry-run 花钱等于副作用）。
* ``--write`` 前先在**同一会话**里建带日期的备份表（纯 SQL ``CREATE TABLE AS SELECT``，
  不经过 ORM，因此不会被 autoflush 把改后行刷进备份）。
* 备份表已存在而仍有行要改 → **拒绝执行**（不静默覆盖上次的备份）。
* 写后回读验证：缺口计数必须归零，或每条残留都有明确原因；否则**非零退出**。
* embedding 逐条限速、LLM 逐条限速 + 超时；失败写进 ``meta.ingest_error``，不吞异常。

## 用法（容器内）

    python scripts/backfill_knowledge_ingest.py                 # dry-run，看计划
    python scripts/backfill_knowledge_ingest.py --write         # 真写（主会话执行）
    python scripts/backfill_knowledge_ingest.py --write --scopes kb,drive_chunks
    python scripts/backfill_knowledge_ingest.py --write --delay 2.0 --timeout 240

退出码：0 = 干净（或 dry-run 成功）；1 = 写后仍有无法解释的残留；2 = 参数/环境错误。
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Dict, List, Optional, Sequence

sys.path.insert(0, "/app")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("backfill_knowledge_ingest")

BACKUP_SUFFIX = datetime.now(timezone.utc).strftime("%Y%m%d")

#: 占位正文前缀。drive 行上传时写的就是它；有真实正文的行不以它开头。
PLACEHOLDER_PREFIX = "[drive upload]"

#: 占位行上由「拿占位串做 LLM 分析」产生的字段（要清）。
PLACEHOLDER_ANALYSIS_FIELDS = (
    "summary",
    "category",
    "topic",
    "tags",
    "key_concepts",
    "related_topics",
    "knowledge_type",
    "entities",
    "quality_score",
)

SCOPES = ("kb", "drive_chunks", "drive_pending", "drive_placeholder")


# ============================================================
# 计划（只读）
# ============================================================


@dataclass
class Plan:
    kb_rows: List[dict] = field(default_factory=list)
    drive_chunk_ids: List[int] = field(default_factory=list)
    drive_pending: List[dict] = field(default_factory=list)
    placeholder_rows: List[dict] = field(default_factory=list)
    #: **只报告不修**：软删除 kb 行里 ``search_text IS NULL`` 的条数。
    #: 软删行不进任何检索语料（所有选行谓词都带 ``deleted_at IS NULL``），
    #: 所以这不是缺口；但脚本要把它说出来，否则「191 行 NULL」这个数字
    #: 与本脚本能修的 22 行之间会有一笔无人认领的差额。
    deleted_kb_null_search_text: int = 0

    @property
    def knowledge_ids(self) -> List[int]:
        ids = {r["id"] for r in self.kb_rows}
        ids |= {r["id"] for r in self.drive_pending}
        ids |= {r["id"] for r in self.placeholder_rows}
        return sorted(ids)

    def summary(self) -> str:
        return (
            f"kb_rows={len(self.kb_rows)} "
            f"drive_chunks={len(self.drive_chunk_ids)} "
            f"drive_pending={len(self.drive_pending)} "
            f"placeholder_rows={len(self.placeholder_rows)} "
            f"deleted_kb_null_search_text={self.deleted_kb_null_search_text}"
        )


async def build_plan(db, scopes: Sequence[str]) -> Plan:
    from sqlalchemy import text

    plan = Plan()

    if "kb" in scopes:
        rows = (
            await db.execute(
                text(
                    """
                    SELECT k.id, k.title,
                           (SELECT count(*) FROM knowledge_chunks c
                             WHERE c.knowledge_id = k.id) AS chunk_count,
                           (k.embedding_mm IS NOT NULL) AS has_embedding,
                           coalesce(btrim(k.summary), '') <> '' AS has_summary,
                           coalesce(btrim(k.search_text), '') <> '' AS has_search_text,
                           k.analysis_status
                      FROM knowledge k
                     WHERE k.deleted_at IS NULL
                       AND k.storage_mode = 'kb'
                       AND (
                            NOT EXISTS (SELECT 1 FROM knowledge_chunks c
                                         WHERE c.knowledge_id = k.id)
                         OR k.embedding_mm IS NULL
                         OR coalesce(btrim(k.summary), '') = ''
                         OR coalesce(btrim(k.search_text), '') = ''
                       )
                     ORDER BY k.id
                    """
                )
            )
        ).mappings().all()
        plan.kb_rows = [dict(r) for r in rows]

        # 只报告不修：软删除 kb 行的 search_text 缺口（软删行不进检索语料）。
        plan.deleted_kb_null_search_text = int(
            await db.scalar(
                text(
                    """
                    SELECT count(*) FROM knowledge k
                     WHERE k.deleted_at IS NOT NULL
                       AND k.storage_mode = 'kb'
                       AND coalesce(btrim(k.search_text), '') = ''
                    """
                )
            )
            or 0
        )

    if "drive_chunks" in scopes:
        rows = (
            await db.execute(
                text(
                    """
                    SELECT c.id
                      FROM knowledge_chunks c
                      JOIN knowledge k ON k.id = c.knowledge_id
                     WHERE c.embedding_mm IS NULL
                       AND k.deleted_at IS NULL
                       AND k.storage_mode = 'drive'
                     ORDER BY c.id
                    """
                )
            )
        ).scalars().all()
        plan.drive_chunk_ids = [int(x) for x in rows]

    if "drive_pending" in scopes:
        rows = (
            await db.execute(
                text(
                    """
                    SELECT k.id, k.file_name,
                           (SELECT count(*) FROM knowledge_chunks c
                             WHERE c.knowledge_id = k.id) AS chunk_count,
                           (SELECT count(*) FROM knowledge_chunks c
                             WHERE c.knowledge_id = k.id
                               AND c.embedding_mm IS NULL) AS missing_emb,
                           (k.content LIKE :prefix) AS is_placeholder
                      FROM knowledge k
                     WHERE k.deleted_at IS NULL
                       AND k.storage_mode = 'drive'
                       AND k.analysis_status = 'pending'
                     ORDER BY k.id
                    """
                ),
                {"prefix": PLACEHOLDER_PREFIX + "%"},
            )
        ).mappings().all()
        plan.drive_pending = [dict(r) for r in rows]

    if "drive_placeholder" in scopes:
        rows = (
            await db.execute(
                text(
                    """
                    SELECT k.id, k.file_name
                      FROM knowledge k
                     WHERE k.deleted_at IS NULL
                       AND k.storage_mode = 'drive'
                       AND k.content LIKE :prefix
                       AND (
                            k.summary IS NOT NULL OR k.category IS NOT NULL
                         OR k.topic IS NOT NULL OR k.tags IS NOT NULL
                         OR k.key_concepts IS NOT NULL OR k.related_topics IS NOT NULL
                         OR k.knowledge_type IS NOT NULL OR k.quality_score IS NOT NULL
                         -- entities 单独判非空：实测 213 条占位行是 ``[]`` 空数组
                         -- （解析器写的空壳），清它们没有意义，也会把「278 条」
                         -- 这个口径放大成 397。
                         OR jsonb_array_length(
                                coalesce(k.entities::jsonb, '[]'::jsonb)
                            ) > 0
                       )
                     ORDER BY k.id
                    """
                ),
                {"prefix": PLACEHOLDER_PREFIX + "%"},
            )
        ).mappings().all()
        plan.placeholder_rows = [dict(r) for r in rows]

    return plan


def print_plan(plan: Plan) -> None:
    print("=" * 78)
    print("知识入库回填计划（dry-run 默认；--write 才写库）")
    print("=" * 78)
    print(f"合计: {plan.summary()}")
    if plan.kb_rows:
        print("\n[kb] 缺 chunk / 父向量 / summary / search_text 的行：")
        for r in plan.kb_rows:
            print(
                f"  id={r['id']:<6} chunks={r['chunk_count']:<3} "
                f"emb={'Y' if r['has_embedding'] else 'N'} "
                f"summary={'Y' if r['has_summary'] else 'N'} "
                f"tsv={'Y' if r['has_search_text'] else 'N'} "
                f"status={r['analysis_status']:<8} {r['title'][:40]}"
            )
    if plan.drive_chunk_ids:
        print(f"\n[drive_chunks] drive 行缺向量的 chunk: {len(plan.drive_chunk_ids)} 个 (id 前 20: {plan.drive_chunk_ids[:20]})")
    if plan.deleted_kb_null_search_text:
        print(
            f"\n[只报告不修] 软删除的 kb 行里 search_text 为空: "
            f"{plan.deleted_kb_null_search_text} 条"
            f"（软删行不进检索语料，所有选行谓词都带 deleted_at IS NULL）"
        )
    if plan.drive_pending:
        print("\n[drive_pending] 永远 pending 的 drive 行：")
        for r in plan.drive_pending:
            # ⚠️ 绝不打印 content（2997 含 token 前缀），只打 id / 文件名 / 是否占位
            print(
                f"  id={r['id']:<6} chunks={r['chunk_count']:<3} "
                f"missing_emb={r['missing_emb']:<3} "
                f"placeholder={'Y' if r['is_placeholder'] else 'N'} "
                f"{r['file_name']}"
            )
    if plan.placeholder_rows:
        print(
            f"\n[drive_placeholder] 待清垃圾分析字段的占位行: "
            f"{len(plan.placeholder_rows)} 条 (判据 content LIKE '{PLACEHOLDER_PREFIX}%')"
        )
        for r in plan.placeholder_rows[:10]:
            print(f"  id={r['id']:<6} {r['file_name']}")
        if len(plan.placeholder_rows) > 10:
            print(f"  ... 其余 {len(plan.placeholder_rows) - 10} 条省略")
    print()


# ============================================================
# 备份
# ============================================================


async def _table_exists(db, name: str) -> bool:
    from sqlalchemy import text

    return bool(
        await db.scalar(text("SELECT to_regclass(:n) IS NOT NULL"), {"n": name})
    )


async def ensure_backups(db, plan: Plan, *, knowledge_ids: List[int], chunk_ids: List[int]) -> Dict[str, str]:
    """先建备份表（纯 SQL，不经过 ORM），再返回表名。

    已存在而仍有行要改 ⇒ 抛错拒绝执行（不静默覆盖上一次的备份）。
    """
    from sqlalchemy import text

    names = {
        "knowledge": f"knowledge_backfill_{BACKUP_SUFFIX}_backup",
        "chunks": f"knowledge_chunks_backfill_{BACKUP_SUFFIX}_backup",
    }

    if knowledge_ids:
        name = names["knowledge"]
        if await _table_exists(db, name):
            raise RuntimeError(
                f"备份表 {name} 已存在 —— 上一次回填可能未完成。"
                f"请先人工核对/归档该表（不要直接删），再重跑。"
            )
        await db.execute(
            text(
                f'CREATE TABLE "{name}" AS '
                f"SELECT * FROM knowledge WHERE id = ANY(:ids)"
            ),
            {"ids": knowledge_ids},
        )
        logger.info("已建备份表 %s (%d 行)", name, len(knowledge_ids))

    if chunk_ids:
        name = names["chunks"]
        if await _table_exists(db, name):
            raise RuntimeError(
                f"备份表 {name} 已存在 —— 上一次回填可能未完成。"
                f"请先人工核对/归档该表（不要直接删），再重跑。"
            )
        await db.execute(
            text(
                f'CREATE TABLE "{name}" AS '
                f"SELECT * FROM knowledge_chunks WHERE id = ANY(:ids)"
            ),
            {"ids": chunk_ids},
        )
        logger.info("已建备份表 %s (%d 行)", name, len(chunk_ids))

    # 建表必须先落盘，之后的 ORM 修改才不会被卷进备份
    await db.commit()
    return names


# ============================================================
# 执行
# ============================================================


async def apply_kb_rows(db, plan: Plan, *, delay: float, timeout: float) -> Dict[str, int]:
    """kb 行：逐条跑唯一管线（只补缺失阶段）。"""
    from app.services.rag_auto_ingest_service import (
        STATE_DONE,
        STATE_FAILED,
        STATE_PARTIAL,
        TERMINAL_ANALYSIS_STATES,
        ingest_one,
        reset_to_pending,
    )

    stats = {"done": 0, "partial": 0, "failed": 0}
    for row in plan.kb_rows:
        kid = row["id"]
        try:
            from app.models.knowledge import Knowledge

            k = await db.get(Knowledge, kid)
            if k is None:
                stats["failed"] += 1
                continue

            # 先把「已标终态但实际有缺口」的行**显式**打回 pending。
            #
            # 为什么需要这一步：状态机禁止 done -> partial（防一次失败的重跑抹掉
            # 一条已经合格的行）。而这些行恰恰是「标了 done 却缺 chunk/向量/摘要」
            # —— 它们的状态本身就在说谎（类 20.220）。先打回 pending 是**刻意重置**
            # （状态机里 pending 是合法目标），之后管线落到的终态才是诚实的：
            # 补得齐就是 done，补不齐就是 failed/partial 并带原因。
            #
            # 用所有者的 ``reset_to_pending``（而不是自己 transition）：它同时把
            # ``meta.ingest_attempts`` 归零 —— 该计数只增不减，不归零的话这行
            # 一旦落 partial 就立刻撞上 ``MAX_INGEST_ATTEMPTS``，beat 再也不会重试。
            # 重置原因写 ``meta.ingest_note``（**不写** ``ingest_stages``，
            # 后者的契约是「阶段名 → ok|skipped|failed」）。
            if k.analysis_status in TERMINAL_ANALYSIS_STATES:
                reset_to_pending(k, reason="backfill_gap")
                await db.commit()

            outcome = await asyncio.wait_for(
                ingest_one(db, k, claimed=False), timeout=timeout
            )
            await db.commit()
            if outcome.state == STATE_DONE:
                stats["done"] += 1
            elif outcome.state == STATE_PARTIAL:
                stats["partial"] += 1
            else:
                stats["failed"] += 1
            logger.info(
                "kb id=%s -> %s stages=%s %s",
                kid,
                outcome.state,
                outcome.stages,
                outcome.error_summary,
            )
        except asyncio.TimeoutError:
            await db.rollback()
            stats["failed"] += 1
            logger.error("kb id=%s 超时(>%.0fs)，保持原状", kid, timeout)
        except Exception as exc:
            await db.rollback()
            stats["failed"] += 1
            logger.exception("kb id=%s 回填失败: %s", kid, exc)
        await asyncio.sleep(delay)
    return stats


async def apply_drive_chunks(db, plan: Plan, *, batch_size: int = 16) -> Dict[str, int]:
    """**drive 行**的 chunk 缺向量：批量 embedding 回填，失败如实计数。

    选行谓词（``build_plan`` 的 ``drive_chunks`` scope）带 ``storage_mode='drive'``，
    与本函数名一致 —— kb 行的 chunk 向量归唯一管线
    （``rag_auto_ingest_service._stage_chunks``），不由本函数碰。
    """
    from sqlalchemy import select

    from app.models.knowledge_chunk import KnowledgeChunk
    from app.services.embedding_service import generate_embeddings
    from app.services.embedding_truncation_policy import truncate_for_embedding

    stats = {"embedded": 0, "failed": 0}
    ids = plan.drive_chunk_ids
    for start in range(0, len(ids), batch_size):
        batch_ids = ids[start : start + batch_size]
        rows = (
            await db.execute(
                select(KnowledgeChunk).where(KnowledgeChunk.id.in_(batch_ids))
            )
        ).scalars().all()
        if not rows:
            continue
        texts = [truncate_for_embedding(r.content or "") for r in rows]
        try:
            embeddings = await generate_embeddings(texts)
        except Exception as exc:
            logger.exception("drive chunk 批量 embedding 异常 (ids=%s): %s", batch_ids, exc)
            stats["failed"] += len(rows)
            continue
        if not embeddings or len(embeddings) != len(rows):
            logger.error(
                "drive chunk 批量 embedding 返回数量不符 (期望 %d, 实得 %s)",
                len(rows),
                None if embeddings is None else len(embeddings),
            )
            stats["failed"] += len(rows)
            continue
        for row, emb in zip(rows, embeddings):
            if emb is None:
                stats["failed"] += 1
                continue
            row.embedding_mm = emb
            stats["embedded"] += 1
        await db.commit()
        logger.info(
            "drive chunk 批次 %d-%d: 已回填 %d", start, start + len(rows), stats["embedded"]
        )
    return stats


async def apply_drive_pending(
    db, plan: Plan, *, session_factory, delay: float, timeout: float
) -> Dict[str, int]:
    """永远 pending 的 drive 行：补向量 / 重解析 / 如实收尾。"""
    from sqlalchemy import text

    from app.models.knowledge import Knowledge
    from app.services.drive_index_service import (
        finalize_drive_ingest_state,
        index_drive_content,
    )

    stats = {"done": 0, "partial": 0, "failed": 0}

    for row in plan.drive_pending:
        kid = int(row["id"])
        try:
            k = await db.get(Knowledge, kid)
            if k is None:
                stats["failed"] += 1
                continue

            # 1) 0 chunk 且不是占位请求 → 重新解析（下载 + 分块 + 向量）
            if row["chunk_count"] == 0 and not row["is_placeholder"]:
                try:
                    result = await asyncio.wait_for(
                        index_drive_content(kid, session_factory), timeout=timeout
                    )
                    logger.info("drive id=%s 重新索引: %s", kid, result)
                except asyncio.TimeoutError:
                    logger.error("drive id=%s 重新索引超时(>%.0fs)", kid, timeout)
                except Exception as exc:
                    logger.exception("drive id=%s 重新索引失败: %s", kid, exc)

            # 2) 重新统计（索引可能刚写入 chunk）
            counts = (
                await db.execute(
                    text(
                        """
                        SELECT count(*) AS total,
                               count(*) FILTER (WHERE embedding_mm IS NULL) AS missing
                          FROM knowledge_chunks WHERE knowledge_id = :kid
                        """
                    ),
                    {"kid": kid},
                )
            ).mappings().one()
            total, missing = int(counts["total"]), int(counts["missing"])

            # 3) 有 chunk 缺向量 → 批量补齐
            if total and missing:
                ids = (
                    await db.execute(
                        text(
                            "SELECT id FROM knowledge_chunks "
                            "WHERE knowledge_id = :kid AND embedding_mm IS NULL"
                        ),
                        {"kid": kid},
                    )
                ).scalars().all()
                sub_plan = Plan(drive_chunk_ids=[int(x) for x in ids])
                sub = await apply_drive_chunks(db, sub_plan)
                missing -= sub["embedded"]
                logger.info(
                    "drive id=%s chunk 向量补 %d/%d (失败 %d)",
                    kid,
                    sub["embedded"],
                    len(ids),
                    sub["failed"],
                )

            # 4) 收尾（复用与索引服务一致的判据）
            #
            # 状态**必须**走 drive 行生命周期的所有者
            # （``drive_index_service.finalize_drive_ingest_state``）——
            # 脚本自己赋值会被 ``tests/test_knowledge_ingest_single_owner.py`` 判为越权，
            # 更重要的是：脚本与索引服务各写一套判据，迟早漂移（类 20.220）。
            k = await db.get(Knowledge, kid)
            if k is None:
                continue
            if total and missing <= 0:
                reason = ""
                stats["done"] += 1
            elif total:
                reason = f"drive chunks without embedding: {missing}/{total}"
                stats["partial"] += 1
            else:
                reason = (
                    "file_request placeholder row (no real file content)"
                    if row["is_placeholder"]
                    else "drive index produced no chunks"
                )
                stats["failed"] += 1
                logger.warning("drive id=%s 收尾 failed: %s", kid, reason)
            finalize_drive_ingest_state(
                k,
                chunks=total,
                missing_embeddings=missing,
                reason=reason,
            )
            await db.commit()
            logger.info(
                "drive id=%s -> %s (chunks=%d missing=%d)",
                kid,
                k.analysis_status,
                total,
                missing,
            )
        except Exception as exc:
            await db.rollback()
            stats["failed"] += 1
            logger.exception("drive id=%s 处理失败: %s", kid, exc)
        await asyncio.sleep(delay)
    return stats


async def apply_placeholder_cleanup(db, plan: Plan) -> Dict[str, int]:
    """清掉 drive 占位行上由占位串分析出来的垃圾字段。"""
    from app.models.knowledge import Knowledge

    stats = {"cleared": 0}
    for row in plan.placeholder_rows:
        kid = int(row["id"])
        k = await db.get(Knowledge, kid)
        if k is None:
            continue
        # 双保险：再核一次正文仍是占位串（防止统计与写入之间被替换）
        if not (k.content or "").startswith(PLACEHOLDER_PREFIX):
            logger.warning("drive id=%s 正文已不是占位串，跳过清理", kid)
            continue
        for field_name in PLACEHOLDER_ANALYSIS_FIELDS:
            if field_name == "entities":
                # entities 是 JSONB 数组列：写 NULL 会让「解析器写了 [] 空壳」
                # 这类行也变成 NULL（无害但不一致）。这里只在**确实有内容**时清，
                # 空数组原样保留 —— 与选行谓词里的 jsonb_array_length > 0 对齐。
                if k.entities and len(k.entities) > 0:
                    k.entities = []
                continue
            setattr(k, field_name, None)
        meta = dict(k.meta or {})
        meta["placeholder_analysis_cleared_at"] = datetime.now(timezone.utc).replace(
            tzinfo=None
        ).isoformat()
        k.meta = meta
        stats["cleared"] += 1
        if stats["cleared"] % 50 == 0:
            await db.commit()
            logger.info("占位行已清理 %d/%d", stats["cleared"], len(plan.placeholder_rows))
    await db.commit()
    return stats


# ============================================================
# 验证（写后回读）
# ============================================================


async def verify(db) -> Dict[str, object]:
    """写后回读：缺口计数必须归零，或残留必须有明确原因。"""
    from sqlalchemy import text

    result: Dict[str, object] = {}

    result["kb_no_chunk"] = int(
        await db.scalar(
            text(
                """
                SELECT count(*) FROM knowledge k
                 WHERE k.deleted_at IS NULL AND k.storage_mode='kb'
                   AND NOT EXISTS (SELECT 1 FROM knowledge_chunks c WHERE c.knowledge_id=k.id)
                """
            )
        )
        or 0
    )
    result["kb_no_embedding"] = int(
        await db.scalar(
            text(
                "SELECT count(*) FROM knowledge WHERE deleted_at IS NULL "
                "AND storage_mode='kb' AND embedding_mm IS NULL"
            )
        )
        or 0
    )
    result["kb_no_summary"] = int(
        await db.scalar(
            text(
                "SELECT count(*) FROM knowledge WHERE deleted_at IS NULL "
                "AND storage_mode='kb' AND coalesce(btrim(summary),'')=''"
            )
        )
        or 0
    )
    result["drive_chunk_no_embedding"] = int(
        await db.scalar(
            text(
                "SELECT count(*) FROM knowledge_chunks c "
                "JOIN knowledge k ON k.id=c.knowledge_id "
                "WHERE c.embedding_mm IS NULL AND k.deleted_at IS NULL"
            )
        )
        or 0
    )
    result["drive_pending"] = int(
        await db.scalar(
            text(
                "SELECT count(*) FROM knowledge WHERE deleted_at IS NULL "
                "AND storage_mode='drive' AND analysis_status='pending'"
            )
        )
        or 0
    )
    result["placeholder_with_analysis"] = int(
        await db.scalar(
            text(
                """
                SELECT count(*) FROM knowledge
                 WHERE deleted_at IS NULL AND storage_mode='drive'
                   AND content LIKE :prefix
                   AND (summary IS NOT NULL OR category IS NOT NULL OR tags IS NOT NULL
                        OR key_concepts IS NOT NULL OR quality_score IS NOT NULL
                        OR topic IS NOT NULL OR related_topics IS NOT NULL
                        OR knowledge_type IS NOT NULL
                        OR jsonb_array_length(coalesce(entities::jsonb, '[]'::jsonb)) > 0)
                """
            ),
            {"prefix": PLACEHOLDER_PREFIX + "%"},
        )
        or 0
    )
    return result


def explain_residuals(snapshot: Dict[str, object]) -> List[str]:
    """把「允许的残留」与「真缺口」分开。"""
    notes: List[str] = []
    # kb 行可能因 content 为空 / 分块器 0 chunk 而无法补齐 —— 这是明确结论不是缺口，
    # 但脚本仍要把数量报出来，由人决定是否修数据。
    for key in ("kb_no_chunk", "kb_no_embedding", "kb_no_summary", "drive_chunk_no_embedding", "placeholder_with_analysis"):
        if int(snapshot.get(key) or 0) > 0:
            notes.append(f"{key}={snapshot[key]}（未归零，需人工确认原因）")
    if int(snapshot.get("drive_pending") or 0) > 0:
        notes.append(
            f"drive_pending={snapshot['drive_pending']}（回填后仍 pending 的 drive 行，"
            f"应已带 meta.ingest_error）"
        )
    return notes


# ============================================================
# main
# ============================================================


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="知识入库存量回填（默认 dry-run）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument(
        "--write", action="store_true", help="真写库（默认只统计与打印计划）"
    )
    ap.add_argument(
        "--scopes",
        default=",".join(SCOPES),
        help=f"逗号分隔，可选: {','.join(SCOPES)}（默认全部）",
    )
    ap.add_argument(
        "--delay", type=float, default=1.0, help="kb/drive 行之间的限速秒数（默认 1.0）"
    )
    ap.add_argument(
        "--timeout", type=float, default=180.0, help="单行处理超时秒数（默认 180）"
    )
    return ap.parse_args(argv)


async def main_async(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    scopes = [s.strip() for s in args.scopes.split(",") if s.strip()]
    unknown = [s for s in scopes if s not in SCOPES]
    if unknown:
        print(f"未知 scope: {unknown}（可选 {SCOPES}）", file=sys.stderr)
        return 2

    from app.core.celery_db import create_celery_engine_and_session

    engine, session_factory = create_celery_engine_and_session()
    db = session_factory()
    try:
        plan = await build_plan(db, scopes)
        print_plan(plan)
        if not args.write:
            print("dry-run：未写库。加 --write 执行（由主会话执行）。")
            return 0

        if not (
            plan.kb_rows or plan.drive_chunk_ids or plan.drive_pending or plan.placeholder_rows
        ):
            print("没有需要回填的行。")
            return 0

        chunk_ids = list(plan.drive_chunk_ids)
        # drive_pending 里缺向量的 chunk 也要备份
        if plan.drive_pending:
            from sqlalchemy import text

            extra = (
                await db.execute(
                    text(
                        """
                        SELECT c.id FROM knowledge_chunks c
                         WHERE c.embedding_mm IS NULL
                           AND c.knowledge_id = ANY(:ids)
                        """
                    ),
                    {"ids": [int(r["id"]) for r in plan.drive_pending]},
                )
            ).scalars().all()
            chunk_ids = sorted(set(chunk_ids) | {int(x) for x in extra})

        await ensure_backups(
            db, plan, knowledge_ids=plan.knowledge_ids, chunk_ids=chunk_ids
        )

        stats: Dict[str, Dict[str, int]] = {}
        if plan.kb_rows:
            stats["kb"] = await apply_kb_rows(
                db, plan, delay=args.delay, timeout=args.timeout
            )
        if plan.drive_chunk_ids:
            stats["drive_chunks"] = await apply_drive_chunks(db, plan)
        if plan.drive_pending:
            stats["drive_pending"] = await apply_drive_pending(
                db,
                plan,
                session_factory=session_factory,
                delay=args.delay,
                timeout=args.timeout,
            )
        if plan.placeholder_rows:
            stats["drive_placeholder"] = await apply_placeholder_cleanup(db, plan)

        print("\n写入统计：")
        for scope, value in stats.items():
            print(f"  {scope}: {value}")

        snapshot = await verify(db)
        print("\n回读验证（缺口计数）：")
        for key, value in snapshot.items():
            print(f"  {key}: {value}")

        residuals = explain_residuals(snapshot)
        if residuals:
            print("\n⚠️ 仍有未归零项：", file=sys.stderr)
            for note in residuals:
                print(f"  - {note}", file=sys.stderr)
            return 1
        print("\n✅ 全部缺口归零。")
        return 0
    finally:
        await db.close()
        await engine.dispose()


def main(argv: Optional[Sequence[str]] = None) -> int:
    try:
        return asyncio.run(main_async(argv))
    except RuntimeError as exc:
        # 备份表已存在等「拒绝执行」的显式错误
        print(f"拒绝执行：{exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # pragma: no cover — 顶层兜底
        logger.exception("回填失败: %s", exc)
        return 2


if __name__ == "__main__":
    sys.exit(main())
