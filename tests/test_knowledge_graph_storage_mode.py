"""知识图谱必须按 ``storage_mode`` 排除 drive 行（2026-12-05）。

## 为什么

drive 行的 ``content`` 是 ``[drive upload] <文件名>`` 占位串。历史上
``knowledge_polling_service`` 不按 ``storage_mode`` 过滤，于是 LLM 拿这段占位串
生成了 summary / category / tags / key_concepts（实测 278 条垃圾）。

``KnowledgeGraphService`` 又**不按 ``storage_mode`` 过滤**，把这些字段用于：

* ``build_relations_for`` —— 相似度 + LLM 判关系 ⇒ 垃圾进 ``knowledge_relations``
  （实测 7564/21218 条关系至少一端是 drive 行）
* ``get_dynamic_categories`` / ``get_tag_cloud`` —— 文件名冒充学科分类与标签

本文件锁三条：

1. 源行是 drive ⇒ 直接返回，一条关系都不建；
2. 候选目标行只取 ``storage_mode='kb'``（SQL 里必须带这个谓词）；
3. 分类聚合与标签云只统计 kb。
"""
import ast
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.knowledge_graph_service import KnowledgeGraphService

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC = REPO_ROOT / "app/services/knowledge_graph_service.py"


def _knowledge(kid=1, storage_mode="kb", **kw):
    d = dict(
        id=kid,
        title=f"t{kid}",
        content="正文",
        summary="摘要",
        category="论文",
        tags=["a"],
        key_concepts=["b"],
        storage_mode=storage_mode,
        embedding_mm=None,
        embedding=None,
    )
    d.update(kw)
    return SimpleNamespace(**d)


def _db(*results):
    db = MagicMock()
    db.execute = AsyncMock(side_effect=list(results))
    db.commit = AsyncMock()
    return db


def _result(rows):
    r = MagicMock()
    r.scalar_one_or_none.return_value = rows[0] if rows else None
    r.scalars.return_value.all.return_value = rows
    r.all.return_value = rows
    return r


@pytest.mark.asyncio
async def test_drive_source_row_builds_no_relations():
    drive = _knowledge(1, storage_mode="drive")
    db = _db(_result([drive]))

    svc = KnowledgeGraphService(db)
    svc._calc_similarity = AsyncMock(return_value=0.9)
    svc._classify_relations_llm = AsyncMock(return_value=[])
    svc._bulk_create_relations = AsyncMock()

    await svc.build_relations_for(1)

    # 只查了源行，没查候选（第二句 execute 不该发生）
    assert db.execute.await_count == 1
    svc._bulk_create_relations.assert_not_awaited()


@pytest.mark.asyncio
async def test_targets_query_filters_to_kb():
    source = _knowledge(1)
    db = _db(_result([source]), _result([]))

    svc = KnowledgeGraphService(db)
    await svc.build_relations_for(1)

    target_stmt = db.execute.await_args_list[1].args[0]
    sql = str(target_stmt.compile(compile_kwargs={"literal_binds": True}))
    assert "storage_mode = 'kb'" in sql, f"候选目标未过滤 drive 行: {sql}"


def test_tag_cloud_sql_filters_to_kb():
    tree = ast.parse(SRC.read_text(encoding="utf-8"))
    func = next(
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.AsyncFunctionDef) and n.name == "get_tag_cloud"
    )
    text_calls = [
        n
        for n in ast.walk(func)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Name)
        and n.func.id == "text"
    ]
    assert text_calls, "get_tag_cloud 应使用 raw SQL"
    sql = text_calls[0].args[0].value
    assert "storage_mode = 'kb'" in sql, f"标签云未过滤 drive 行: {sql}"


def test_dynamic_categories_filters_to_kb():
    tree = ast.parse(SRC.read_text(encoding="utf-8"))
    func = next(
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.AsyncFunctionDef) and n.name == "get_dynamic_categories"
    )
    src = ast.unparse(func)
    assert "storage_mode" in src and "'kb'" in src, (
        "分类聚合未过滤 drive 行 —— 文件名会冒充学科分类"
    )
