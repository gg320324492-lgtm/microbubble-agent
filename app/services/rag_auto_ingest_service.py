"""知识入库（knowledge / knowledge_chunks）的**唯一管线**与**唯一状态机所有者**。

2026-12-05 重写（主指挥拍板「合并为一条管线并回填」）。

## 为什么重写

重写前有**三条**各自实现、互相抢同一批行的路径：

1. ``knowledge_polling_service``（beat 300s）只跑 LLM 分析，然后**直接把
   ``analysis_status`` 置 ``done``** —— 不产 chunk、不产向量、不写 tsvector/BM25。
   于是一条行一旦被它处理过，``rag_auto_ingest`` 就再也看不到它（选行条件是
   ``pending``），**永远不会有 chunk 与向量**。
2. ``rag_auto_ingest_service``（beat 3600s）做 embedding + chunk + tsvector + BM25，
   但**不做 LLM 分析** —— 于是 summary/category/tags 永远是空的。
3. ``knowledge_service._run_analyze_and_embed``（Celery，上传后立即触发）**又实现了一遍**
   embedding + chunk + tsvector + BM25 + LLM，并且自己算 final_status。

三者互相覆盖状态，任何一个先把行标成 ``done``，另外两个就再也不会处理它。
实测结果就是本任务要修的缺口：25 条 kb 行无 chunk、25 条无父向量、28 条无摘要。

## 现在的契约（**改这个文件前先读完**）

* 状态机词汇表：``pending / analyzing / ingesting / done / failed / partial``。
  合法转移见 ``ALLOWED_TRANSITIONS``；**唯一写入入口是 ``transition()``**。
* 管线顺序固定：**embedding → chunks（含 chunk 向量）→ search_text/tsvector →
  BM25 → LLM 分析（分类/标签/摘要/key_concepts）**。
  全部成功 → ``done``；embedding 失败 → ``failed``；其余任一步失败 → ``partial``，
  并把失败阶段与原因写进 ``meta.ingest_stage`` / ``meta.ingest_error``。
* 认领是**原子**的（``claim_for_ingest``：``UPDATE ... WHERE analysis_status='pending'``）。
  两个 beat 入口同时跑时，同一个 id 只会有一个成功认领，另一个 ``rowcount=0`` 跳过 ——
  这是「保留两个入口但都调用同一条管线」能安全并存的前提。
* 只有 ``storage_mode='kb'`` 的行属于本管线。``drive`` 行的正文是
  ``[drive upload] <文件名>`` 占位串，它的入库由 ``drive_index_service`` 负责
  （解析原文 → 分块 → 向量），那里是本模块之外的**另一个** drive 侧所有者。

## 入口

* ``auto_ingest_pending`` / ``auto_ingest_pending_files_task`` —— beat ``rag-auto-ingest-hourly``
* ``knowledge_polling_service.process_pending_knowledge`` —— beat ``process-pending-knowledge``
  （薄适配层，转调 ``run_pending_batch``，**不再有自己的实现**）
* ``knowledge_service._run_analyze_and_embed`` —— 上传/自动拓展后立即处理，核心步骤同样转调
  ``ingest_one``，只保留它自己的下游步骤（Neo4j / 多模态 / inline 后重刷索引）

## 不要做的事

* 不要在这里写 ``knowledge.analysis_status = ...`` 之外的旁路状态写入 ——
  ``tests/test_knowledge_ingest_single_owner.py`` 会扫 ``app/`` + ``scripts/`` 并报错。
* 不要为了「让某条行先看起来完成」而在失败时写 ``done``（类 20.220：状态字段不许撒谎）。
"""
import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.celery import celery_app
from app.core.celery_db import create_celery_engine_and_session
from app.models.knowledge import Knowledge

logger = logging.getLogger("microbubble.knowledge_ingest")

DEFAULT_LIMIT = 20
MAX_LIMIT = 50

# 2026-10-09 类 20.219 同源第 3 例: 只有知识库卡片 (storage_mode='kb') 才走
# 「当正文切 chunk + embedding」这条路。drive 行的 content 是占位串
# ``[drive upload] <file_name>``，当正文处理只会产垃圾 chunk 与垃圾分析。
INGESTABLE_STORAGE_MODE = "kb"


# ============================================================
# 状态机（唯一权威）
# ============================================================

STATE_PENDING = "pending"
STATE_ANALYZING = "analyzing"
STATE_INGESTING = "ingesting"
STATE_DONE = "done"
STATE_FAILED = "failed"
STATE_PARTIAL = "partial"

VALID_ANALYSIS_STATES = frozenset(
    {STATE_PENDING, STATE_ANALYZING, STATE_INGESTING, STATE_DONE, STATE_FAILED, STATE_PARTIAL}
)

#: 终态 = 管线不会再自动认领的状态（要重跑必须先回到 pending/analyzing）。
TERMINAL_ANALYSIS_STATES = frozenset({STATE_DONE, STATE_FAILED, STATE_PARTIAL})

