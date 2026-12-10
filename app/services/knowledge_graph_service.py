"""知识图谱服务 — 自动发现并维护知识条目之间的关联"""

import json
import logging
from typing import List, Optional

from sqlalchemy import select, or_, and_, text, func
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.knowledge import Knowledge, KnowledgeRelation
from app.core.llm import get_anthropic_client, get_default_model, parse_llm_json, extract_text_from_response

logger = logging.getLogger("microbubble.knowledge_graph")


class KnowledgeGraphService:
    """知识图谱服务 — 自动发现并维护知识之间的关联"""

    SIMILARITY_THRESHOLD = 0.65  # 余弦相似度阈值

    def __init__(self, db: AsyncSession):
        self.db = db

    async def build_relations_for(self, knowledge_id: int):
        """为新入库的知识条目自动建立关联关系 — LLM 判定具体关系类型

        2026-12-05: **drive 行不参与关系图**（源与目标两侧都排除）。

        原因：drive 行的 ``content`` 是 ``[drive upload] <文件名>`` 占位串，
        它们的 ``summary/category/tags/key_concepts`` 历史上是 LLM 拿占位串生成的
        垃圾（实测 278 条）。这些字段被本服务用来算相似度与喂 LLM，于是垃圾进了
        ``knowledge_relations``（实测 7564/21218 条关系至少一端是 drive 行）。
        排除后标签云、分类聚合与关系图只剩真实正文（``storage_mode='kb'``）。
        """
        result = await self.db.execute(
            select(Knowledge).where(Knowledge.id == knowledge_id)
        )
        source = result.scalar_one_or_none()
        if not source:
            return
        if getattr(source, "storage_mode", "kb") != "kb":
            logger.debug(
                "drive 行不参与知识关系图(knowledge_id=%s, storage_mode=%s)",
                knowledge_id,
                getattr(source, "storage_mode", None),
            )
            return

        result = await self.db.execute(
            select(Knowledge).where(
                Knowledge.id != knowledge_id,
                Knowledge.storage_mode == "kb",
            )
        )
        targets = result.scalars().all()

        if not targets:
            logger.info(f"知识库尚无其他条目，跳过关联(knowledge_id={knowledge_id})")
            return

        # 1. 用 embedding 相似度筛选候选对
        candidates = []
        for target in targets:
            sim_score = await self._calc_similarity(source, target)
            if sim_score is None:
                sim_score = self._tag_similarity(source, target)
            if sim_score and sim_score >= self.SIMILARITY_THRESHOLD:
                candidates.append((target, sim_score))

        if not candidates:
            logger.info(f"无相似候选(knowledge_id={knowledge_id})")
            return

        # 2. LLM 批量判定关系类型
        llm_relations = await self._classify_relations_llm(source, candidates)

        # 3. 写入关系
        relations = []
        for rel in llm_relations:
            relations.append({
                "source_id": knowledge_id,
                "target_id": rel["target_id"],
                "relation_type": rel["type"],
                "score": round(rel["confidence"], 4),
                "reason": rel["reason"],
                "created_by": "llm"
            })

        await self._bulk_create_relations(relations)

        # 建立双向关联
        reverse_relations = [
            {
                "source_id": r["target_id"],
                "target_id": r["source_id"],
                "relation_type": r["relation_type"],
                "score": r["score"],
                "reason": r["reason"],
                "created_by": "llm"
            }
            for r in relations
        ]
        await self._bulk_create_relations(reverse_relations)

        if relations:
            types = set(r["relation_type"] for r in relations)
            logger.info(f"建立 {len(relations)} 对知识关联(knowledge_id={knowledge_id}), 类型: {types}")

    async def _classify_relations_llm(self, source: Knowledge, candidates: list) -> List[dict]:
        """用 LLM 批量判定源条目与候选条目的关系类型

        Args:
            source: 源知识条目
            candidates: [(target_knowledge, sim_score), ...] (最多 8 个)

        Returns:
            [{"target_id": int, "type": str, "reason": str, "confidence": float}, ...]
        """
        if not candidates:
            return []

        # 构建候选条目文本
        candidate_texts = []
        for i, (target, sim_score) in enumerate(candidates):
            summary = (target.summary or target.content or "")[:200]
            concepts = ", ".join(target.key_concepts[:4]) if target.key_concepts else "无"
            candidate_texts.append(
                f"[{i}] 标题: {target.title}\n"
                f"    摘要: {summary}\n"
                f"    核心概念: {concepts}\n"
                f"    余弦相似度: {sim_score:.2%}"
            )

        source_summary = (source.summary or source.content or "")[:200]
        source_concepts = ", ".join(source.key_concepts[:4]) if source.key_concepts else "无"

        prompt = f"""你是微纳米气泡课题组的AI知识管理助手。分析源文档与各候选文档之间的关系类型。

源文档:
标题: {source.title}
摘要: {source_summary}
核心概念: {source_concepts}

候选文档:
{chr(10).join(candidate_texts)}

对每个候选文档，判断与源文档的关系类型（可多个），从以下选择：
- supports: 两者实验数据或结论互相支持
- contradicts: 两者发现或结论互相矛盾
- method_inherits: 前者使用或扩展了后者的方法（或反之）
- cites: 前者直接引用或参考了后者
- prerequisite: 理解前者需要先了解后者的基础概念
- compares: 两者明确对比或比较方法/条件
- supplements: 前者补充了后者未涉及的方面
- extends: 前者在后者的基础上进行了扩展
- similar: 主题相似但没有明确的深层关系

返回严格的JSON格式（不要其他文字）：
{{
  "relations": [
    {{"candidate_index": 0, "types": [{{"type": "supports", "reason": "具体理由", "confidence": 0.85}}]}},
    {{"candidate_index": 1, "types": [{{"type": "similar", "reason": "具体理由", "confidence": 0.7}}]}}
  ]
}}"""

        try:
            client = get_anthropic_client()
            response = await client.messages.create(
                model=get_default_model(),
                max_tokens=1500,
                timeout=45,
                thinking={'type': 'disabled'},
                messages=[{"role": "user", "content": prompt}],
            )
            text = extract_text_from_response(response)
            result = parse_llm_json(text)

            if not isinstance(result, dict) or "relations" not in result:
                # 回退：全部用 similar + embedding 分数
                logger.warning("LLM 关系分类返回格式异常，使用 similar 回退")
                return [
                    {"target_id": target.id, "type": "similar",
                     "reason": f"语义相似度 {sim_score:.2%}", "confidence": sim_score}
                    for target, sim_score in candidates
                ]

            # 解析结果
            relations = []
            for rel_entry in result["relations"]:
                idx = rel_entry.get("candidate_index", -1)
                if idx < 0 or idx >= len(candidates):
                    continue
                target, sim_score = candidates[idx]
                types = rel_entry.get("types", [])
                if not types:
                    # LLM 未识别出具体关系，回退 similar
                    relations.append({
                        "target_id": target.id, "type": "similar",
                        "reason": f"语义相似度 {sim_score:.2%}", "confidence": sim_score
                    })
                else:
                    for t in types:
                        relations.append({
                            "target_id": target.id,
                            "type": t.get("type", "similar"),
                            "reason": t.get("reason", f"语义相似度 {sim_score:.2%}"),
                            "confidence": t.get("confidence", sim_score),
                        })

            return relations

        except Exception as e:
            logger.warning(f"LLM 关系分类失败，使用 similar 回退: {e}")
            return [
                {"target_id": target.id, "type": "similar",
                 "reason": f"语义相似度 {sim_score:.2%}", "confidence": sim_score}
                for target, sim_score in candidates
            ]

    async def _calc_similarity(self, a: Knowledge, b: Knowledge) -> Optional[float]:
        """计算两个条目的语义相似度"""
        try:
            # 2026-11-17: 切 embedding_mm (1536d, MiniMax embo-01)
            if a.embedding_mm is None or b.embedding_mm is None:
                return None

            # Use pgvector cosine_distance via SQLAlchemy column expression
            stmt = select(
                1 - Knowledge.embedding_mm.cosine_distance(b.embedding_mm)
            ).where(Knowledge.id == a.id)
            result = await self.db.execute(stmt)
            row = result.one_or_none()
            return float(row[0]) if row and row[0] is not None else None
        except Exception as e:
            logger.debug(f"相似度计算失败: {e}")
            return None

    def _tag_similarity(self, a: Knowledge, b: Knowledge) -> Optional[float]:
        """基于标签重叠计算相似度回退（embedding 不可用时的备用方案）"""
        a_tags = set(t.lower() for t in (a.tags or []))
        b_tags = set(t.lower() for t in (b.tags or []))
        if not a_tags or not b_tags:
            return None
        overlap = len(a_tags & b_tags)
        if overlap < 2:
            return None
        return min(0.5 + overlap * 0.1, 0.85)

    def _concept_overlap(self, a: Knowledge, b: Knowledge) -> List[str]:
        """计算两个条目的概念重叠"""
        a_concepts = set(a.key_concepts or [])
        b_concepts = set(b.key_concepts or [])
        return list(a_concepts & b_concepts)

    def _list_overlap(self, a: Optional[List], b: Optional[List]) -> List[str]:
        """计算两个列表的重叠"""
        a_set = set(a or [])
        b_set = set(b or [])
        return list(a_set & b_set)

    async def _bulk_create_relations(self, relations: List[dict]):
        """批量创建关系（去重）"""
        for rel in relations:
            # 检查是否已存在相同关系
            result = await self.db.execute(
                select(KnowledgeRelation).where(and_(
                    KnowledgeRelation.source_id == rel["source_id"],
                    KnowledgeRelation.target_id == rel["target_id"],
                    KnowledgeRelation.relation_type == rel["relation_type"],
                ))
            )
            existing = result.scalar_one_or_none()
            if existing:
                # 更新分数（取最高值）
                if rel["score"] > existing.score:
                    existing.score = rel["score"]
                    existing.reason = rel["reason"]
                continue

            relation = KnowledgeRelation(**rel)
            self.db.add(relation)

        await self.db.commit()

    async def _fetch_graph_nodes(self, ids: List[int]) -> dict:
        """批量取图谱节点摘要。

        2026-12-10 查询层优化：只读 id/title/category 三列。原实现
        `select(Knowledge)` 会把 content / embedding(1024d) / embedding_mm(1536d)
        / formatted_content 等大列一并读回，而前端图谱只用得到这三个字段。
        """
        if not ids:
            return {}
        result = await self.db.execute(
            select(Knowledge.id, Knowledge.title, Knowledge.category)
            .where(Knowledge.id.in_(ids))
        )
        return {
            row.id: {
                "id": row.id,
                "title": (row.title or "")[:30],
                "category": row.category or "未分类",
                "size": 1,
            }
            for row in result.all()
        }

    async def get_related(self, knowledge_id: int,
                          relation_types: Optional[List[str]] = None,
                          limit: int = 10) -> List[dict]:
        """获取与指定条目关联的知识"""
        # 2026-12-10: 只 select 实际用到的列 —— 原 `select(KnowledgeRelation, Knowledge)`
        # 会把目标条目的 content/embedding 等大列也读回来。
        stmt = select(
            Knowledge.id.label("knowledge_id"),
            Knowledge.title.label("knowledge_title"),
            Knowledge.category.label("knowledge_category"),
            Knowledge.summary.label("knowledge_summary"),
            KnowledgeRelation.relation_type,
            KnowledgeRelation.score,
            KnowledgeRelation.reason,
        ).select_from(KnowledgeRelation).join(
            Knowledge, KnowledgeRelation.target_id == Knowledge.id
        ).where(
            KnowledgeRelation.source_id == knowledge_id
        ).order_by(
            KnowledgeRelation.score.desc()
        ).limit(limit)

        if relation_types:
            stmt = stmt.where(KnowledgeRelation.relation_type.in_(relation_types))

        result = await self.db.execute(stmt)
        rows = result.all()

        return [
            {
                "id": row.knowledge_id,
                "title": row.knowledge_title,
                "category": row.knowledge_category,
                "summary": row.knowledge_summary,
                "relation_type": row.relation_type,
                "score": row.score,
                "reason": row.reason,
            }
            for row in rows
        ]

    async def get_knowledge_graph(self, center_id: Optional[int] = None,
                                  depth: int = 2, limit: int = 50) -> dict:
        """获取知识图谱数据（用于前端可视化）

        2026-12-10 查询层优化：原实现每个节点执行 2 条 SQL（节点全实体 + 关系 join
        Knowledge 全实体），50 节点约 100 条 SQL（容器内实测 1112ms）。改为按 BFS
        层批量：每层至多 1 条节点摘要查询 + 1 条关系查询，节点只读 id/title/category。
        depth=2/limit=50 至多 6 条 SQL（节点数达到 limit 时提前结束，实测 4 条），
        边与节点的集合语义与旧实现一致（5 组真实中心/全局图谱 sha256 全等）。
        """
        nodes = {}
        edges = []

        if center_id:
            # 从中心节点展开（FIFO 层序，与旧实现的弹出顺序一致）
            visited = set()
            level = [(center_id, 0)]

            while level and len(nodes) < limit:
                # 先剔除「已访问 / 超过 depth」的候选，再取摘要 —— 否则会在
                # depth 边界外多打一条无用的 payload 查询
                candidates = [
                    (nid, dep) for nid, dep in level
                    if dep <= depth and nid not in visited
                ]
                if not candidates:
                    break
                # 当前层候选节点的摘要一次取回
                payloads = await self._fetch_graph_nodes(
                    list(dict.fromkeys(nid for nid, _ in candidates))
                )
                current = []
                for nid, dep in candidates:
                    # 同层可能因多条边重复入队；旧实现第二次弹出时被 visited 跳过
                    if nid in visited:
                        continue
                    # 节点上限语义与旧实现一致：到达 limit 后不再弹出新节点
                    if len(nodes) >= limit:
                        break
                    visited.add(nid)
                    if nid in payloads:
                        nodes[nid] = payloads[nid]
                    current.append((nid, dep))
                if not current:
                    break

                # 本层所有源节点的出边一次取回（旧实现每个源节点 1 条 SQL）
                rel_rows = (await self.db.execute(
                    select(
                        KnowledgeRelation.source_id,
                        KnowledgeRelation.target_id,
                        KnowledgeRelation.relation_type,
                        KnowledgeRelation.score,
                    ).where(KnowledgeRelation.source_id.in_(
                        [nid for nid, _ in current]
                    ))
                )).all()
                rel_by_source = {}
                for row in rel_rows:
                    rel_by_source.setdefault(row.source_id, []).append(row)

                next_level = []
                for nid, dep in current:
                    # 旧实现每个源节点的关系查询带 .limit(limit)，这里在内存里截断
                    for row in rel_by_source.get(nid, [])[:limit]:
                        edges.append({
                            "source": nid,
                            "target": row.target_id,
                            "type": row.relation_type,
                            "score": row.score,
                        })
                        if row.target_id not in visited:
                            next_level.append((row.target_id, dep + 1))
                level = next_level

            # BFS 未找到任何关联节点时，至少返回中心节点自身
            if not nodes:
                nodes.update(await self._fetch_graph_nodes([center_id]))

        else:
            # 全局图谱：获取最活跃的关联
            rel_rows = (await self.db.execute(
                select(
                    KnowledgeRelation.source_id,
                    KnowledgeRelation.target_id,
                    KnowledgeRelation.relation_type,
                    KnowledgeRelation.score,
                ).order_by(
                    KnowledgeRelation.score.desc()
                ).limit(limit)
            )).all()

            # 批量取关系两端节点摘要（旧实现每行最多 2 条 SQL ⇒ 最多 100 条）
            node_ids = set()
            for row in rel_rows:
                node_ids.add(row.source_id)
                node_ids.add(row.target_id)
            payloads = await self._fetch_graph_nodes(list(node_ids))

            for row in rel_rows:
                source_id = row.source_id
                target_id = row.target_id
                # 保持旧实现的节点插入顺序：先 source 后 target
                for nid in (source_id, target_id):
                    if nid not in nodes and nid in payloads:
                        nodes[nid] = payloads[nid]
                edges.append({
                    "source": source_id,
                    "target": target_id,
                    "type": row.relation_type,
                    "score": row.score,
                })

            # 全局图谱无关联时，返回最近知识作为孤立节点
            if not nodes:
                result = await self.db.execute(
                    select(Knowledge.id, Knowledge.title, Knowledge.category)
                    .order_by(Knowledge.created_at.desc()).limit(limit)
                )
                for kn in result.all():
                    nodes[kn.id] = {
                        "id": kn.id,
                        "title": (kn.title or "")[:30],
                        "category": kn.category or "未分类",
                        "size": 1,
                    }

        # 计算节点度数（关联数）
        for edge in edges:
            sid, tid = edge["source"], edge["target"]
            if sid in nodes:
                nodes[sid]["size"] = nodes[sid].get("size", 1) + 0.5
            if tid in nodes:
                nodes[tid]["size"] = nodes[tid].get("size", 1) + 0.5

        return {
            "nodes": list(nodes.values()),
            "edges": edges,
        }

    async def get_dynamic_categories(self) -> List[dict]:
        """获取动态分类列表（从实际数据中聚合）

        2026-12-05: 只统计 ``storage_mode='kb'`` —— drive 行的 category 是 LLM
        拿 ``[drive upload] <文件名>`` 占位串猜出来的（实测 278 条），把它们
        聚合进分类列表等于让文件名冒充学科分类。
        """
        stmt = select(
            Knowledge.category,
            func.count(Knowledge.id).label("count")
        ).where(
            Knowledge.storage_mode == "kb",
            Knowledge.category.isnot(None),
            Knowledge.category != ""
        ).group_by(
            Knowledge.category
        ).order_by(
            func.count(Knowledge.id).desc()
        )
        result = await self.db.execute(stmt)
        rows = result.all()
        return [{"name": row.category, "count": row.count} for row in rows]

    async def get_tag_cloud(self, min_freq: int = 1, limit: int = 50) -> List[dict]:
        """获取标签云（频率排序）

        2026-12-05: 只统计 ``storage_mode='kb'``（同上：drive 行的 tags 是占位串
        分析产物，实测 278 条，进标签云就是垃圾标签）。
        """
        stmt = text("""
            SELECT unnest(tags) AS tag, COUNT(*) AS freq
            FROM knowledge
            WHERE tags IS NOT NULL
              AND storage_mode = 'kb'
            GROUP BY tag
            HAVING COUNT(*) >= :min_freq
            ORDER BY freq DESC
            LIMIT :limit
        """)
        result = await self.db.execute(stmt, {"min_freq": min_freq, "limit": limit})
        rows = result.all()
        return [{"name": row.tag, "count": row.freq} for row in rows]

    async def get_knowledge_stats(self) -> dict:
        """获取知识库统计"""
        # 总数
        result = await self.db.execute(select(func.count(Knowledge.id)))
        total = result.scalar() or 0

        # 各类型的数量
        result = await self.db.execute(
            select(
                Knowledge.knowledge_type,
                func.count(Knowledge.id).label("count")
            ).where(
                Knowledge.knowledge_type.isnot(None),
                Knowledge.knowledge_type != ""
            ).group_by(Knowledge.knowledge_type).order_by(func.count(Knowledge.id).desc())
        )
        type_rows = result.all()
        types = {row.knowledge_type: row.count for row in type_rows}

        # 分析状态统计
        result = await self.db.execute(
            select(
                Knowledge.analysis_status,
                func.count(Knowledge.id).label("count")
            ).group_by(Knowledge.analysis_status)
        )
        status_rows = result.all()
        statuses = {row.analysis_status: row.count for row in status_rows}

        # 关联数统计
        result = await self.db.execute(select(func.count(KnowledgeRelation.id)))
        relation_count = result.scalar() or 0

        # 自动研究条目数
        result = await self.db.execute(
            select(func.count(Knowledge.id)).where(
                Knowledge.auto_researched == True
            )
        )
        auto_researched = result.scalar() or 0

        return {
            "total": total,
            "types": types,
            "analysis_status": statuses,
            "relations": relation_count,
            "auto_researched": auto_researched,
        }


