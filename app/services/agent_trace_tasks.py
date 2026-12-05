"""AgentTrace Celery 任务 — 异步写入 agent_traces 表

设计：
- TraceCollector 在 chat() 完成后调用 persist_trace_task.delay(dict)
- Celery worker 独立 NullPool 引擎（不绑定主 app 事件循环）
- 写入失败 max_retries=2 自动重试
- 全部失败时降级到 logger（trace 数据不阻塞 chat）

# W87-H-1 增量 (派工 v6 §5 反馈类 20.28):
- task_id 由 Celery signal 自动设 (app/core/celery.py)
- log.Filter 自动从 contextvars 取 task_id
"""

import json
import logging
from typing import Any

from celery.exceptions import Retry

from app.core.celery import celery_app

logger = logging.getLogger("microbubble.agent_trace")


@celery_app.task(
    name="app.services.agent_trace_tasks.persist_trace_task",
    bind=True,
    max_retries=2,
    default_retry_delay=10,
)
def persist_trace_task(self, trace_dict: dict):
    """Celery 任务：把 trace dict 写入 agent_traces 表"""
    import asyncio
    from app.core.celery_db import create_celery_engine_and_session
    from app.models.agent_trace import AgentTrace

    # 2026-06-14 Stage 5 收尾：防御性检查（之前收到 None 报 'NoneType' has no attribute 'get'）
    logger.info(
        f"persist_trace_task 收到: type={type(trace_dict).__name__}, "
        f"preview={str(trace_dict)[:200] if trace_dict else 'None'}"
    )
    if not isinstance(trace_dict, dict):
        logger.error(
            f"persist_trace_task: trace_dict 不是 dict! type={type(trace_dict).__name__}, "
            f"放弃投递"
        )
        return None

    async def _write():
        engine, Session = create_celery_engine_and_session()
        try:
            async with Session() as db:
                _u = trace_dict.get("usage") or {}  # 2026-06-14 修复：usage 可能为 None
                trace = AgentTrace(
                    user_id=trace_dict.get("user_id", 0),
                    session_id=trace_dict.get("session_id", ""),
                    message=trace_dict.get("message", "")[:1000],
                    tool_calls=trace_dict.get("tool_calls", []),
                    rich_blocks=trace_dict.get("rich_blocks", []),
                    brief=trace_dict.get("brief"),
                    detail=trace_dict.get("detail"),
                    input_tokens=_u.get("input_tokens"),
                    output_tokens=_u.get("output_tokens"),
                    total_tokens=_u.get("total_tokens"),
                    total_duration_ms=trace_dict.get("total_duration_ms"),
                    error=trace_dict.get("error"),
                    # 2026-06-14 Stage 3 加 7 列
                    status=trace_dict.get("status", "completed"),
                    intent_category=trace_dict.get("intent_category"),
                    intent_confidence=trace_dict.get("intent_confidence"),
                    tool_rounds_used=trace_dict.get("tool_rounds_used", 0),
                    compression_applied_count=trace_dict.get("compression_applied_count", 0),
                    critique_score=trace_dict.get("critique_score"),
                    retry_count=trace_dict.get("retry_count", 0),
                )
                db.add(trace)
                await db.commit()
                return trace.id
        finally:
            await engine.dispose()

    try:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            trace_id = loop.run_until_complete(_write())
            logger.info(f"AgentTrace #{trace_id} 写入成功")
            return trace_id
        finally:
            loop.close()
    except Retry:
        # 2026-12-05 修复: Retry 是 Exception 的子类, 旧实现把它交给内层
        # `except Exception` ⇒ 重试**从未发生过**(Celery 记 SUCCESS)。
        # 必须先接住并原样抛出, 让 tracer 看到 RETRY。
        raise
    except Exception as e:
        logger.warning(f"AgentTrace 写入失败: {e}")
        try:
            raise self.retry(exc=e, countdown=10)
        except Retry:
            raise
        except Exception as final:
            # 次数用尽: celery 5.3.6 的 Task.retry(exc=e) 用 raise_with_context
            # 重抛**原始异常**(不是 MaxRetriesExceededError) ⇒ 这里接到的就是原始异常。
            # trace 是旁路可观测数据, 不阻塞 chat ⇒ 降级到 log, 但**不再伪装成成功**。
            logger.error(f"AgentTrace 最终写入失败（已降级 log）: {final}")
            return None