#: 合法转移表。**自转移一律允许**（幂等重设同一状态）。
#:
#: 设计意图：
#:   * 只有 ``pending`` 能被自动认领（见 ``claim_for_ingest``）；
#:   * ``analyzing`` 与 ``ingesting`` 是两个在飞状态（前者=上传后立即处理，
#:     后者=beat 批量认领），两者都能收尾成终态，也能被人工/重跑打回 pending；
#:   * 终态之间允许「变好」（failed→done、partial→done、failed→partial），
#:     但 **done 不允许被降级** —— 一次失败的重跑不该抹掉一条已经合格的行。
ALLOWED_TRANSITIONS: Dict[str, frozenset] = {
    STATE_PENDING: frozenset(
        {STATE_ANALYZING, STATE_INGESTING, STATE_DONE, STATE_FAILED, STATE_PARTIAL}
    ),
    STATE_ANALYZING: frozenset({STATE_DONE, STATE_PARTIAL, STATE_FAILED, STATE_PENDING}),
    STATE_INGESTING: frozenset({STATE_DONE, STATE_PARTIAL, STATE_FAILED, STATE_PENDING}),
    STATE_DONE: frozenset({STATE_PENDING, STATE_ANALYZING, STATE_INGESTING}),
    STATE_PARTIAL: frozenset(
        {STATE_DONE, STATE_FAILED, STATE_PENDING, STATE_ANALYZING, STATE_INGESTING}
    ),
    STATE_FAILED: frozenset(
        {STATE_DONE, STATE_PARTIAL, STATE_PENDING, STATE_ANALYZING, STATE_INGESTING}
    ),
}

#: 管线阶段（顺序即执行顺序）。写进 ``meta.ingest_stage`` 的是**失败**的那一段。
STAGE_EMBEDDING = "embedding"
STAGE_CHUNKS = "chunks"
STAGE_SEARCH_TEXT = "search_text"
STAGE_BM25 = "bm25"
STAGE_ANALYSIS = "analysis"
PIPELINE_STAGES = (
    STAGE_EMBEDDING,
    STAGE_CHUNKS,
    STAGE_SEARCH_TEXT,
    STAGE_BM25,
    STAGE_ANALYSIS,
)


class AnalysisTransitionError(ValueError):
    """非法状态转移。调用方要么修正调用，要么显式 ``strict=False``。"""


def _utcnow_naive() -> datetime:
    """本仓 DB 列是 ``TIMESTAMP WITHOUT TIME ZONE``，存 naive UTC（类 20.251）。"""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _ingest_meta(knowledge: Knowledge) -> Dict[str, Any]:
    """读 ``meta`` 里 ``ingest_*`` 子键（JSONB 可变标志协议：改完必须整体回赋）。"""
    meta = getattr(knowledge, "meta", None)
    if not isinstance(meta, dict):
        return {}
    return {k: v for k, v in meta.items() if k.startswith("ingest_")}


#: LLM 分析会写的那几个列（重置/快照/退化守卫都按这一组处理）。
ANALYSIS_FIELDS: Tuple[str, ...] = (
    "summary",
    "category",
    "topic",
    "tags",
    "key_concepts",
    "entities",
    "related_topics",
    "knowledge_type",
)

#: ``meta.quality_score_source`` 的取值。管线算出来的分可以被管线自己覆盖；
#: 外部来源（qa-bench 评分等）一旦写进来，管线**不许**再改。
QUALITY_SCORE_SOURCE_PIPELINE = "pipeline"
QUALITY_SCORE_SOURCE_EXTERNAL = "external"