# ============================================================================
# PR8 (W94 +4): 实体链接入口 — 模块级新增, 0 改 KnowledgeGraphService 类方法
#
# 派工 brief 段 2: "knowledge_graph_service.py —— 仅新增 _add_entity_links 入口
#                  (不改原 build_relations_for 函数体)"
#
# 类 20 #35 据实上报: brief 用词 "_add_entity_links 入口" 暗示类方法 (下划线前缀).
# 实测 build_relations_for 是 KnowledgeGraphService 类方法 (L24), 若把
# _add_entity_links 加为类方法则 `git diff -U0 | grep '^[+-]def'` 仍为 0
# (类方法缩进 4 空格, 不匹配 `^[+-]def`), **但**件 4a 语义是"老核心 unchanged".
#
# 处置 (沿用 PR3 bm25_service.py +3 module-level 包装函数已批模式):
# 采用**模块级函数** `_add_entity_links(db, knowledge_id)`, 理由:
# 1. 0 触碰类体 (连缩进块都不进), 件 4a 语义最强守恒
# 2. 与 get_kg_builder() / get_graph_retriever() 模块级工厂函数风格一致
# 3. 可被 knowledge_service Step 5b 钩子直接 import 调用, 无需实例化 Service
# 保留下划线前缀 (brief 命名) 表示内部入口, 同时导出无下划线别名供钩子调用.
# ============================================================================


