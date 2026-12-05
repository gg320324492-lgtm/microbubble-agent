from sqlalchemy import select, and_, or_, text
from sqlalchemy.ext.asyncio import AsyncSession
from typing import Dict, List, Optional
import hashlib
import logging
import re

from app.core.celery_db import create_celery_engine_and_session
from app.core.celery import celery_app
from app.models.knowledge import Knowledge
from app.services.name_aliases import clean_text as clean_person_names

logger = logging.getLogger("microbubble.knowledge")


async def resync_content_indexes(
    knowledge_id: int,
    content: str,
    session_factory,
) -> Dict[str, bool]:
    """WP3 (2026-09-02): content 变更后重刷全套内容索引

    覆盖: chunk 重切+embedding 回填 / 父 embedding / tsvector search_text /
    BM25 增量。update_knowledge 与多模态 inline 后共用此入口 (单一来源)。
    全部 best-effort: 单项失败 warning 不阻塞, 返回各项成功标记。
    """
    results: Dict[str, bool] = {
        "chunks": False, "embedding": False, "search_text": False, "bm25": False,
    }

    # 1) chunk 重切 + embedding 回填 (write_chunks_for_knowledge 幂等, WP2.1 起含 embedding)
    try:
        from app.services.chunking_service import write_chunks_for_knowledge
        await write_chunks_for_knowledge(
            knowledge_id=knowledge_id,
            content=content,
            session_factory=session_factory,
        )
        results["chunks"] = True
    except Exception as e:
        logger.warning(f"[wp3] chunk 重切失败(knowledge_id={knowledge_id}): {e}")

    async with session_factory() as db:
        result = await db.execute(select(Knowledge).where(Knowledge.id == knowledge_id))
        k = result.scalar_one_or_none()
        if k is None:
            return results

        # 2) 父 embedding
        try:
            from app.services.embedding_service import generate_embedding
            emb = await generate_embedding(content)
            if emb is not None:
                # 2026-11-17: 切 embedding_mm (1536d, MiniMax embo-01); 旧 halfvec 列冻结保留为回滚
                k.embedding_mm = emb
                await db.commit()
                results["embedding"] = True
        except Exception as e:
            logger.warning(f"[wp3] 父 embedding 重算失败(knowledge_id={knowledge_id}): {e}")

        # 3) tsvector search_text (PG 生成列自动更新 content_tsvector)
        try:
            from app.services.text_splitter import split_for_tsvector
            k.search_text = split_for_tsvector(content)
            await db.commit()
            results["search_text"] = True
        except Exception as e:
            logger.warning(f"[wp3] search_text 重写失败(knowledge_id={knowledge_id}): {e}")

        # 4) BM25 增量索引 (add 内部先 remove 幂等; 仅 kb + team/public)
        try:
            if k.storage_mode == "kb" and k.visibility in ("team", "public"):
                from app.services.bm25_service import _incremental_add_document
                _incremental_add_document({
                    "id": k.id,
                    "title": k.title or "",
                    "content": content,
                    "category": k.category,
                    "tags": k.tags,
                    "source": k.source,
                    "created_at": k.created_at,
                })
                results["bm25"] = True
        except Exception as e:
            logger.warning(f"[wp3] BM25 增量更新失败(knowledge_id={knowledge_id}): {e}")

    return results


# ============================================================
# 上传/自动拓展后的立即处理（Celery）
# ============================================================
# 2026-06-29 修复 #257：原用 asyncio.create_task() fire-and-forget，任何 DB 抖动
# 会让 task 静默死亡、analysis_status 永远卡 'analyzing'。改为 Celery 任务 +
# 顶层 try/except + 终态兜底。
#
# 2026-12-05：**入库步骤本身已移交给唯一管线**（``rag_auto_ingest_service.ingest_one``）。
# 本函数现在只负责「上传后才需要的下游动作」：Neo4j 图谱、多模态提取与 inline、
# inline 后重刷索引。原来自实现的 embedding/chunk/tsvector/BM25/LLM 五步已删除 ——
# 它与 polling / rag_auto_ingest 抢同一批行，谁先标 done 另外两条就再也看不到它。
# ============================================================


async def _resolve_figure_placeholders(knowledge_id: int, text: str) -> str:
    """将 [FIGURE:N] 占位符替换为 MinIO 中的实际图片 URL（模块级，无 self 依赖）"""
    placeholders = re.findall(r'\[FIGURE:([\d.]+)\]', text)
    if not placeholders:
        return text

    from app.services.file_service import file_service
    prefix = f"knowledge/{knowledge_id}/"
    try:
        objects = await file_service.list_objects(prefix)
        # 构建 fig_N → url 映射
        url_map = {}
        for obj in objects:
            name = obj.get("object_name", "")
            url = obj.get("url", "")
            # 从文件名提取 fig 编号: fig_1.png, fig_2.jpg 等
            m = re.search(r'fig_(\d+)\.', name)
            if m:
                fig_n = m.group(1)
                url_map[fig_n] = url

        for fig_n in placeholders:
            placeholder = f"[FIGURE:{fig_n}]"
            if fig_n in url_map:
                text = text.replace(placeholder, f"\n![图片 {fig_n}]({url_map[fig_n]})\n")
            else:
                text = text.replace(placeholder, "")
                logger.debug(f"图片占位符无匹配文件: {placeholder} (knowledge_id={knowledge_id})")
    except Exception as e:
        logger.warning(f"图片占位符解析失败(knowledge_id={knowledge_id}): {e}")
        # 移除所有未解析的占位符
        text = re.sub(r'\[FIGURE:[\d.]+\]', '', text)

    return text