def transition(
    knowledge: Knowledge,
    new_state: str,
    *,
    error: str = "",
    stage: str = "",
    stages: Optional[Dict[str, str]] = None,
    note: Optional[Dict[str, Any]] = None,
    strict: bool = True,
) -> None:
    """把一行推进到 ``new_state`` —— **本仓唯一允许写 ``analysis_status`` 的函数**。

    Args:
        knowledge: ORM 行（或测试替身；缺 ``meta`` 属性时按空 dict 处理）
        new_state: ``VALID_ANALYSIS_STATES`` 之一
        error: 失败原因（成功时传空，会清掉旧原因）
        stage: 失败阶段（``PIPELINE_STAGES`` 之一）
        stages: 本次各阶段的 ``{stage: ok|skipped|failed}``，写进 ``meta.ingest_stages``。
            **键必须来自 ``PIPELINE_STAGES``** —— 调试信息请走 ``note``。
        note: 附加元数据，写进 ``meta.ingest_note``（**不进** ``ingest_stages``）。
            用于「为什么重置」「重置前的分析字段快照」这类非阶段信息。
        strict: 非法转移是否抛异常。仅「人工把行打回 pending」这类刻意重置才传 False

    Raises:
        AnalysisTransitionError: 状态词非法，或（strict 时）转移不在 ``ALLOWED_TRANSITIONS``
    """
    if new_state not in VALID_ANALYSIS_STATES:
        raise AnalysisTransitionError(f"未知 analysis_status: {new_state!r}")

    if stages is not None:
        # ``meta["ingest_stages"]`` 的契约是「阶段名 → ok|skipped|failed」。
        # 塞进非阶段键会让任何遍历它的读方看到不认识的阶段（类 20.220 的形状漂移）。
        unknown = sorted(set(stages) - set(PIPELINE_STAGES))
        if unknown:
            raise AnalysisTransitionError(
                f"stages 含非阶段键 {unknown}（合法: {list(PIPELINE_STAGES)}）；"
                f"调试信息请用 note="
            )

    current = getattr(knowledge, "analysis_status", None)
    if current is not None and current != new_state:
        allowed = ALLOWED_TRANSITIONS.get(current, frozenset())
        if new_state not in allowed:
            message = (
                f"非法状态转移 {current!r} -> {new_state!r} "
                f"(knowledge_id={getattr(knowledge, 'id', '?')})"
            )
            if strict:
                raise AnalysisTransitionError(message)
            # 非严格模式**不是**「硬写」，而是「放弃这次转移」：
            # 典型场景是回填时一行已经是 done，但某阶段这次没补成功 ——
            # 把 done 降级成 partial/failed 等于用一次失败的重跑抹掉已合格的行。
            # 人工重置（done -> pending）在 ALLOWED_TRANSITIONS 里，不受影响。
            logger.warning("[ingest] %s (strict=False, 保持原状态)", message)
            return

    # 整份 meta 回赋（JSONB 可变标志协议）。``ingest_attempts`` 由认领语句在
    # SQL 里自增，调用方必须在认领**之后**重新加载行再调本函数，否则会把
    # 自增前的旧值写回去（``run_pending_batch`` 正是先 claim 再 ``_load``）。
    base = dict(getattr(knowledge, "meta", None) or {})
    base["ingest_state"] = new_state
    base["ingest_updated_at"] = _utcnow_naive().isoformat()
    if stages is not None:
        base["ingest_stages"] = dict(stages)
    if note is not None:
        base["ingest_note"] = dict(note)
    if error:
        base["ingest_error"] = str(error)[:500]
        if stage:
            base["ingest_stage"] = stage
    else:
        base.pop("ingest_error", None)
        base.pop("ingest_stage", None)
    knowledge.meta = base
    knowledge.analysis_status = new_state


def reset_to_pending(
    knowledge: Knowledge,
    *,
    reason: str,
    clear_analysis: bool = False,
) -> bool:
    """把一行**显式**重置回 ``pending``，并把重试计数归零。

    为什么需要它：``claim_for_ingest`` 的谓词是 ``pending OR (partial AND attempts<上限)``，
    所以 ``done`` / ``failed`` 行、以及烧满重试次数的 ``partial`` 行都认领不到。
    「重新分析」与「回填」都必须先走这里，否则重跑会静默什么都不做。

    为什么必须归零 ``ingest_attempts``：该计数只增不减（只有认领语句会 +1），
    不归零的话一次重置之后行会立刻再次撞上 ``MAX_INGEST_ATTEMPTS``，等于没重置。

    Args:
        knowledge: 已加载的 ORM 行
        reason: 写进 ``meta.ingest_note.reset_reason``（不写 ``ingest_stages``）
        clear_analysis: True 时同时清空 LLM 分析字段（**默认 False**）。
            默认保留旧值是「退化守卫」的一部分：重跑若产出更差的结果，
            旧摘要/分类仍然可用；需要真重跑 LLM 时由调用方清掉。

    Returns:
        是否真的发生了转移（``done -> pending`` 合法；``failed``/``partial`` 亦合法；
        已是 ``pending`` 时是自转移，仍返回 True）
    """
    meta = dict(getattr(knowledge, "meta", None) or {})
    meta.pop("ingest_attempts", None)
    if clear_analysis:
        # 2026-12-05 修: 清空**之前**必须先把旧值存起来。
        # 退化守卫（``_stage_analysis`` 的 ``prior_analysis``）原本从**当前行**取
        # 快照 —— 而这里已经把旧摘要清成 None 了 ⇒ 守卫无值可恢复 ⇒ LLM 重跑失败时
        # 行带着空摘要落 partial，与本函数 docstring 宣称的「旧摘要仍然可用」矛盾。
        # 这正是类 20.262「覆盖式重跑毁掉派生数据」的同型。
        prior = {f: getattr(knowledge, f, None) for f in ANALYSIS_FIELDS}
        prior["quality_score_source"] = meta.get("quality_score_source")
        # 只在真有内容时存（空行不必留一个全 None 的快照）
        if any(v not in (None, "", [], {}) for k, v in prior.items() if k != "quality_score_source"):
            meta["ingest_prior_analysis"] = prior
        for field_name in ANALYSIS_FIELDS:
            setattr(knowledge, field_name, None)
        knowledge.quality_score = None
    else:
        # 没清空 ⇒ 当前行就是先前值，不需要快照（避免读方拿到过期快照）
        meta.pop("ingest_prior_analysis", None)
    knowledge.meta = meta
    transition(
        knowledge,
        STATE_PENDING,
        note={"reset_reason": reason, "reset_from": getattr(knowledge, "analysis_status", None)},
        strict=False,
    )
    return True


def _analysis_snapshot(knowledge: Knowledge) -> Dict[str, Any]:
    """当前分析字段的快照（退化守卫比对用）。"""
    return {f: getattr(knowledge, f, None) for f in ANALYSIS_FIELDS}