async def _add_entity_links(db: AsyncSession, knowledge_id: int) -> dict:
    """为单条知识抽取扁平实体并写 kg_entities (PR8 实体链召回数据源)

    独立容错: 任何异常都不抛出 (调用方 Step 5b 钩子已包 try/except, 双保险),
    返回统计 dict 供日志。

    与已有实体链路的分工:
    - Step 4 build_relations_for  → knowledge_relations (知识条目间关联)
    - Step 5 merge_entities_from_document → knowledge_entities (SPO 三元组)
    - Step 6 build_graph_for_knowledge   → Neo4j 图谱
    - **Step 5b _add_entity_links        → kg_entities (扁平命名实体, PR8 新增)**

    Returns:
        {"created": int, "updated": int, "skipped": int, "total": int}
    """
    stats = {"created": 0, "updated": 0, "skipped": 0, "total": 0}
    try:
        from app.models.kg_entity import KGEntity, coerce_entity_type, normalize_entity_name
        from app.services.kg_embedding import generate_kg_entity_embedding

        candidates = await _extract_flat_entities(db, knowledge_id)
        stats["total"] = len(candidates)
        if not candidates:
            return stats

        for cand in candidates:
            name = normalize_entity_name(cand.get("entity_name"))
            etype = coerce_entity_type(cand.get("entity_type"))
            if not name:
                stats["skipped"] += 1
                continue

            existing_q = select(KGEntity).where(
                and_(
                    KGEntity.entity_name == name,
                    KGEntity.entity_type == etype,
                    KGEntity.knowledge_id == knowledge_id,
                )
            )
            existing = (await db.execute(existing_q)).scalar_one_or_none()

            if existing is not None:
                # 幂等: 重跑只累计 mention_count + 刷新 last_seen_at
                existing.mention_count = (existing.mention_count or 1) + 1
                existing.last_seen_at = func.now()
                stats["updated"] += 1
                continue

            entity = KGEntity(
                entity_name=name,
                entity_type=etype,
                knowledge_id=knowledge_id,
                mention_count=int(cand.get("mention_count") or 1),
            )
            emb = await generate_kg_entity_embedding(name, etype)
            if emb:
                # 2026-11-17: 切 embedding_mm (1536d, MiniMax embo-01); 旧列冻结保留为回滚
                entity.embedding_mm = emb
            db.add(entity)
            stats["created"] += 1

        await db.commit()
        logger.info(
            "[PR8] kg_entities 写入完成(knowledge_id=%s): %s",
            knowledge_id,
            stats,
        )
    except Exception as e:
        logger.warning(
            "[PR8] 实体链接入失败(knowledge_id=%s): %s", knowledge_id, e
        )
    return stats