async def _run_analyze_and_embed(
    knowledge_id: int,
    title: str,
    content: str,
    session_factory,
):
    """后台分析流程的模块级实现（替代 _analyze_and_embed 方法体）。

    Args:
        knowledge_id: 知识条目 ID
        title: 标题
        content: 正文
        session_factory: async_sessionmaker 实例，Celery 任务用 NullPool 新 engine，
            API 路由复用全局 async_session（back-compat）
    """
    # Step 1-3: 入库管线（embedding → chunks → search_text → BM25 → LLM 分析）
    # 2026-12-05 重写：这里**不再自己实现**每一步，也不自己算 final_status ——
    # 状态机与管线全部在 ``rag_auto_ingest_service``（唯一所有者）。原先本函数与
    # polling / rag_auto_ingest 各自实现一遍，谁先跑谁把行标 done，另外两条就再也
    # 看不到它（实测 25 条 kb 行永远没有 chunk/父向量、28 条永远没有摘要）。
    #
    # **必须先原子认领**（``claim_for_ingest``）：本路径与 300s 的 polling beat
    # 会抢同一批 ``pending`` 行。若不认领，一条大文档的上传后处理（embedding +
    # 分块 + LLM + 多模态，常超 5 分钟）会与下一轮 beat 的认领**并发跑同一条行** ——
    # 两次 ``write_chunks_for_knowledge``（先 DELETE 后 INSERT）互相覆盖、
    # LLM 被调两次、关系与实体各写两份。认领是单条 ``UPDATE ... WHERE pending``，
    # 数据库保证只有一个赢家。
    from app.services.rag_auto_ingest_service import claim_for_ingest, ingest_one

    async with session_factory() as db:
        knowledge = (
            await db.execute(select(Knowledge).where(Knowledge.id == knowledge_id))
        ).scalar_one_or_none()
        if knowledge is None:
            logger.warning(f"[_run_analyze_and_embed] knowledge_id={knowledge_id} 不存在, 跳过")
            return
        if not await claim_for_ingest(db, knowledge_id):
            # rowcount=0 ⇒ 另一个入口（beat）已认领，或本行不在可认领集合里
            # （done/failed、或烧满重试次数的 partial）。两种情况都不该再跑管线。
            logger.info(
                f"[_run_analyze_and_embed] knowledge_id={knowledge_id} 未认领到"
                f"(status={knowledge.analysis_status}), 交给 beat, 跳过"
            )
            return
        # 认领后必须重新加载：claim 语句在 SQL 里自增了 meta.ingest_attempts，
        # 手里这个 ORM 对象还是自增前的旧 meta。
        knowledge = (
            await db.execute(select(Knowledge).where(Knowledge.id == knowledge_id))
        ).scalar_one_or_none()
        if knowledge is None:
            logger.warning(f"[_run_analyze_and_embed] knowledge_id={knowledge_id} 认领后不存在, 跳过")
            return
        outcome = await ingest_one(db, knowledge, claimed=True)
        await db.commit()

    final_status = outcome.state
    logger.info(
        f"[_run_analyze_and_embed] knowledge_id={knowledge_id} final_status={final_status} "
        f"stages={outcome.stages} errors={outcome.error_summary or '-'}"
    )

    # Step 4/5/5b（知识关联 / 实体融合 / kg_entities）已移入管线内部
    # （``rag_auto_ingest_service._post_ingest``）：它们必须在「行推进到 done」之后
    # 才发生，而 done 的判定现在只有管线一个来源。原先本函数自己再跑一遍会
    # 重复调 LLM、重复写实体表（同一次入库两份派生产物）。

    # Step 6: Neo4j 知识图谱构建（独立容错）
    try:
        from app.services.knowledge_graph_builder import get_kg_builder
        kg_builder = get_kg_builder()
        result = await kg_builder.build_graph_for_knowledge(knowledge_id, title, content)
        if result["entities_created"] > 0:
            logger.info(
                f"Neo4j 图谱构建完成(knowledge_id={knowledge_id}): "
                f"{result['entities_created']} 实体, {result['relations_created']} 关系"
            )
    except Exception as e:
        logger.warning(f"Neo4j 图谱构建失败(knowledge_id={knowledge_id}): {e}")

    # Step 7: 多模态提取（图片 OCR / 公式 / 表格） — Phase 7
    # 仅当文件是 PDF/PPTX 且有 file_path 时触发
    # 2026-06-30 修复: pipeline 调用显式传 reset_status=False, 保留 Step 3 已写终态
    try:
        from app.services.multimodal_extraction_service import multimodal_extraction_service
        extraction_result = await multimodal_extraction_service.extract_for_knowledge(
            knowledge_id, reset_status=False
        )
        if extraction_result.get("ok") and not extraction_result.get("skipped"):
            logger.info(
                f"多模态提取完成(knowledge_id={knowledge_id}): "
                f"images={extraction_result.get('images_total', 0)}, "
                f"extractions={extraction_result.get('extractions', {})}"
            )
    except Exception as e:
        logger.warning(f"多模态提取失败(knowledge_id={knowledge_id}): {e}", exc_info=True)

    # Step 7b: 把图/表/公式 inline 嵌入原文位置 — 2026-06-19 v2
    # LLM 找 anchor + markdown 内联
    try:
        from app.services.multimodal_extraction_service import multimodal_extraction_service
        inline_result = await multimodal_extraction_service.inline_extractions_to_content(knowledge_id)
        if inline_result.get("ok") and not inline_result.get("skipped"):
            logger.info(
                f"多模态 inline 嵌入完成(knowledge_id={knowledge_id}): "
                f"matches={inline_result.get('matches_total', 0)}, "
                f"unmatched={inline_result.get('unmatched_total', 0)}"
            )
            # WP3 (2026-09-02): inline 已改写 content → 重刷全套内容索引。
            # 旧时序缺陷: Step 1 (embedding/chunks/BM25) 先于 Step 7/7b 执行,
            # 提取出的 OCR/表格文字进 content 后从未进任何索引 (无重刷动作)。
            try:
                async with session_factory() as db:
                    result = await db.execute(
                        select(Knowledge).where(Knowledge.id == knowledge_id)
                    )
                    k = result.scalar_one_or_none()
                if k is not None and k.content:
                    await resync_content_indexes(
                        knowledge_id, k.content, session_factory
                    )
                    logger.info(f"[wp3] inline 后索引重刷完成(knowledge_id={knowledge_id})")
            except Exception as rs_err:
                logger.warning(
                    f"[wp3] inline 后索引重刷失败(knowledge_id={knowledge_id}): {rs_err}"
                )
    except Exception as e:
        logger.warning(f"多模态 inline 失败(knowledge_id={knowledge_id}): {e}", exc_info=True)

    # Step 8: 终态兜底
    # Step 7/7b（多模态提取与 inline）理论上不碰 status（reset_status=False），但历史上
    # 出现过被中途覆盖。这里**不再直接赋值** —— 状态只有一个写入者，必须走
    # ``transition()``，否则单所有者守卫会把它当成越权写入（类 20.220：多个写入者
    # 各写子集，字段必然漂移）。
    try:
        from app.services.rag_auto_ingest_service import transition

        async with session_factory() as db:
            result = await db.execute(
                select(Knowledge).where(Knowledge.id == knowledge_id)
            )
            k = result.scalar_one_or_none()
            if k and k.analysis_status != final_status:
                logger.warning(
                    f"[_run_analyze_and_embed] Step 7/7b 覆盖了 status, "
                    f"恢复 final_status={final_status} (was={k.analysis_status})"
                )
                transition(k, final_status, strict=False)
                await db.commit()
    except Exception as e:
        logger.error(
            f"[_run_analyze_and_embed] Step 8 最终终态写入失败: {e}",
            exc_info=True,
        )