# ============================================================
# 选行（单一谓词来源）
# ============================================================


def _ingestable_rows_clause():
    """**队列深度**的规范谓词（``pending`` 的 kb 行）。

    两半都不能少：少了 ``analysis_status`` 会把已完成的行重复处理；少了
    ``storage_mode`` 会把 drive 占位正文当真实正文（2026-10-09 实测 48 条脏 chunk）。
    """
    return (
        Knowledge.analysis_status == STATE_PENDING,
        Knowledge.storage_mode == INGESTABLE_STORAGE_MODE,
    )


#: ``partial`` 行自动重试的次数上限。
#:
#: 为什么需要重试：``partial`` 最常见的成因是 LLM 瞬时失败（本仓真实发生过
#: MiniMax 额度用尽 429）。若一次失败就永久停在 partial，新上传的卡片会永远
#: 没有摘要 —— 这正是本次要修的「状态不诚实」的另一种形态。
#:
#: 为什么要有上限：没有上限就是无限重试，会对着一个持续故障的后端一直烧钱。
#: 到上限后行留在 partial，由 admin 面板与回填脚本处理。
MAX_INGEST_ATTEMPTS = 3


def _ingest_attempts_expr():
    """``meta.ingest_attempts`` 的整型表达式（缺省 0）。"""
    from sqlalchemy import Integer, cast, func

    return func.coalesce(
        cast(Knowledge.meta.op("->>")("ingest_attempts"), Integer), 0
    )


def _claimable_rows_clause():
    """**本轮可认领**的谓词：``pending`` 行 + 未超过重试上限的 ``partial`` 行。

    队列深度仍用 ``_ingestable_rows_clause``（只数 pending）；这里多出来的
    ``partial`` 重试**不**计入队列深度，否则一个持续失败的 LLM 会让队列深度
    永远不归零（类 20.220）。
    """
    retryable = (
        (Knowledge.analysis_status == STATE_PARTIAL)
        & (_ingest_attempts_expr() < MAX_INGEST_ATTEMPTS)
    )
    return (
        ((Knowledge.analysis_status == STATE_PENDING) | retryable),
        Knowledge.storage_mode == INGESTABLE_STORAGE_MODE,
    )


def _bounded_limit(limit: int) -> int:
    if limit <= 0:
        return 0
    return min(limit, MAX_LIMIT)


async def _load(db: AsyncSession, knowledge_id: int) -> Optional[Knowledge]:
    result = await db.execute(select(Knowledge).where(Knowledge.id == knowledge_id))
    return result.scalar_one_or_none()


async def claim_for_ingest(db: AsyncSession, knowledge_id: int) -> bool:
    """原子认领：把一行推进到 ``ingesting``，并**同时**把重试计数 +1。

    两个 beat 入口（300s 的 polling 与 3600s 的 ingest）会同时扫同一批行；
    认领走一条 ``UPDATE ... WHERE (pending OR 可重试的 partial)``，数据库保证只有
    一个调用者拿到 ``rowcount=1``，另一个跳过 —— 不靠进程内锁，也不靠「先查后写」。

    重试计数在**同一条语句**里自增（``meta || {"ingest_attempts": n+1}``），
    因此不存在「认领成功但计数没写」的窗口。
    """
    from sqlalchemy import cast, func
    from sqlalchemy.dialects.postgresql import JSONB

    attempts_after = _ingest_attempts_expr() + 1
    empty_meta = cast(text("'{}'::jsonb"), JSONB)
    result = await db.execute(
        update(Knowledge)
        .where(
            Knowledge.id == knowledge_id,
            *_claimable_rows_clause(),
        )
        .values(
            analysis_status=STATE_INGESTING,
            meta=func.coalesce(Knowledge.meta, empty_meta).op("||")(
                func.jsonb_build_object("ingest_attempts", attempts_after)
            ),
        )
    )
    await db.commit()
    return bool(getattr(result, "rowcount", 0))


# ============================================================
# 管线
# ============================================================


@dataclass
class IngestOutcome:
    """一次管线运行的结果（不抛异常，失败写进 ``errors``）。"""

    state: str
    stages: Dict[str, str] = field(default_factory=dict)
    errors: Dict[str, str] = field(default_factory=dict)
    skipped: bool = False

    @property
    def succeeded(self) -> bool:
        return self.state == STATE_DONE

    @property
    def error_summary(self) -> str:
        return "; ".join(f"{stage}: {msg}" for stage, msg in self.errors.items())


class _InlineSessionFactory:
    """把外层 ``AsyncSession`` 包装成 ``session_factory()`` 形态。

    ``write_chunks_for_knowledge`` 要求 ``session_factory``；管线已经持有会话时
    没必要再开一个 NullPool 引擎（多一个连接 + 多一次提交边界）。
    """

    def __init__(self, db: AsyncSession):
        self._db = db

    def __call__(self):
        return _AsyncSessionCM(self._db)


class _AsyncSessionCM:
    def __init__(self, db: AsyncSession):
        self._db = db

    async def __aenter__(self):
        return self._db

    async def __aexit__(self, exc_type, exc, tb):
        return None