async def _extract_flat_entities(
    db: AsyncSession, knowledge_id: int
) -> List[dict]:
    """从已有 knowledge_entities (SPO 三元组) 派生扁平实体候选

    **复用而非重算** — 已有 Step 5 EntityService.merge_entities_from_document
    已做过 LLM 三元组抽取, PR8 不重复调 LLM (省 token + 省延迟):
    - subject → 扁平实体 (类型按 predicate 启发式推断)
    - object  → 扁平实体 (同上)
    - 三元组 occurrence_count → mention_count

    Neo4j 路 (Step 6) 已抽实体但依赖外部服务, 不作为数据源 (降级安全)。
    """
    out: List[dict] = []
    try:
        from app.models.knowledge_entity import KnowledgeEntity

        stmt = select(KnowledgeEntity).where(
            KnowledgeEntity.source_knowledge_ids.any(knowledge_id)
        )
        rows = (await db.execute(stmt)).scalars().all()
        seen: set = set()
        for triple in rows:
            for raw_name, role in (
                (triple.subject, "subject"),
                (triple.object, "object"),
            ):
                if not raw_name:
                    continue
                name = str(raw_name).strip()
                if not name or len(name) > 500:
                    continue
                etype = _infer_entity_type(name, triple.predicate, role)
                key = (name, etype)
                if key in seen:
                    continue
                seen.add(key)
                out.append(
                    {
                        "entity_name": name,
                        "entity_type": etype,
                        "mention_count": max(1, int(triple.occurrence_count or 1)),
                    }
                )
    except Exception as e:
        logger.debug("[PR8] 扁平实体派生跳过(knowledge_id=%s): %s", knowledge_id, e)
    return out


