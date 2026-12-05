"""``knowledge_polling_service`` 契约测试（2026-12-05 重写）。

本模块现在是**薄适配层**：它不再自己实现入库，只按 300s 的节奏调
``rag_auto_ingest_service.run_pending_batch``（唯一管线）。

因此本文件的断言对象变了：

* 原先它断言「polling 自己跑 LLM 并把行标 done」「失败后行回到 pending 重试」——
  这两条正是本次要删掉的旁路（它让 25 条 kb 行永远没有 chunk / 向量）。
* 现在断言：**委托关系**（同一对象，不是复制第二份）、**beat 注册与间隔**、
  **参数钳制**、**返回形状**。

管线本身的行为由 ``tests/unit/test_rag_auto_ingest.py`` 覆盖。
"""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.celery import celery_app
from app.services import knowledge_polling_service as polling
from app.services import rag_auto_ingest_service as rag


@pytest.mark.asyncio
async def test_process_pending_delegates_to_the_single_pipeline():
    """本模块不得再有自己的入库实现 —— 只调 ``run_pending_batch``。"""
    fake_stats = {
        "processed": 2,
        "succeeded": 1,
        "failed": 1,
        "skipped": 0,
        "remaining": 3,
        "quarantined": 4,
    }
    run_mock = AsyncMock(return_value=fake_stats)

    db = MagicMock()
    sleep = AsyncMock()
    with patch.object(polling, "run_pending_batch", run_mock):
        stats = await polling.process_pending_knowledge(db=db, sleep=sleep)

    run_mock.assert_awaited_once()
    assert run_mock.await_args.kwargs["db"] is db
    assert run_mock.await_args.kwargs["sleep"] is sleep
    assert stats == fake_stats


@pytest.mark.asyncio
async def test_limit_is_clamped_to_the_shared_max():
    run_mock = AsyncMock(
        return_value={
            "processed": 0,
            "succeeded": 0,
            "failed": 0,
            "skipped": 0,
            "remaining": 0,
            "quarantined": 0,
        }
    )
    with patch.object(polling, "run_pending_batch", run_mock):
        await polling.process_pending_knowledge(limit=10_000, db=MagicMock())
    assert run_mock.await_args.kwargs["limit"] == polling.MAX_LIMIT


@pytest.mark.asyncio
async def test_zero_limit_still_reports_remaining():
    run_mock = AsyncMock(
        return_value={
            "processed": 0,
            "succeeded": 0,
            "failed": 0,
            "skipped": 0,
            "remaining": 9,
            "quarantined": 0,
        }
    )
    with patch.object(polling, "run_pending_batch", run_mock):
        stats = await polling.process_pending_knowledge(limit=0, db=MagicMock())
    assert run_mock.await_args.kwargs["limit"] == 0
    assert stats["remaining"] == 9


def test_shared_symbols_are_imported_not_copied():
    """常量与谓词必须是同一对象 —— 复制第二份必然漂移（类 20.219）。"""
    assert polling.INGESTABLE_STORAGE_MODE is rag.INGESTABLE_STORAGE_MODE
    assert polling.INGESTABLE_STORAGE_MODE == "kb"
    assert polling._ingestable_rows_clause is rag._ingestable_rows_clause
    assert polling.run_pending_batch is rag.run_pending_batch
    assert polling._bounded_limit is rag._bounded_limit


def test_polling_no_longer_owns_an_llm_implementation():
    """删掉旁路的证据：本模块不再 import llm_analysis_service，也没有 _apply_analysis。"""
    import inspect

    src = inspect.getsource(polling)
    assert "llm_analysis_service" not in src
    assert "_apply_analysis" not in src
    assert "analysis_status =" not in src, "状态只能由 transition() 写"


def test_celery_task_and_beat_are_registered():
    task_name = "app.services.knowledge_polling_service.process_pending_knowledge_task"
    assert task_name in celery_app.tasks
    schedule = celery_app.conf.beat_schedule["process-pending-knowledge"]
    assert schedule["task"] == task_name
    # 节奏保持不变：300s 的入口对新上传的卡片更友好，两条入口共用原子认领
    assert schedule["schedule"] == 300.0


def test_ingestable_clause_filters_out_drive_rows():
    """选行谓词必须同时带 status 与 storage_mode（drive 占位正文绝不进管线）。"""
    from sqlalchemy.dialects import postgresql

    sql = " AND ".join(
        str(c.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
        for c in polling._ingestable_rows_clause()
    )
    assert "analysis_status = 'pending'" in sql
    assert "storage_mode = 'kb'" in sql