def _quality_score(analysis: Dict[str, Any]) -> float:
    """0..1 完整度分（与重写前 polling 的算法保持一致，避免分数含义漂移）。"""
    signals = (
        bool(analysis.get("summary")),
        bool(analysis.get("category")),
        bool(analysis.get("tags")),
        bool(analysis.get("key_concepts")),
        bool(analysis.get("related_topics")),
    )
    return sum(signals) / len(signals)


def _apply_analysis(knowledge: Knowledge, analysis: Dict[str, Any]) -> None:
    """把 LLM 结果写进行，**不覆盖已有非空值**。

    auto_expansion 行入库时 category/tags/knowledge_type 已由 qa-bench 给过，
    覆盖它们等于用一次通用分析抹掉更可信的来源信息；回填时也可能只缺 summary，
    不该顺手把人工校对过的分类/标签改掉。

    ``quality_score`` 是**例外**：它没有「已有非空就跳过」的语义，
    因为它的含义取决于来源 —— 管线算的是「分析完整度」（5 个信号填了几个），
    而 ``create_from_auto_expansion`` 写的是 qa-bench 的 ``score/5``。
    两个不同含义的值共用一列 ⇒ 必须用 ``meta.quality_score_source`` 记来源，
    管线**只允许**在「当前为 NULL」或「本来就是管线自己写的」时覆盖。
    """
    for field_name in ANALYSIS_FIELDS:
        value = analysis.get(field_name)
        if not value:
            continue
        existing = getattr(knowledge, field_name, None)
        if isinstance(existing, str):
            if existing.strip():
                continue
        elif existing:
            continue
        setattr(knowledge, field_name, value)

    meta = dict(getattr(knowledge, "meta", None) or {})
    source = meta.get("quality_score_source")
    if source == QUALITY_SCORE_SOURCE_EXTERNAL:
        # 外部评分（qa-bench 等）语义不同，覆盖它等于用完整度分冒充人工评分。
        logger.debug(
            "[ingest] quality_score 来自外部来源(%s), 管线不覆盖(knowledge_id=%s)",
            source,
            getattr(knowledge, "id", "?"),
        )
        return
    knowledge.quality_score = _quality_score(analysis)
    meta["quality_score_source"] = QUALITY_SCORE_SOURCE_PIPELINE
    knowledge.meta = meta


async def _stage_embedding(knowledge: Knowledge, content: str) -> Tuple[str, str]:
    from app.services.embedding_service import generate_embedding
    from app.services.embedding_truncation_policy import truncate_for_embedding

    if getattr(knowledge, "embedding_mm", None) is not None:
        return "skipped", ""
    try:
        embedding = await generate_embedding(truncate_for_embedding(content))
    except Exception as exc:  # 后端异常必须如实记录，不许吞（回填脚本要读它）
        return "failed", f"embedding raised: {exc}"
    if embedding is None:
        return "failed", "embedding backend returned None"
    knowledge.embedding_mm = embedding
    return "ok", ""


async def _stage_chunks(
    db: AsyncSession, knowledge: Knowledge, content: str, session_factory
) -> Tuple[str, str]:
    """切 chunk + 回填 chunk 向量（``write_chunks_for_knowledge`` 内含批量 embedding）。

    已有 chunk 且向量齐全 → 跳过（回填场景不重复切、不重复花钱）。
    已有 chunk 但有缺向量的 → 重切一次（该函数先 DELETE 再 INSERT，幂等）。
    """
    from app.models.knowledge_chunk import KnowledgeChunk

    knowledge_id = getattr(knowledge, "id", None)
    if knowledge_id is None:
        return "failed", "knowledge id is None"

    total = await db.scalar(
        select(func.count(KnowledgeChunk.id)).where(
            KnowledgeChunk.knowledge_id == knowledge_id
        )
    )
    if total:
        missing = await db.scalar(
            select(func.count(KnowledgeChunk.id)).where(
                KnowledgeChunk.knowledge_id == knowledge_id,
                KnowledgeChunk.embedding_mm.is_(None),
            )
        )
        if not missing:
            return "skipped", ""

    try:
        from app.services.chunking_service import write_chunks_for_knowledge

        inserted = await write_chunks_for_knowledge(
            knowledge_id=knowledge_id,
            content=content,
            session_factory=session_factory,
        )
    except Exception as exc:
        return "failed", f"chunk write raised: {exc}"
    if not inserted:
        return "failed", "chunker produced 0 chunks"

    # ``write_chunks_for_knowledge`` 的 chunk 向量回填是 best-effort（失败只 warning），
    # 所以「写进去了」不等于「可以按 chunk 召回」。这里回读一次缺向量数：
    # 有缺口就报 failed ⇒ 行落 partial ⇒ 下一轮重试会整批重切（幂等），
    # 由 embedding 后端恢复后自动补齐（与 ``recalc_missing_embeddings_task`` 双保险）。
    missing = await db.scalar(
        select(func.count(KnowledgeChunk.id)).where(
            KnowledgeChunk.knowledge_id == knowledge_id,
            KnowledgeChunk.embedding_mm.is_(None),
        )
    )
    if missing:
        return "failed", f"{missing}/{inserted} chunks without embedding"
    return "ok", ""


