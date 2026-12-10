"""检索层查询/索引优化回归（2026-12-10 底层审计收口）。

覆盖四件事：

1. 知识图谱 BFS 批量化：同数据下 SQL 条数从「每节点 2 条」降到「每层 2 条」，
   且节点/边集合语义与旧实现一致（快照式断言 6 条 SQL / 4 节点 / 5 条边）。
2. 跨会话搜索：列表与总数同一条窗口查询取回（只 execute 一次），total 语义不变。
3. BM25 冷启动：`prepare_for_build` 的纯 CPU 预处理可在线程外跑、
   `add_precomputed` 不覆盖增量写入侧的新版本、单飞锁只构建一次。
4. 迁移 163 的结构守卫：revision id ≤ 32（CI 的 VARCHAR(32)）、串在 162 之后、
   建的是 title/content trgm（保持 ILIKE 语义），且走 autocommit_block 建 CONCURRENTLY。

这些用例全部纯逻辑（假 session / 内存索引），不连数据库。
"""
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services.knowledge_graph_service import KnowledgeGraphService
from app.services.chat_history_service import search_sessions
from app.services.bm25_incremental import BM25IncrementalIndex
from app.services import hybrid_retriever


class _FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows


class _SequenceSession:
    """按预设顺序返回结果，并记录 execute 调用次数（模拟 SQL 计数）。"""

    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = 0

    async def execute(self, stmt):
        self.calls += 1
        if not self._responses:
            raise AssertionError(f"unexpected execute #{self.calls}: {stmt}")
        return _FakeResult(self._responses.pop(0))


def _node(nid, title="节点", category=None):
    return SimpleNamespace(id=nid, title=title, category=category)


def _rel(source, target, relation_type="related", score=0.5):
    return SimpleNamespace(
        source_id=source, target_id=target,
        relation_type=relation_type, score=score,
    )


class TestKnowledgeGraphBatching:
    @pytest.mark.asyncio
    async def test_bfs_sql_count_is_per_level_not_per_node(self):
        """中心=1、depth=2：旧实现 8 条 SQL，新实现 6 条（每层 payload + 关系）。"""
        db = _SequenceSession([
            [_node(1, "中心", None)],                       # L0 payload
            [_rel(1, 2), _rel(1, 3)],                        # L0 出边
            [_node(2, "二"), _node(3, "三")],                # L1 payload
            [_rel(2, 4), _rel(3, 4)],                        # L1 出边
            [_node(4, "四")],                                # L2 payload
            [_rel(4, 5)],                                    # L2 出边（5 在 depth 3，不入 nodes）
        ])
        svc = KnowledgeGraphService(db)
        graph = await svc.get_knowledge_graph(center_id=1, depth=2, limit=50)

        assert db.calls == 6, f"期望每层 2 条共 6 条 SQL，实测 {db.calls}"
        nodes_by_id = {n["id"]: n for n in graph["nodes"]}
        assert set(nodes_by_id) == {1, 2, 3, 4}
        # 边保持 BFS 顺序；4->5 仍被记录（与旧实现一致）
        assert [(e["source"], e["target"]) for e in graph["edges"]] == [
            (1, 2), (1, 3), (2, 4), (3, 4), (4, 5),
        ]
        assert nodes_by_id[1]["title"] == "中心"
        assert nodes_by_id[1]["category"] == "未分类"

    @pytest.mark.asyncio
    async def test_global_graph_two_queries(self):
        """全局图谱：旧实现 1 + 2×行数条 SQL；新实现固定 2 条。"""
        db = _SequenceSession([
            [_rel(1, 2)],
            [_node(1, "甲"), _node(2, "乙")],
        ])
        svc = KnowledgeGraphService(db)
        graph = await svc.get_knowledge_graph(center_id=None, depth=2, limit=50)

        assert db.calls == 2, f"期望 2 条 SQL，实测 {db.calls}"
        assert {n["id"] for n in graph["nodes"]} == {1, 2}
        assert [(e["source"], e["target"]) for e in graph["edges"]] == [(1, 2)]

    @pytest.mark.asyncio
    async def test_node_limit_semantics_unchanged(self):
        """limit=2：只保留中心 + 一个目标节点，但中心节点的出边全部保留。"""
        db = _SequenceSession([
            [_node(1, "中心")],
            [_rel(1, 2), _rel(1, 3)],
            [_node(2, "二"), _node(3, "三")],   # 本层 payload 一次取回（3 因 limit 不入 nodes）
            [],                                  # 节点 2 的出边（旧实现同样会查）
        ])
        svc = KnowledgeGraphService(db)
        graph = await svc.get_knowledge_graph(center_id=1, depth=2, limit=2)

        assert {n["id"] for n in graph["nodes"]} == {1, 2}
        assert len(graph["edges"]) == 2