# predicate 关键词 → 实体类型启发式 (确定性映射, 不调 LLM)
# 参考 kg_query_service.py input validation 白名单范式 (plan §6)
_PREDICATE_TYPE_HINTS = (
    (("作者", "发表", "隶属", "任职", "指导"), "PERSON"),
    (("机构", "单位", "期刊", "会议", "实验室"), "ORG"),
    (("方法", "采用", "测定", "制备", "工艺"), "METHOD"),
    (("材料", "组成", "成分", "添加"), "MATERIAL"),
    (("设备", "仪器", "装置"), "EQUIPMENT"),
    (("指标", "数值", "效率", "浓度", "粒径", "电位"), "METRIC"),
)


def _infer_entity_type(name: str, predicate: Optional[str], role: str) -> str:
    """确定性实体类型推断 — 0 LLM 调用 (召回侧延迟预算 P95 ≤ 100ms)

    策略: predicate 关键词命中优先 → 兜底 CONCEPT (subject) / OTHER (object)
    """
    pred = (predicate or "").lower()
    for keywords, etype in _PREDICATE_TYPE_HINTS:
        if any(kw in pred for kw in keywords):
            return etype
    return "CONCEPT" if role == "subject" else "OTHER"


# 无下划线别名 — 供 knowledge_service Step 5b 钩子调用 (语义: 公开入口)
add_entity_links = _add_entity_links