async def _stage_search_text(knowledge: Knowledge, content: str) -> Tuple[str, str]:
    if (getattr(knowledge, "search_text", None) or "").strip():
        return "skipped", ""
    try:
        from app.services.text_splitter import split_for_tsvector

        knowledge.search_text = split_for_tsvector(content)
    except Exception as exc:
        return "failed", f"tsvector split raised: {exc}"
    if not (knowledge.search_text or "").strip():
        return "failed", "tsvector split produced empty search_text"
    return "ok", ""


def _stage_bm25(knowledge: Knowledge) -> Tuple[str, str]:
    """BM25 只收 kb + team/public 的行（与检索侧语料域守卫一致）。"""
    if getattr(knowledge, "storage_mode", INGESTABLE_STORAGE_MODE) != INGESTABLE_STORAGE_MODE:
        return "skipped", ""
    if getattr(knowledge, "visibility", "team") not in ("team", "public"):
        return "skipped", ""
    try:
        from app.services.bm25_service import _incremental_add_document

        ok = _incremental_add_document(
            {
                "id": knowledge.id,
                "title": knowledge.title or "",
                "content": knowledge.content or "",
                "category": knowledge.category,
                "tags": knowledge.tags,
                "source": knowledge.source,
                "created_at": getattr(knowledge, "created_at", None),
            }
        )
    except Exception as exc:
        return "failed", f"bm25 add raised: {exc}"
    return ("ok", "") if ok else ("failed", "bm25 incremental index rejected the document")


async def _stage_analysis(
    knowledge: Knowledge,
    content: str,
    *,
    sleep,
    retries: int,
    prior_analysis: Optional[Dict[str, Any]] = None,
) -> Tuple[str, str]:
    """LLM 分析。已摘要的行跳过（回填时只补缺的那一步）。

    Args:
        prior_analysis: 重跑**前**的分析字段快照（``ingest_one`` 传进来）。
            给出时启用**退化守卫**：本次分析若没产出 summary（或抛异常），
            而旧值非空 ⇒ **把旧字段原样写回**、本阶段记 ``failed``
            （原因含 ``degraded: empty summary``）⇒ 行落 ``partial`` 而不是
            带着被清空的摘要落 ``done``（类 20.262 的「覆盖式重跑毁掉派生数据」）。
    """
    if (getattr(knowledge, "summary", None) or "").strip():
        return "skipped", ""

    from app.services.llm_analysis_service import llm_analysis_service

    last_error: Optional[Exception] = None
    for attempt in range(max(1, retries)):
        try:
            analysis = await llm_analysis_service.analyze_content(
                knowledge.title or "", content
            )
            if not isinstance(analysis, dict) or not (analysis.get("summary") or "").strip():
                raise ValueError("analysis returned no summary")
            _apply_analysis(knowledge, analysis)
            return "ok", ""
        except Exception as exc:  # 重试边界刻意宽（网络/解析/空摘要都算可重试）
            last_error = exc
            if attempt + 1 < retries:
                await sleep(0.25 * (2 ** attempt))

    if prior_analysis and (prior_analysis.get("summary") or "").strip():
        # 退化守卫：重跑失败**不许**留下比原来更差的行。逐字段只补回「本次写空了」的，
        # 保留本次真正新写出来的值。
        for field_name, old_value in prior_analysis.items():
            if field_name == "quality_score_source":
                continue
            current = getattr(knowledge, field_name, None)
            if isinstance(current, str):
                if current.strip():
                    continue
            elif current:
                continue
            setattr(knowledge, field_name, old_value)
        meta = dict(getattr(knowledge, "meta", None) or {})
        if prior_analysis.get("quality_score_source"):
            meta["quality_score_source"] = prior_analysis["quality_score_source"]
            knowledge.meta = meta
        logger.warning(
            "[ingest] 分析退化(knowledge_id=%s): 旧摘要已保留, 本阶段记 failed",
            getattr(knowledge, "id", "?"),
        )
        return "failed", f"degraded: empty summary ({last_error})"

    return "failed", f"analysis error: {last_error}"


def _compute_state(stages: Dict[str, str]) -> str:
    """embedding 失败 = 整条行不可检索（failed）；其余失败 = 部分可检索（partial）。"""
    if stages.get(STAGE_EMBEDDING) == "failed":
        return STATE_FAILED
    if any(stages.get(stage) == "failed" for stage in PIPELINE_STAGES):
        return STATE_PARTIAL
    return STATE_DONE


async def _post_ingest(db: AsyncSession, knowledge_id: int) -> None:
    """终态为 done 之后的下游步骤（关联 / 实体 / kg_entities）。

    全部 best-effort：这些是**派生产物**，失败不能让一条已经合格的行变成 failed
    （否则一次 Neo4j 抖动就会把入库判死）。
    """
    try:
        from app.services.knowledge_graph_service import KnowledgeGraphService

        await KnowledgeGraphService(db).build_relations_for(knowledge_id)
    except Exception as exc:
        logger.warning("[ingest] 关系构建失败(knowledge_id=%s): %s", knowledge_id, exc)

    try:
        from app.services.entity_service import EntityService

        await EntityService(db).merge_entities_from_document(knowledge_id)
    except Exception as exc:
        logger.warning("[ingest] 实体融合失败(knowledge_id=%s): %s", knowledge_id, exc)

    try:
        from app.services.knowledge_graph_service import _add_entity_links

        await _add_entity_links(db, knowledge_id)
    except Exception as exc:
        logger.warning("[ingest] kg_entities 写入失败(knowledge_id=%s): %s", knowledge_id, exc)