@celery_app.task(
    name="app.services.knowledge_service.analyze_knowledge_task",
    bind=True,
    max_retries=2,
)
def analyze_knowledge_task(self, knowledge_id: int, title: str, content: str):
    """Celery 任务：对一行新知识跑入库管线 + 上传后才需要的下游动作。

    替代 asyncio.create_task 启动方式（2026-06-29 修复 #257）：
    - 独立 NullPool 引擎（不绑定 FastAPI app 的 event loop）
    - 顶层 try/except 任何异常 → 在飞状态落 'failed' + self.retry
    - 抗 FastAPI/celery-worker 进程重启
    - 2026-12-05：入库五步（embedding/chunk/tsvector/BM25/LLM）统一由
      ``rag_auto_ingest_service.ingest_one`` 负责，本任务不再自己实现
    """
    import asyncio
    from app.config import settings
    from app.core.celery_db import create_celery_engine_and_session

    # 2026-09-05 修复: 早期重构把 engine/session_factory 定义丢失, task 一执行就
    # NameError → retry 耗尽 → knowledge 永远 pending (无 embedding, RAG 不可见)。
    # 恢复独立 NullPool engine (celery_db 单一来源), 调用方负责 finally dispose。
    engine, session_factory = create_celery_engine_and_session()

    async def _run():
        try:
            try:
                await _run_analyze_and_embed(knowledge_id, title, content, session_factory)
            except Exception as e:
                logger.error(
                    f"[analyze_knowledge_task] 未捕获异常 knowledge_id={knowledge_id}: {e}",
                    exc_info=True,
                )
                # 防御性兜底：哪怕 _run_analyze_and_embed 抛了，status 也要落到 'failed'
                # 2026-12-05: 状态只有一个写入者，这里也必须走 transition()。
                try:
                    from app.services.rag_auto_ingest_service import transition

                    async with session_factory() as db:
                        result = await db.execute(
                            select(Knowledge).where(Knowledge.id == knowledge_id)
                        )
                        k = result.scalar_one_or_none()
                        if k and k.analysis_status in ("analyzing", "ingesting"):
                            transition(k, "failed", error=str(e), strict=False)
                            await db.commit()
                except Exception as e2:
                    logger.error(
                        f"[analyze_knowledge_task] 兜底 failed 写入也失败(knowledge_id={knowledge_id}): {e2}"
                    )
                raise
        finally:
            await engine.dispose()

    try:
        asyncio.run(_run())
    except Exception as e:
        raise self.retry(exc=e, countdown=60)