class TestKnowledgeGraphRelated:
    @pytest.mark.asyncio
    async def test_get_related_returns_same_shape_from_column_select(self):
        """get_related 改为列裁剪后，返回字段与原实体版一致。"""
        row = SimpleNamespace(
            knowledge_id=2, knowledge_title="关联条目", knowledge_category="分类",
            knowledge_summary="摘要", relation_type="related", score=0.9,
            reason="测试理由",
        )

        class _DB:
            async def execute(self, stmt):
                return _FakeResult([row])

        svc = KnowledgeGraphService(_DB())
        out = await svc.get_related(1, limit=10)
        assert out == [{
            "id": 2, "title": "关联条目", "category": "分类", "summary": "摘要",
            "relation_type": "related", "score": 0.9, "reason": "测试理由",
        }]


class _ChatSearchSession:
    def __init__(self, rows):
        self._rows = rows
        self.calls = 0
        self.last_sql = ""

    async def execute(self, stmt):
        self.calls += 1
        self.last_sql = str(stmt)
        return _FakeResult(self._rows)


class TestChatSearchSingleQuery:
    @pytest.mark.asyncio
    async def test_list_and_total_come_from_one_window_query(self):
        msg = SimpleNamespace(
            id=10, role="user", content="zeta 电位测试内容", created_at=None,
        )
        session = SimpleNamespace(id="s1", title="会话一")
        db = _ChatSearchSession([(msg, session, 7)])

        items, total = await search_sessions(db, user_id=1, query="zeta", page_size=10)

        assert db.calls == 1, "列表 + COUNT 应合并为一条窗口查询"
        assert "OVER" in db.last_sql.upper(), "总数必须由窗口函数给出"
        assert total == 7
        assert len(items) == 1 and items[0]["session_id"] == "s1"
        assert "zeta" in items[0]["snippet"]

    @pytest.mark.asyncio
    async def test_empty_result_total_is_zero(self):
        db = _ChatSearchSession([])
        items, total = await search_sessions(db, user_id=1, query="nohit", page_size=10)
        assert (items, total) == ([], 0)
        assert db.calls == 1


class TestBM25ColdBuildHelpers:
    def test_prepare_for_build_matches_add_statistics(self):
        idx = BM25IncrementalIndex()
        doc = {"id": 1, "title": "微纳米气泡", "content": "微纳米气泡在污水处理中的应用"}
        doc_len, tf_map = idx.prepare_for_build(doc)
        assert doc_len == sum(tf_map.values())
        assert doc_len > 0
        # prepare + add_precomputed 与 add 的统计一致
        idx.add_precomputed(doc, doc_len, tf_map)
        assert idx.total_docs == 1
        assert idx._doc_lens[1] == doc_len

    def test_add_precomputed_does_not_overwrite_newer_incremental_doc(self):
        idx = BM25IncrementalIndex()
        idx.add({"id": 1, "title": "新版本", "content": "增量写入的新内容"})
        doc_len, tf_map = idx.prepare_for_build(
            {"id": 1, "title": "旧快照", "content": "冷启动快照的旧内容"}
        )
        idx.add_precomputed({"id": 1, "title": "旧快照", "content": "冷启动快照的旧内容"},
                            doc_len, tf_map)
        assert idx.total_docs == 1
        assert idx._docs[1]["title"] == "新版本"

    @pytest.mark.asyncio
    async def test_single_flight_build_runs_once(self):
        idx = BM25IncrementalIndex()
        calls = []

        async def refresh(i):
            calls.append(1)
            await __import__("asyncio").sleep(0.05)
            i.add({"id": 1, "title": "t", "content": "c"})

        results = await __import__("asyncio").gather(
            hybrid_retriever._ensure_bm25_index_built(idx, refresh),
            hybrid_retriever._ensure_bm25_index_built(idx, refresh),
        )
        assert results == [True, True]
        assert len(calls) == 1, f"并发冷启动应只构建一次，实测 {len(calls)} 次"


class TestMigration163Structure:
    MIG = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "163_retrieval_trgm_indexes.py"

    def _text(self):
        return self.MIG.read_text(encoding="utf-8")

    def test_revision_id_fits_ci_varchar32(self):
        text = self._text()
        revision = re.search(r'revision = "([^"]+)"', text).group(1)
        # 类 20.227 ③：CI 的 alembic_version.version_num 是 VARCHAR(32)
        assert len(revision) <= 32, f"revision id 超长: {revision} ({len(revision)})"
        assert revision == "163_retrieval_trgm_indexes"
        assert 'down_revision = "162_thumb_pending_drive_only"' in text

    def test_indexes_preserve_ilike_semantics(self):
        text = self._text()
        # 列表 keyword 过滤的谓词是 title/content ILIKE ⇒ 索引必须建在这两列上，
        # 不能用 search_text（token 化后子串语义不同，实测 248 vs 114 命中）
        assert "gin (title gin_trgm_ops)" in text
        assert "gin (content gin_trgm_ops)" in text
        assert "ix_chat_messages_content_trgm" in text
        # 089 声明但本库缺失的两个索引也幂等补回
        assert "ix_knowledge_search_text_trgm" in text
        assert "ix_knowledge_content_tsvector" in text

    def test_concurrently_uses_autocommit_block(self):
        text = self._text()
        # 089 的 DO 块写法在 PG 16 实测报
        # "CREATE INDEX CONCURRENTLY cannot be executed from a function"
        assert "autocommit_block()" in text
        assert "CONCURRENTLY" in text
        assert "IF NOT EXISTS" in text