async def ingest_one(
    db: AsyncSession,
    knowledge: Knowledge,
    *,
    session_factory=None,
    sleep=asyncio.sleep,
    analysis_retries: int = 3,
    claimed: bool = True,
) -> IngestOutcome:
    """对**一行**跑完整管线，并写入终态。

    Args:
        db: 当前会话（调用方负责最终 commit；本函数内 ``write_chunks_for_knowledge``
            会用 ``session_factory`` 提交自己的那一段）
        knowledge: 已加载的 ORM 行
        session_factory: 缺省用 ``_InlineSessionFactory(db)``
        sleep: 可注入（单测用，避免真 sleep）
        analysis_retries: LLM 重试次数（指数退避 0.25/0.5/1.0s）
        claimed: 是否已被 ``claim_for_ingest`` 认领（回填脚本传 False：
                 它要修的是 done/partial/failed 的行，不走认领）

    Returns:
        ``IngestOutcome``（不抛异常；异常都被折算成阶段失败）

    Note:
        行不是 ``storage_mode='kb'`` 时返回 ``skipped=True`` 且**不改状态** ——
        drive 行的生命周期归 ``drive_index_service``。
    """
    stages: Dict[str, str] = {}
    errors: Dict[str, str] = {}

    if getattr(knowledge, "storage_mode", INGESTABLE_STORAGE_MODE) != INGESTABLE_STORAGE_MODE:
        return IngestOutcome(state=getattr(knowledge, "analysis_status", ""), skipped=True)

    # 退化守卫的输入：重跑**前**的分析字段。两种来源，**优先读快照**：
    #   ① ``meta.ingest_prior_analysis`` —— 「重新分析」在清空旧字段**之前**存下的
    #      （``reset_to_pending(clear_analysis=True)``）。此时当前行已被清空，
    #      从当前行取快照只会拿到全 None ⇒ 守卫形同虚设（2026-12-05 修）。
    #   ② 当前行本来就有摘要（回填补缺 / 未清空的重置）。
    prior_analysis: Optional[Dict[str, Any]] = None
    meta_now = dict(getattr(knowledge, "meta", None) or {})
    snap = meta_now.get("ingest_prior_analysis")
    if isinstance(snap, dict) and (snap.get("summary") or "").strip():
        prior_analysis = dict(snap)
    elif (getattr(knowledge, "summary", None) or "").strip():
        prior_analysis = _analysis_snapshot(knowledge)
        prior_analysis["quality_score_source"] = meta_now.get("quality_score_source")

    content = (knowledge.content or "").strip()
    if not content:
        transition(
            knowledge,
            STATE_FAILED,
            error="content is empty",
            stage=STAGE_EMBEDDING,
            stages={STAGE_EMBEDDING: "failed"},
            strict=False,
        )
        return IngestOutcome(
            state=STATE_FAILED,
            stages={STAGE_EMBEDDING: "failed"},
            errors={STAGE_EMBEDDING: "content is empty"},
        )

    sf = session_factory or _InlineSessionFactory(db)

    status, err = await _stage_embedding(knowledge, content)
    stages[STAGE_EMBEDDING] = status
    if err:
        errors[STAGE_EMBEDDING] = err

    # embedding 失败时后续阶段仍有意义（chunk 可能自带向量），照跑，便于诊断。
    status, err = await _stage_chunks(db, knowledge, content, sf)
    stages[STAGE_CHUNKS] = status
    if err:
        errors[STAGE_CHUNKS] = err

    status, err = await _stage_search_text(knowledge, content)
    stages[STAGE_SEARCH_TEXT] = status
    if err:
        errors[STAGE_SEARCH_TEXT] = err

    status, err = _stage_bm25(knowledge)
    stages[STAGE_BM25] = status
    if err:
        errors[STAGE_BM25] = err

    status, err = await _stage_analysis(
        knowledge,
        content,
        sleep=sleep,
        retries=analysis_retries,
        prior_analysis=prior_analysis,
    )
    stages[STAGE_ANALYSIS] = status
    if err:
        errors[STAGE_ANALYSIS] = err

    # 快照只用一次：分析阶段跑完（无论成功还是退化）就清掉，
    # 否则下一轮（比如补缺重试）会拿一个过期的「先前值」去恢复。
    if "ingest_prior_analysis" in (getattr(knowledge, "meta", None) or {}):
        meta_after = dict(knowledge.meta)
        meta_after.pop("ingest_prior_analysis", None)
        knowledge.meta = meta_after

    state = _compute_state(stages)
    first_failed_stage = next(
        (s for s in PIPELINE_STAGES if stages.get(s) == "failed"), ""
    )
    transition(
        knowledge,
        state,
        error="; ".join(errors.values()),
        stage=first_failed_stage,
        stages=stages,
        # 回填/重跑时行可能已是 done：done->partial/failed 被转移表禁止，
        # 这里只可能在「补出来的结果更差」时发生，保留原终态更安全。
        strict=claimed,
    )
    # done 之后才做派生步骤；且只在本次真的推进了内容时做（skipped 全量时省一次 LLM）
    if state == STATE_DONE and any(v == "ok" for v in stages.values()):
        await _post_ingest(db, getattr(knowledge, "id", None))

    return IngestOutcome(state=state, stages=stages, errors=errors)