class KnowledgeService:
    """知识库服务"""

    def __init__(self, db: AsyncSession):
        self.db = db

    async def get_knowledge(self, knowledge_id: int) -> Optional[Knowledge]:
        """获取单条知识"""
        result = await self.db.execute(
            select(Knowledge).where(Knowledge.id == knowledge_id)
        )
        return result.scalar_one_or_none()

    async def get_knowledge_list(
        self,
        category: Optional[str] = None,
        keyword: Optional[str] = None
    ) -> List[Knowledge]:
        """查询知识列表"""
        # 2026-07-01 课题组网盘 PR1: 加 deleted_at IS NULL 过滤, 软删除条目不返回
        query = select(Knowledge).where(Knowledge.deleted_at.is_(None))
        filters = []

        if category:
            filters.append(Knowledge.category == category)
        if keyword:
            filters.append(or_(
                Knowledge.title.ilike(f"%{keyword}%"),
                Knowledge.content.ilike(f"%{keyword}%")
            ))

        if filters:
            query = query.where(and_(*filters))

        query = query.order_by(Knowledge.created_at.desc())
        result = await self.db.execute(query)
        return result.scalars().all()

    async def list_knowledge_partition(
        self,
        partition: str = "hot",
        limit: int = 100,
        threshold_months: int = 6,
    ) -> List[Knowledge]:
        """W-N-E +1 PoC: 按时间分区列出知识 (逻辑分区, 0 schema 改动)

        Args:
            partition: "hot" | "cold" | "all"
            limit: 最大返回行数
            threshold_months: 冷热分界(月)

        Returns:
            Knowledge 列表, 按 created_at DESC 排序
        """
        from app.services.cold_hot_router import get_partition_where_clause

        where_clause = get_partition_where_clause(partition, threshold_months)
        # ORM 路径: select(Knowledge).where(text(f"deleted_at IS NULL AND {where_clause}"))
        query = (
            select(Knowledge)
            .where(text(f"deleted_at IS NULL AND {where_clause}"))
            .order_by(Knowledge.created_at.desc())
            .limit(limit)
        )
        result = await self.db.execute(query)
        return list(result.scalars().all())

    async def create_knowledge(
        self,
        title: str,
        content: str,
        category: Optional[str] = None,
        tags: Optional[List[str]] = None,
        source: Optional[str] = None,
        source_type: Optional[str] = None,
        created_by: Optional[int] = None
    ) -> Knowledge:
        """创建知识条目

        v28 step 60: 入库前清洗谐音人名（"洪辉"→"张宏魁" 等）
        """
        title = clean_person_names(title)
        content = clean_person_names(content)
        if category:
            category = clean_person_names(category)
        if tags:
            tags = [clean_person_names(t) for t in tags]

        knowledge = Knowledge(
            title=title,
            content=content,
            category=category,
            tags=tags,
            source=source,
            source_type=source_type,
            created_by=created_by,
        )
        self.db.add(knowledge)
        await self.db.commit()
        await self.db.refresh(knowledge)
        # 知识库版本 INCR — RAG query cache 键拼版本, 旧缓存失配 (WP4.3, best-effort)
        try:
            from app.services.base_semantic_cache import bump_kb_version
            await bump_kb_version()
        except Exception as e:
            logger.debug(f"bump_kb_version skip: {e}")
        # 后台：生成嵌入 + LLM 分析 + 关联（Celery 任务，2026-06-29 修复 #257）
        try:
            analyze_knowledge_task.delay(knowledge.id, title, content)
        except Exception as e:
            logger.warning(f"[knowledge_service] Celery 任务入队失败(knowledge_id={knowledge.id}): {e}")
        # W101 P2 Auto-RAG: fire-and-forget 后台检索背景知识
        try:
            from app.services.auto_rag_service import auto_rag_service
            await auto_rag_service.trigger_and_dispatch(
                "knowledge.upload", knowledge.id,
                (title or "") + " " + (content or "")[:500]
            )
        except Exception as _e:
            logger.debug(f"[W101 P2] auto-rag trigger failed (non-blocking): {_e}")
        # 刷新 BM25 索引
        try:
            from app.services.bm25_service import get_bm25_service
            bm25 = get_bm25_service()
            bm25.add_document({
                "id": knowledge.id,
                "title": knowledge.title,
                "content": knowledge.content,
                "category": knowledge.category,
                "tags": knowledge.tags,
                "source": knowledge.source,
            })
        except Exception as e:
            logger.debug(f"BM25 索引增量更新失败: {e}")
        return knowledge

    # =========================================================================
    # #043 自动拓展 (2026-06-29 chat agent 知识闭环)
    # =========================================================================

    SCOPE_TO_CATEGORY: dict = {
        "core": "基础知识",
        "method": "实验方法",
        "industry": "行业应用",
        "application": "应用案例",
        "academic": "学术研究",
        "policy": "政策法规",
        "theory": "理论基础",
        "emerging": "新兴方向",
    }

    async def create_from_auto_expansion(
        self,
        qa_id: str,
        question: str,
        content: str,
        scope: Optional[str] = None,
        score: Optional[int] = None,
        intent: Optional[str] = None,
        tool_calls: Optional[list] = None,
        rich_blocks: Optional[list] = None,
    ) -> Optional[Knowledge]:
        """#043 自动拓展：从 qa-bench 高分问答创建知识卡片 (source_type='auto_expansion')

        设计要点:
          1. 幂等: 双重查重
             a) 主: (source='qa-bench:qa_id' AND source_type='auto_expansion') — qa_id 唯一时
             b) 兜底: (source_type='auto_expansion' AND meta->>'content_hash'=X)
                — qa_id 重复/为空/历史脏数据时仍能阻止重复入库
             ★ 2026-07-15 修复: 3 条记录 source 全 NULL 但 title 完全一致 (id=38/86/135),
               旧逻辑依赖 source 列查重失效,导致同一题目被入库 3 次。前端 RichContent 引用
               渲染 3 张一模一样的卡。修法: 用 sha256(question + content[:500]) 写 meta.content_hash,
                查重时也按 content_hash 兜底。
          2. 绕过 LLM 重分析 (qa-bench 已评估) → analysis_status='done'
          3. created_by=None 表示系统自动创建 (与 auto_research 一致)
          4. quality_score = score/5.0; knowledge_type = scope (用于过滤)
          5. RichBlock 模式: tool_calls + rich_blocks 存到 knowledge.meta JSONB

        Returns: 已存在时返回旧行 (调用方跳过计数), 新建时返回新行
        """
        # 1a. 主查重: 按 source='qa-bench:qa_id'
        source_tag = f"qa-bench:{qa_id}"
        result = await self.db.execute(
            select(Knowledge).where(
                (Knowledge.source == source_tag)
                & (Knowledge.source_type == "auto_expansion")
            )
        )
        existing = result.scalar_one_or_none()
        if existing:
            logger.info(
                f"[#043] 自动拓展已存在 (qa_id={qa_id}, knowledge_id={existing.id}), 跳过"
            )
            return existing

        # 1b. 兜底查重: 按 content_hash (qa_id 重复/为空/source 脏时仍能防重复入库)
        content_hash = hashlib.sha256(
            f"{(question or '').strip()}|{(content or '')[:500]}".encode("utf-8")
        ).hexdigest()[:32]
        result_hash = await self.db.execute(
            select(Knowledge).where(
                (Knowledge.source_type == "auto_expansion")
                & text("meta->>'content_hash' = :content_hash")
            ).params(content_hash=content_hash)
        )
        existing_hash = result_hash.scalar_one_or_none()
        if existing_hash:
            logger.info(
                f"[#043] 自动拓展 content_hash 兜底命中 (qa_id={qa_id}, "
                f"knowledge_id={existing_hash.id}), 跳过"
            )
            return existing_hash

        # 2. 构造标题与内容
        title = f"[自动拓展-{qa_id}] {question[:60]}"
        rich_blocks_section = self._build_rich_blocks_section(
            question=question,
            content=content,
            tool_calls=tool_calls or [],
            rich_blocks=rich_blocks or [],
        )
        full_content = (
            f"## 问题\n{question}\n\n"
            f"## 回答\n{content}\n\n"
            f"## 工具调用\n{rich_blocks_section}"
        )

        # 3. 构造 meta (RichBlock 数据 + qa-bench 元信息)
        # ★ 2026-07-15: 加 content_hash 兜底 (sha256(question|content[:500])[:32])
        #   供入库查重 + 历史重复合并 admin CLI 使用
        meta = {
            "qa_id": qa_id,
            "intent": intent,
            "scope": scope,
            "score": score,
            "tool_calls": tool_calls or [],
            "rich_blocks": rich_blocks or [],
            "content_hash": content_hash,
            # 2026-12-05: quality_score 来自 qa-bench 评分（score/5），语义与管线算的
            # 「分析完整度」不同 ⇒ 标记来源，管线**不许**覆盖（见 _apply_analysis）。
            "quality_score_source": "external",
        }

        # 4. 入库
        category = self.SCOPE_TO_CATEGORY.get(scope or "", "基础知识")
        tags = ["自动拓展"]
        if intent:
            tags.append(f"intent:{intent}")
        if scope:
            tags.append(f"scope:{scope}")

        knowledge = Knowledge(
            title=title,
            content=full_content,
            category=category,
            tags=tags,
            source=source_tag,
            source_type="auto_expansion",
            created_by=None,  # 系统自动创建 (与 auto_research 一致)
            auto_researched=False,
            # 2026-12-05: 入口只建 pending，交给唯一管线（embedding → chunks →
            # tsvector → BM25 → LLM 分析）。原先这里直接写 done + 只补父向量，
            # 于是这些行永远没有 chunk、没有摘要（实测 25 条无 chunk、28 条无 summary）。
            analysis_status="pending",
            quality_score=score / 5.0 if score else None,
            knowledge_type=scope,
            meta=meta,
        )
        self.db.add(knowledge)
        await self.db.commit()
        await self.db.refresh(knowledge)

        # 5. 交给管线（Celery 不可用时保持 pending，由 beat 认领 —— 不丢行）
        try:
            analyze_knowledge_task.delay(knowledge.id, title, full_content)
        except Exception as e:
            logger.warning(
                f"[#043] 自动拓展入库任务入队失败, 保持 pending 等 beat 认领"
                f"(knowledge_id={knowledge.id}): {e}"
            )

        return knowledge

    @staticmethod
    def _build_rich_blocks_section(
        question: str,
        content: str,
        tool_calls: list,
        rich_blocks: list,
    ) -> str:
        """构造 RichBlock 模式内容 (Markdown 风格, 供前端 KnowledgeCard 渲染)

        输出示例:
          ### 🔧 工具调用
          - **search_knowledge** (query="zeta 电位")
          ### 📊 Rich Blocks
          - KnowledgeRefBlock × 2
          - FormulaBlock × 1
        """
        if not tool_calls and not rich_blocks:
            return "_(无工具调用)_"
        parts = []
        if tool_calls:
            parts.append("### 🔧 工具调用")
            for tc in tool_calls:
                name = tc.get("name", "?")
                inp = tc.get("input", {}) if isinstance(tc, dict) else {}
                inp_str = ", ".join(
                    f'{k}="{v}"' for k, v in list(inp.items())[:3]
                )
                parts.append(f"- **{name}** ({inp_str})")
        if rich_blocks:
            parts.append("\n### 📊 Rich Blocks")
            from collections import Counter
            block_counts = Counter(
                rb.get("type", "?") if isinstance(rb, dict) else "?"
                for rb in rich_blocks
            )
            for btype, count in block_counts.most_common():
                parts.append(f"- {btype} × {count}")
        return "\n".join(parts)

    # 2026-12-05: ``_embed_only`` / ``_generate_embedding`` 已删除 —— 它们只补父向量、
    # 不产 chunk/摘要，正是「入口绕过管线」的那条旁路（类 20.223：删符号前已 grep 全仓，
    # 唯一调用方是 auto_expansion 的 asyncio.create_task，已改走 analyze_knowledge_task）。

    async def update_knowledge(self, knowledge_id: int, **kwargs) -> Optional[Knowledge]:
        """更新知识条目

        v28 step 60: 更新时也清洗谐音人名
        """
        # 入参清洗
        cleaned_kwargs = {}
        for key, value in kwargs.items():
            if isinstance(value, str):
                cleaned_kwargs[key] = clean_person_names(value)
            elif isinstance(value, list):
                cleaned_kwargs[key] = [
                    clean_person_names(v) if isinstance(v, str) else v
                    for v in value
                ]
            else:
                cleaned_kwargs[key] = value

        knowledge = await self.get_knowledge(knowledge_id)
        if not knowledge:
            return None

        content_changed = False
        for key, value in cleaned_kwargs.items():
            if hasattr(knowledge, key) and value is not None:
                setattr(knowledge, key, value)
                if key == "content":
                    content_changed = True

        await self.db.commit()
        await self.db.refresh(knowledge)
        # 知识库版本 INCR — RAG query cache 键拼版本, 旧缓存失配 (WP4.3, best-effort)
        try:
            from app.services.base_semantic_cache import bump_kb_version
            await bump_kb_version()
        except Exception as e:
            logger.debug(f"bump_kb_version skip: {e}")
        # 内容变更 → 重刷全套内容索引 (WP3: 收敛到 resync_content_indexes 单一来源)
        if content_changed:
            from app.core.database import async_session as _root_session
            from sqlalchemy.ext.asyncio import async_sessionmaker as _mk, AsyncSession as _AS
            factory = _mk(_root_session().bind, class_=_AS, expire_on_commit=False)
            await resync_content_indexes(knowledge_id, knowledge.content or "", factory)
        return knowledge

    async def delete_knowledge(self, knowledge_id: int) -> bool:
        """删除**知识条目**（`storage_mode='kb'`）—— 知识侧硬删的唯一入口。

        2026-09-01 索引一致性: 硬删除时同步清理各检索索引 (全部 best-effort):
        - BM25 增量索引 remove
        - kg_entities 行 (knowledge_id == id)
        - Neo4j 实体 knowledge_ids 数组清引用
        (knowledge_chunks 由 FK ON DELETE CASCADE 自动清理)

        2026-12-05 修两处。此前 `DELETE /knowledge/{id}` 端点**绕过本方法**直接
        `db.delete`，而本方法全仓零调用方 ⇒ 下面两件事一件都没发生：

        ① **拒绝 drive 行**。网盘文件的删除必须走 `DriveService.permanent_delete`
           那条链 —— 只有它会级联硬删 kb 孪生行（否则孪生行成 404 死链）并 purge
           共享的 MinIO 对象。本方法既不级联也不 purge：删一条 drive 行 = 对象与孪生
           全部泄漏。⇒ 遇到 drive 行 **raise**（fail-loud），不是静默返回 False。
        ② **purge 缩略图对象**。`extract_to_kb` 把一条 drive 行**原地**翻成 kb 行时
           会保留它已有的缩略图（`ready` + `thumbnails/{id}.jpg`）；缩略图自
           2026-12-05 起第一次真的能生成 ⇒ 这类行被本方法删除后，MinIO 里会永久留下
           一个再无任何行引用的对象（类 20.265 的同型：删除链路漏收 key）。
           键按 `thumb_object_name(id)` 现算（不读 `thumbnail_path` —— failed/skipped
           的行它是 NULL，而对象可能已上传成功过）；**只 purge 缩略图**，不碰
           `file_path`：kb 孪生与网盘源共享同一个源对象，删它会打成 404。
        """
        from app.core.exceptions import NotFoundException, ValidationException

        knowledge = await self.get_knowledge(knowledge_id)
        if not knowledge:
            raise NotFoundException("知识", knowledge_id)
        if knowledge.storage_mode != "kb":
            raise ValidationException(
                f"知识条目 {knowledge_id} 是网盘文件（storage_mode={knowledge.storage_mode!r}），"
                "不能走知识删除：网盘文件必须先软删进回收站，再由 DriveService.permanent_delete "
                "硬删（它负责级联删除 kb 孪生并清理 MinIO 对象）"
            )

        from app.services.thumbnail_service import thumb_object_name

        thumb_key = thumb_object_name(knowledge_id)
        await self.db.delete(knowledge)
        await self.db.commit()

        # commit 之后 purge（MinIO 失败不回滚已成功的 DB 硬删）；逐 key 不抛
        from app.services.drive_object_gc import purge_minio_keys

        failures = purge_minio_keys([thumb_key])
        if failures:
            logger.warning(
                f"缩略图对象清理失败(knowledge_id={knowledge_id}, key={thumb_key})："
                "DB 行已删，对象留待孤儿巡检"
            )

        # 知识库版本 INCR — RAG query cache 键拼版本, 旧缓存失配 (WP4.3, best-effort)
        try:
            from app.services.base_semantic_cache import bump_kb_version
            await bump_kb_version()
        except Exception as e:
            logger.debug(f"bump_kb_version skip: {e}")

        # --- 索引清理 (best-effort, 失败只 warning) ---
        try:
            from app.services.bm25_service import _incremental_remove_document
            _incremental_remove_document(knowledge_id)
        except Exception as e:
            logger.warning(f"BM25 增量索引 remove 失败(knowledge_id={knowledge_id}): {e}")

        try:
            from app.models.kg_entity import KGEntity
            from sqlalchemy import delete as sa_delete
            result = await self.db.execute(
                sa_delete(KGEntity).where(KGEntity.knowledge_id == knowledge_id)
            )
            await self.db.commit()
            if result.rowcount:
                logger.info(f"kg_entities 清理(knowledge_id={knowledge_id}): {result.rowcount} 行")
        except Exception as e:
            logger.warning(f"kg_entities 清理失败(knowledge_id={knowledge_id}): {e}")

        try:
            from app.services.neo4j_service import get_neo4j_service
            get_neo4j_service().remove_knowledge_ref(knowledge_id)
        except Exception as e:
            logger.warning(f"Neo4j 引用清理失败(knowledge_id={knowledge_id}): {e}")

        return True

    async def create_from_file(
        self,
        title: str,
        content: str,
        file_path: str,
        file_name: str,
        file_type: str,
        created_by: Optional[int] = None
    ) -> Knowledge:
        """从上传文件创建知识条目，后台自动分析"""
        knowledge = Knowledge(
            title=title,
            content=content,
            file_path=file_path,
            file_name=file_name,
            file_type=file_type,
            created_by=created_by,
        )
        self.db.add(knowledge)
        await self.db.commit()
        await self.db.refresh(knowledge)
        # 后台：生成嵌入 + LLM 分析（Celery 任务，2026-06-29 修复 #257）
        try:
            analyze_knowledge_task.delay(knowledge.id, title, content)
        except Exception as e:
            logger.warning(f"[knowledge_service] Celery 任务入队失败(knowledge_id={knowledge.id}): {e}")
        return knowledge

    async def _analyze_and_embed(self, knowledge_id: int, title: str, content: str):
        """向后兼容薄壳（2026-06-29 修复 #257 改为 Celery 任务）。

        新代码请用 `analyze_knowledge_task.delay(knowledge_id, title, content)`。
        保留本方法仅为兼容旧测试 / 旧调用方（如 `await service._analyze_and_embed(...)`）。
        复用全局 async_session（在 FastAPI event loop 上跑，安全）。
        """
        from app.core.database import async_session
        from sqlalchemy.ext.asyncio import async_sessionmaker, AsyncSession
        factory = async_sessionmaker(async_session().bind, class_=AsyncSession, expire_on_commit=False)
        await _run_analyze_and_embed(knowledge_id, title, content, factory)

    async def create_from_conversation(
        self,
        title: str,
        content: str,
        category: Optional[str] = None,
        tags: Optional[List[str]] = None,
        created_by: Optional[int] = None,
        session_id: Optional[str] = None
    ) -> Knowledge:
        """从对话中创建知识条目"""
        knowledge = Knowledge(
            title=title,
            content=content,
            category=category,
            tags=tags or [],
            source=f"对话记录#{session_id}" if session_id else "对话记录",
            source_type="conversation",
            created_by=created_by,
        )
        self.db.add(knowledge)
        await self.db.commit()
        await self.db.refresh(knowledge)
        # 知识库版本 INCR — RAG query cache 键拼版本, 旧缓存失配 (WP4.3, best-effort)
        try:
            from app.services.base_semantic_cache import bump_kb_version
            await bump_kb_version()
        except Exception as e:
            logger.debug(f"bump_kb_version skip: {e}")
        # 后台生成嵌入（如果未提供分类则由 LLM 分析，Celery 任务，2026-06-29 修复 #257）
        try:
            analyze_knowledge_task.delay(knowledge.id, title, content)
        except Exception as e:
            logger.warning(f"[knowledge_service] Celery 任务入队失败(knowledge_id={knowledge.id}): {e}")
        return knowledge

    async def search_semantic(self, query: str, top_k: int = 5, category: Optional[str] = None) -> List[dict]:
        """语义搜索 - 使用pgvector余弦距离（如果可用）"""
        try:
            # 检查 pgvector 扩展是否可用
            check = await self.db.execute(text("SELECT 1 FROM pg_extension WHERE extname = 'vector'"))
            if not check.scalar():
                # pgvector 不可用，回退到关键词搜索
                return await self._search_keyword_fallback(query, top_k, category)

            from app.services.embedding_service import get_or_compute_query_embedding
            # W99 P2 perf: query embedding 走 Redis 缓存, 命中 < 5ms
            query_embedding = await get_or_compute_query_embedding(query, has_query_prompt=True)
            if query_embedding is None:
                return await self._search_keyword_fallback(query, top_k, category)

            # 2026-07-01 课题组网盘 PR1: 加 deleted_at IS NULL + storage_mode='kb' 过滤
            # drive 模式不入 embedding 索引, 软删除条目不可检索
            # PR2.10 课题组网盘: 加 visibility IN ('team','public') 过滤
            # private 文件即使 owner 也不通过 search_knowledge 看到 (走 search_my_files 工具)
            stmt = select(
                Knowledge,
                # 2026-11-17: 切 embedding_mm (1536d, MiniMax embo-01)
                Knowledge.embedding_mm.cosine_distance(query_embedding).label("distance")
            ).where(
                Knowledge.deleted_at.is_(None),
                Knowledge.storage_mode == "kb",
                Knowledge.visibility.in_(["team", "public"]),
            )

            if category:
                stmt = stmt.where(Knowledge.category == category)

            # 2026-11-17: 切 embedding_mm (1536d, MiniMax embo-01)
            stmt = stmt.order_by(Knowledge.embedding_mm.cosine_distance(query_embedding))
            stmt = stmt.limit(top_k)

            result = await self.db.execute(stmt)
            rows = result.all()

            raw_results = [
                {
                    "id": row.Knowledge.id,
                    "title": row.Knowledge.title,
                    "content": row.Knowledge.content[:500],
                    "category": row.Knowledge.category,
                    "tags": row.Knowledge.tags,
                    "source": row.Knowledge.source,
                    "created_at": row.Knowledge.created_at,
                    "score": round(1.0 - row.distance, 4)
                }
                for row in rows
            ]
            # ★ 2026-07-15 修复: 防御性按 title 去重 (历史重复入库导致 3+ 条同 title)
            return self._dedup_search_results_by_title(raw_results)
        except Exception:
            # pgvector 不可用，回退到关键词搜索
            return await self._search_keyword_fallback(query, top_k, category)

    async def _search_keyword_fallback(self, query: str, top_k: int = 5, category: Optional[str] = None) -> List[dict]:
        """关键词搜索回退"""
        # 2026-07-01 课题组网盘 PR1: 加 deleted_at IS NULL + storage_mode='kb' 过滤
        # PR2.10: 加 visibility IN ('team','public') 过滤 (硬边界)
        stmt = select(Knowledge).where(
            Knowledge.deleted_at.is_(None),
            Knowledge.storage_mode == "kb",
            Knowledge.visibility.in_(["team", "public"]),
            or_(
                Knowledge.title.ilike(f"%{query}%"),
                Knowledge.content.ilike(f"%{query}%")
            )
        )
        if category:
            stmt = stmt.where(Knowledge.category == category)
        stmt = stmt.limit(top_k)
        result = await self.db.execute(stmt)
        rows = result.scalars().all()
        raw_results = [
            {
                "id": r.id,
                "title": r.title,
                "content": r.content[:500],
                "category": r.category,
                "tags": r.tags,
                "source": r.source,
                "created_at": r.created_at,
                "score": 0.5
            }
            for r in rows
        ]
        # ★ 2026-07-15 修复: 防御性按 title 去重
        return self._dedup_search_results_by_title(raw_results)

    @staticmethod
    def _dedup_search_results_by_title(results: List[dict]) -> List[dict]:
        """搜索结果按 title 去重, 保留 score 最高的条目

        ★ 2026-07-15 修复: 防御性兜底, 防止历史脏数据 (DB 中多条同 title 重复入库)
        导致前端 RichContent 引用渲染多张一模一样卡片。
        设计:
          - 同 title → 只保留 score 最高 (语义搜索 score 越接近 1 越相关)
          - 平局 → 保留 id 最大 (新数据优先, 假设是后期 re-analysis 后的版本)
          - 保持原始顺序 (按 score 降序, 入参已排序)
          - 空 title 直接跳过 (不入 dedup map, 也不入输出)
        """
        if not results:
            return results
        # 1. 每个 title 的最佳 id
        best_id_by_title: dict[str, int] = {}
        for r in results:
            title = (r.get("title") or "").strip()
            if not title:
                continue
            rid = r["id"]
            rscore = r.get("score", 0.0)
            if title not in best_id_by_title:
                best_id_by_title[title] = rid
                continue
            # 在 results 中找 prev
            prev_id = best_id_by_title[title]
            prev = next((x for x in results if x["id"] == prev_id), None)
            if prev is None:
                best_id_by_title[title] = rid
                continue
            if rscore > prev.get("score", 0.0) or (
                rscore == prev.get("score", 0.0) and rid > prev_id
            ):
                best_id_by_title[title] = rid
        # 2. 按原始顺序输出, 每 title 只输出 1 次 (the best)
        # 找到 title 第一次出现且是 best 的位置
        seen: set = set()
        output: list[dict] = []
        for r in results:
            title = (r.get("title") or "").strip()
            if not title or title in seen:
                continue
            # 第一次出现的 title: 仅当它是 best 时 append
            if best_id_by_title.get(title) == r["id"]:
                seen.add(title)
                output.append(r)
        return output

    async def reanalyze(self, knowledge_id: int):
        """重新分析指定知识条目（嵌入 + LLM 分析 + 关联）

        2026-12-05：派发前必须**先把行重置回 pending**，否则 ``analyze_knowledge_task``
        里的 ``claim_for_ingest`` 认领不到（认领谓词是 ``pending`` 或未超上限的
        ``partial``）⇒ 对一条 ``done`` 行点「重新分析」会**静默什么都不做**。
        重置走所有者的 ``reset_to_pending``：它同时把 ``meta.ingest_attempts`` 归零
        （该计数只增不减，不归零则重置后立刻又撞上 ``MAX_INGEST_ATTEMPTS``）。

        ``clear_analysis=True``：清掉旧摘要/分类/标签，让管线真的重跑 LLM。
        旧值在清空**之前**被存进 ``meta.ingest_prior_analysis``；退化守卫在管线侧
        （``_stage_analysis`` 的 ``prior_analysis``）优先读这份快照：本次 LLM
        若没产出 summary，旧值**被写回**，行落 ``partial`` 而不是 ``done``。

        ⚠️ 2026-12-05 修：原先守卫从**当前行**取快照，而当前行已被这里清空
        ⇒ 守卫无值可恢复，与本 docstring 宣称的「旧值不会被清空覆盖」矛盾
        （类 20.262「覆盖式重跑毁掉派生数据」的同型）。
        """
        knowledge = await self.get_knowledge(knowledge_id)
        if not knowledge:
            return None

        from app.services.rag_auto_ingest_service import reset_to_pending

        try:
            reset_to_pending(knowledge, reason="reanalyze", clear_analysis=True)
            await self.db.commit()
        except Exception as e:
            # 状态只有 transition() 能写；它抛了就不能继续派发（否则任务认领不到）。
            logger.error(
                f"[knowledge_service] reanalyze 重置失败(knowledge_id={knowledge_id}): {e}",
                exc_info=True,
            )
            return None

        # 重启后台分析（会覆盖现有状态和数据，Celery 任务，2026-06-29 修复 #257）
        try:
            analyze_knowledge_task.delay(knowledge_id, knowledge.title, knowledge.content)
        except Exception as e:
            logger.warning(f"[knowledge_service] Celery 任务入队失败(knowledge_id={knowledge_id}): {e}")
        return knowledge

    async def reformat_content(self, knowledge_id: int):
        """AI 排版整理指定知识条目的内容（v28 step 18: 用 Celery 抗重启）

        之前用 asyncio.create_task() 在 FastAPI 进程内 spawn 任务，
        进程重启任务丢失 → formatted_content 永远不更新。
        改用 Celery delay() 把任务扔到 Redis broker，worker 进程重启后仍能 resume。
        """
        knowledge = await self.get_knowledge(knowledge_id)
        if not knowledge:
            return None

        # 触发 Celery 任务（不等结果，立即返回）
        from app.services.content_formatter_service import reformat_knowledge_task
        reformat_knowledge_task.delay(knowledge_id)
        logger.info(f"reformat_content: knowledge_id={knowledge_id} Celery 任务已派发")
        return knowledge

    async def _reformat_task(self, knowledge_id: int, title: str, content: str):
        """v28 step 18 兼容保留：FastAPI 进程内的重排（已废弃，由 Celery task 替代）

        保留仅为兼容旧测试 / 旧调用方。新代码应走 reformat_content() -> Celery delay()。
        """
        logger.warning("_reformat_task 已废弃，请用 Celery 任务")