# ============================================================
# 批量入口（两个 beat 任务共用）
# ============================================================


async def run_pending_batch(
    *,
    limit: int = DEFAULT_LIMIT,
    db: Optional[AsyncSession] = None,
    sleep=asyncio.sleep,
) -> Dict[str, Any]:
    """认领一批 ``pending`` kb 行，逐条跑管线，返回统计。

    失败行**不会**被丢回 pending（那会造成无限重试）；它们落在 ``failed``/``partial``
    并带原因，由 admin 面板与回填脚本处理。
    """
    bounded = _bounded_limit(limit)
    owns_session = db is None
    engine = None
    if owns_session:
        engine, session_factory = create_celery_engine_and_session()
        db = session_factory()

    processed = succeeded = failed = skipped = 0
    try:
        if bounded:
            # 选行用 claimable（含可重试的 partial），队列深度仍用 ingestable（只数 pending）
            result = await db.execute(
                select(Knowledge.id)
                .where(*_claimable_rows_clause())
                .order_by(Knowledge.created_at.asc(), Knowledge.id.asc())
                .limit(bounded)
            )
            candidate_ids: List[int] = [row[0] for row in result.fetchall()]
        else:
            candidate_ids = []

        for knowledge_id in candidate_ids:
            if not await claim_for_ingest(db, knowledge_id):
                skipped += 1
                continue
            knowledge = await _load(db, knowledge_id)
            if knowledge is None:
                skipped += 1
                continue
            processed += 1
            try:
                outcome = await ingest_one(db, knowledge, sleep=sleep)
                await db.commit()
            except Exception as exc:  # 兜底：管线内部已不抛，这里防 DB 层异常
                logger.exception("[ingest] 管线异常 knowledge_id=%s", knowledge_id)
                await db.rollback()
                try:
                    knowledge = await _load(db, knowledge_id)
                    if knowledge is not None:
                        transition(
                            knowledge,
                            STATE_FAILED,
                            error=f"pipeline crashed: {exc}",
                            stage=STAGE_EMBEDDING,
                            strict=False,
                        )
                        await db.commit()
                except Exception:
                    logger.exception(
                        "[ingest] 失败状态写不进去 knowledge_id=%s", knowledge_id
                    )
                failed += 1
                continue
            if outcome.state == STATE_DONE:
                succeeded += 1
            else:
                failed += 1
                logger.warning(
                    "[ingest] knowledge_id=%s 收尾为 %s: %s",
                    knowledge_id,
                    outcome.state,
                    outcome.error_summary,
                )

        remaining = int(
            (await db.scalar(select(func.count(Knowledge.id)).where(*_ingestable_rows_clause())))
            or 0
        )
        quarantined = int(
            (
                await db.scalar(
                    select(func.count(Knowledge.id)).where(
                        Knowledge.analysis_status.in_(
                            [STATE_FAILED, STATE_PARTIAL]
                        ),
                        Knowledge.storage_mode == INGESTABLE_STORAGE_MODE,
                    )
                )
            )
            or 0
        )
        return {
            "processed": processed,
            "succeeded": succeeded,
            "failed": failed,
            "skipped": skipped,
            "remaining": remaining,
            "quarantined": quarantined,
        }
    finally:
        if owns_session:
            await db.close()
            if engine is not None:
                await engine.dispose()


async def auto_ingest_pending(
    limit: int = DEFAULT_LIMIT,
    *,
    db: Optional[AsyncSession] = None,
) -> Dict[str, Any]:
    """beat ``rag-auto-ingest-hourly`` 的入口。"""
    stats = await run_pending_batch(limit=limit, db=db)
    return {
        "processed": stats["processed"],
        "succeeded": stats["succeeded"],
        "failed": stats["failed"],
        "skipped": stats["skipped"],
        "remaining_pending": stats["remaining"],
        "quarantined": stats["quarantined"],
    }


@celery_app.task(
    name="app.services.rag_auto_ingest_service.auto_ingest_pending_files_task",
    bind=True,
    max_retries=2,
    default_retry_delay=120,
)
def auto_ingest_pending_files_task(
    self, limit: int = DEFAULT_LIMIT
) -> Dict[str, Any]:
    """Celery wrapper: ingest one batch (every 1h)."""
    try:
        return asyncio.run(auto_ingest_pending(limit=limit))
    except Exception as exc:  # pragma: no cover — celery plumbing
        logger.error("rag_auto_ingest: task exception: %s", exc)
        raise self.retry(exc=exc)
