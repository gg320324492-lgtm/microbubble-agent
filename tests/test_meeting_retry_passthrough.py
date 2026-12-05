"""会议后处理任务的重试穿透与失败收尾（2026-12-05）

## 事故形态（worker 日志实证）

`docker logs microbubble-agent-celery-meeting-worker-1` 关键字计数：
`后处理瞬时错误` **0 次**、`重试耗尽` **0 次**、`后处理失败` 10 次
⇒ **瞬时重试这条路从未真正跑过**。

根因两层：
1. `_run()` 里 `raise self.retry(...)` 抛出的 `Retry` 被**任务级** `except Exception`
   接住 ⇒ 推一个 error 进度 + `return {"status": "error"}` ⇒ Celery 记 **SUCCESS**、
   run 永远 `running`、会议永远 `processing`；
2. `except self.MaxRetriesExceededError` 是**死代码** —— celery 5.3.6 的
   `Task.retry(exc=e)` 在次数用尽时 `raise_with_context(exc)` 重抛**原始异常**。

## 本文件守什么

* 结构：任务级 handler 里 `except Retry: raise` **必须先于** `except Exception`；
  且 `except Exception` 分支**不得**再把异常转成 `return {...}`；
* 行为：`_retry_or_fail()` 在次数没用尽时抛 `Retry`（且已把当前 run 收尾成 error）；
  次数用尽时让**原始异常**冒出去；
* 行为：`_fail_run_and_meeting()` 走 owner 收尾 run + 把卡在 started 的阶段行一起收尾；
* 判据：瞬时错误按**类型**判（`TRANSIENT_ERRORS` / `is_transient_error`），
  `ValueError` 刻意不在其中（内容性失败重试不会变好）；
* 2026-12-05 新增两条：
  - **重投递跳过** —— 开工时会议已是终态 ⇒ broker 按 `visibility_timeout` 重投递的
    第二次执行，不建 run、不重跑（否则双倍 GPU + 覆盖已落库产物）；
  - **提交点之后不重试** —— `meeting.status = final_status` 那次 commit 之后失败，
    只把仍开着的 run 收成与会议一致的终态，然后 raise；绝不 `self.retry()`。

全部 mock（假 db / 假 engine / 假 owner），不连 DB / Redis / Celery broker。
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from celery.exceptions import Retry

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.services import post_meeting_tasks as pmt

REPO_ROOT = Path(__file__).resolve().parent.parent


# ============================================================================
# 结构守卫
# ============================================================================


def _task_fn() -> ast.FunctionDef:
    tree = ast.parse((REPO_ROOT / "app/services/post_meeting_tasks.py").read_text(encoding="utf-8"))
    return next(
        n for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef) and n.name == "post_meeting_process"
    )


def _task_level_handlers() -> list[ast.ExceptHandler]:
    """任务函数体**最外层** try 的 except 列表（`_run()` 的调用点那个）。"""
    fn = _task_fn()
    outer = [
        n for n in fn.body
        if isinstance(n, ast.Try)
    ]
    assert len(outer) == 1, f"任务体应只有一个最外层 try，实际 {len(outer)}"
    return outer[0].handlers


def _handler_exception_names(h: ast.ExceptHandler) -> set[str]:
    t = h.type
    if t is None:
        return {"<bare>"}
    if isinstance(t, ast.Name):
        return {t.id}
    if isinstance(t, ast.Tuple):
        return {e.id for e in t.elts if isinstance(e, ast.Name)}
    return set()


class TestRetryPassthroughStructure:
    def test_retry_handler_precedes_generic_exception(self):
        handlers = _task_level_handlers()
        names = [_handler_exception_names(h) for h in handlers]
        assert any("Retry" in n for n in names), (
            "任务级必须有 `except Retry:` —— Retry 是 Exception 的子类，"
            "不先接住就会被 except Exception 吞掉（2026-12-05 之前正是如此）"
        )
        retry_idx = next(i for i, n in enumerate(names) if "Retry" in n)
        generic_idx = next(
            (i for i, n in enumerate(names) if "Exception" in n), None
        )
        if generic_idx is not None:
            assert retry_idx < generic_idx, (
                "`except Retry` 必须排在 `except Exception` **之前**"
            )

    def test_retry_handler_reraises(self):
        handlers = _task_level_handlers()
        h = next(h for h in handlers if "Retry" in _handler_exception_names(h))
        assert any(isinstance(n, ast.Raise) for n in h.body), (
            "`except Retry:` 分支必须 `raise`（让 Celery 的 tracer 看到 RETRY）"
        )

    def test_generic_handler_does_not_return_error_dict(self):
        """旧实现 `return {"status": "error"}` 让 Celery 记 SUCCESS —— 必须改成 raise。"""
        handlers = _task_level_handlers()
        h = next(h for h in handlers if "Exception" in _handler_exception_names(h))
        returns = [n for n in ast.walk(h) if isinstance(n, ast.Return)]
        assert not returns, (
            "任务级 `except Exception` 分支不得 return（会把 FAILURE 伪装成 SUCCESS）；"
            "必须收尾后 raise"
        )
        assert any(isinstance(n, ast.Raise) for n in h.body), (
            "任务级 `except Exception` 分支必须以 raise 结束"
        )

    def test_no_max_retries_exceeded_except(self):
        """`except self.MaxRetriesExceededError` 是死代码（celery 5.3.6 实测）。"""
        src = (REPO_ROOT / "app/services/post_meeting_tasks.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        hits = [
            n.lineno for n in ast.walk(tree)
            if isinstance(n, ast.ExceptHandler)
            and "MaxRetriesExceededError" in ast.dump(n.type or ast.Constant(None))
        ]
        assert not hits, (
            f"post_meeting_tasks.py:{hits} 仍在 except MaxRetriesExceededError —— "
            "`Task.retry(exc=e)` 次数用尽时重抛的是原始异常，这个分支永远不会进"
        )


# ============================================================================
# 行为：_retry_or_fail
# ============================================================================


def _fake_owner():
    owner = MagicMock()
    owner.finish_stage = AsyncMock()
    owner.fail_run = AsyncMock()
    owner.finish_run = AsyncMock()
    return owner


def _fake_session_ctx(owner):
    db = MagicMock()
    db.execute = AsyncMock(return_value=MagicMock())
    db.commit = AsyncMock()

    class _Ctx:
        async def __aenter__(self_inner):
            return db

        async def __aexit__(self_inner, *a):
            return False

    factory = lambda: _Ctx()  # noqa: E731
    engine = MagicMock()
    engine.dispose = AsyncMock()
    return engine, factory, db, owner


def _run_row(statuses=()):
    """假 run 行。`stages` 属性故意**不提供** —— 生产代码必须显式查询阶段行
    （async session 里访问惰性关系会 `MissingGreenlet`），所以测试里给出
    `stages` 反而会掩盖这个约束。"""
    return SimpleNamespace(id=42, meeting_id=259, overall_status="running")


def _stuck_stages_result(statuses=()):
    """模拟 `SELECT ... WHERE status='started'` 的返回。"""
    rows = [SimpleNamespace(status=s, finished_at=None) for s in statuses]
    return MagicMock(scalars=lambda: MagicMock(all=lambda: rows))


@pytest.mark.asyncio
async def test_retry_or_fail_finishes_run_then_raises_retry():
    """次数没用尽：先把当前 run 收尾成 error（会议保持 processing），再抛 Retry。"""
    owner = _fake_owner()
    engine, factory, db, _ = _fake_session_ctx(owner)
    run = _run_row()

    task = MagicMock()
    task.request = SimpleNamespace(retries=0)
    task.retry = MagicMock(side_effect=Retry("scheduled"))

    db.execute = AsyncMock(side_effect=[
        MagicMock(scalar_one_or_none=lambda: run),   # 查 running run
        _stuck_stages_result(["started"]),           # 查卡在 started 的阶段行
    ])

    with patch.object(pm_patch_target(), "create_celery_engine_and_session",
                      return_value=(engine, factory)), \
         patch("app.services.meeting_processing_service.MeetingProcessingService",
               return_value=owner):
        with pytest.raises(Retry):
            await pmt._retry_or_fail(task, 259, ValueError("瞬时"))

    owner.fail_run.assert_awaited_once()
    # 卡在 started 的阶段行被收成 retry（不是 success/error）
    owner.finish_stage.assert_awaited_once()
    kwargs = owner.finish_stage.await_args.kwargs
    assert kwargs["status"] == "retry"
    assert kwargs["retryable"] is True
    # 会议**不能**被改成 error（还有重试在路上，否则 auto_recovery 会再派发一次）
    task.retry.assert_called_once()


@pytest.mark.asyncio
async def test_retry_or_fail_lets_original_exception_out_when_exhausted():
    """次数用尽：`task.retry` 抛原始异常 ⇒ 本函数不捕获，让它冒到永久错误路径。"""
    owner = _fake_owner()
    engine, factory, db, _ = _fake_session_ctx(owner)
    run = _run_row()

    task = MagicMock()
    task.request = SimpleNamespace(retries=3)
    task.retry = MagicMock(side_effect=ValueError("原始异常"))

    db.execute = AsyncMock(side_effect=[
        MagicMock(scalar_one_or_none=lambda: run),
        _stuck_stages_result([]),
    ])

    with patch.object(pm_patch_target(), "create_celery_engine_and_session",
                      return_value=(engine, factory)), \
         patch("app.services.meeting_processing_service.MeetingProcessingService",
               return_value=owner):
        with pytest.raises(ValueError, match="原始异常"):
            await pmt._retry_or_fail(task, 259, ValueError("瞬时"))


def pm_patch_target():
    return pmt


# ============================================================================
# 行为：_fail_run_and_meeting
# ============================================================================


@pytest.mark.asyncio
async def test_fail_run_and_meeting_finishes_orphan_stages_and_meeting():
    owner = _fake_owner()
    engine, factory, db, _ = _fake_session_ctx(owner)
    run = _run_row()
    meeting = SimpleNamespace(id=259, status="processing", error_reason=None)

    db.execute = AsyncMock(side_effect=[
        MagicMock(scalar_one_or_none=lambda: run),
        _stuck_stages_result(["started"]),
        MagicMock(scalar_one_or_none=lambda: meeting),
    ])

    with patch.object(pm_patch_target(), "create_celery_engine_and_session",
                      return_value=(engine, factory)), \
         patch("app.services.meeting_processing_service.MeetingProcessingService",
               return_value=owner):
        await pmt._fail_run_and_meeting(259, RuntimeError("boom"), stage="transcribing", attempt=2)

    owner.fail_run.assert_awaited_once()
    reason = owner.fail_run.await_args.args[1]
    assert "transcribing" in reason and "2" in reason
    owner.finish_stage.assert_awaited_once()  # 卡在 started 的阶段行也收尾了
    assert meeting.status == "error"
    assert "boom" in meeting.error_reason


@pytest.mark.asyncio
async def test_fail_run_and_meeting_tolerates_missing_run():
    """run 不存在（任务在建 run 之前就失败）时只标会议，不炸。"""
    owner = _fake_owner()
    engine, factory, db, _ = _fake_session_ctx(owner)
    meeting = SimpleNamespace(id=259, status="processing", error_reason=None)

    db.execute = AsyncMock(side_effect=[
        MagicMock(scalar_one_or_none=lambda: None),
        MagicMock(scalar_one_or_none=lambda: meeting),
    ])

    with patch.object(pm_patch_target(), "create_celery_engine_and_session",
                      return_value=(engine, factory)), \
         patch("app.services.meeting_processing_service.MeetingProcessingService",
               return_value=owner):
        await pmt._fail_run_and_meeting(259, RuntimeError("boom"), stage="bootstrap", attempt=1)

    owner.fail_run.assert_not_awaited()
    assert meeting.status == "error"


@pytest.mark.asyncio
async def test_cleanup_mark_prevents_double_finishing_the_run():
    """内层已收尾过的异常再冒到任务级时，不再查/收一次 run（避免噪声日志与重复收尾）。"""
    owner = _fake_owner()
    engine, factory, db, _ = _fake_session_ctx(owner)
    meeting = SimpleNamespace(id=259, status="processing", error_reason=None)
    exc = RuntimeError("boom")
    setattr(exc, pmt.CLEANUP_MARK, True)

    db.execute = AsyncMock(side_effect=[
        MagicMock(scalar_one_or_none=lambda: meeting),
    ])

    with patch.object(pm_patch_target(), "create_celery_engine_and_session",
                      return_value=(engine, factory)), \
         patch("app.services.meeting_processing_service.MeetingProcessingService",
               return_value=owner):
        await pmt._fail_run_and_meeting(
            259, exc, stage="pipeline-bootstrap", attempt=1,
            push_progress=False, finish_run=False,
        )

    owner.fail_run.assert_not_awaited()
    assert meeting.status == "error"


class TestTransientClassification:
    def test_transient_errors_are_type_based(self):
        """瞬时判据是异常**类型**，不是文本 —— 文本判据会随消息漂移（类 20.224 同族）。"""
        for exc_type in (IOError, OSError, ConnectionError, TimeoutError):
            assert issubclass(exc_type, pmt.TRANSIENT_ERRORS)
        assert not issubclass(KeyError, pmt.TRANSIENT_ERRORS)
        assert not issubclass(AttributeError, pmt.TRANSIENT_ERRORS)

    def test_value_error_is_not_transient(self):
        """`ValueError` 是本流水线的内容性失败（音频下载失败 / 内容为空），重试不会变好。

        2026-12-05 刻意移出：混进瞬时会把内容失败无限重试成风暴。
        """
        assert not issubclass(ValueError, pmt.TRANSIENT_ERRORS)
        assert pmt.is_transient_error(ValueError("音频文件下载失败")) is False

    def test_real_stack_transient_types_are_covered(self):
        """判据必须覆盖**本栈真实会出现的**瞬时异常（旧实现的 5 个内置类型与它们零交集）。"""
        import asyncpg
        import httpx
        import sqlalchemy.exc as sa_exc
        from minio.error import S3Error
        from redis.exceptions import ConnectionError as RedisConnectionError
        from redis.exceptions import TimeoutError as RedisTimeoutError

        for exc_type in (
            asyncpg.PostgresConnectionError,
            asyncpg.InterfaceError,
            sa_exc.OperationalError,
            httpx.TransportError,
            RedisConnectionError,
            RedisTimeoutError,
            S3Error,
        ):
            assert issubclass(exc_type, pmt.TRANSIENT_ERRORS), exc_type

    def test_programming_and_status_errors_are_not_transient(self):
        """编程错误 / 业务 HTTP 状态码重试无意义，且会把 bug 掩盖成"偶发"。"""
        import httpx
        import sqlalchemy.exc as sa_exc

        for exc_type in (
            sa_exc.ProgrammingError, sa_exc.DataError, sa_exc.IntegrityError,
            httpx.HTTPStatusError,
        ):
            assert not issubclass(exc_type, pmt.TRANSIENT_ERRORS), exc_type

    def test_s3_4xx_is_not_transient_but_5xx_is(self):
        """minio 的 `S3Error` 覆盖 4xx 与 5xx：只有 5xx 值得重试。"""
        from minio.error import S3Error

        def _s3(code):
            return S3Error(code, "msg", "res", "rid", "hostid", None)

        for code in ("NoSuchKey", "NoSuchBucket", "AccessDenied", "InvalidArgument",
                     "InvalidBucketName", "SignatureDoesNotMatch", "MethodNotAllowed"):
            assert pmt.is_transient_error(_s3(code)) is False, code
        for code in ("SlowDown", "InternalError", "ServiceUnavailable"):
            assert pmt.is_transient_error(_s3(code)) is True, code

    def test_every_declared_member_is_recognised(self):
        """`TRANSIENT_ERRORS` 的每个成员都必须真的能被 `is_transient_error` 认出来
        （防"名字对、判据漏"）。"""
        import asyncpg
        import httpx
        import sqlalchemy.exc as sa_exc
        from minio.error import S3Error
        from redis.exceptions import ConnectionError as RedisConnectionError
        from redis.exceptions import TimeoutError as RedisTimeoutError

        def _instance(t):
            # SQLAlchemy 的 DBAPIError 子类要 (statement, params, orig)
            if isinstance(t, type) and issubclass(t, sa_exc.DBAPIError):
                return t("s", "p", Exception("orig"))
            if t is S3Error:
                return S3Error("SlowDown", "msg", "res", "rid", "hostid", None)
            return t("x")

        missing = [
            t.__name__ for t in pmt.TRANSIENT_ERRORS
            if not pmt.is_transient_error(_instance(t))
        ]
        assert not missing, f"声明了却判不出来: {missing}"

    def test_retry_countdown_matches_task_default(self):
        """countdown 与 task 的 default_retry_delay 一致（60s）。"""
        assert pmt.RETRY_COUNTDOWN_SEC == 60
        assert pmt.post_meeting_process.default_retry_delay == 60
        assert pmt.post_meeting_process.max_retries == 3


# ============================================================================
# 重投递跳过 + 提交点之后不重试（2026-12-05）
# ============================================================================


class TestRedeliverySkip:
    def test_terminal_statuses_are_skipped(self):
        assert pmt.is_already_finished("completed") is True
        assert pmt.is_already_finished("completed_with_warnings") is True

    def test_non_terminal_statuses_are_not_skipped(self):
        for status in ("processing", "error", "recording", None, ""):
            assert pmt.is_already_finished(status) is False, status

    def test_skip_guard_runs_before_start_run(self):
        """结构守卫：`is_already_finished` 必须在 `start_run` **之前**判定。

        否则重投递仍会先建一条 running 的 run，再也无人收尾。
        """
        fn = _task_fn()
        run_fn = next(n for n in ast.walk(fn) if isinstance(n, ast.AsyncFunctionDef) and n.name == "_run")

        def _first_line(pred) -> int:
            return min(n.lineno for n in ast.walk(run_fn) if pred(n))

        guard_line = _first_line(
            lambda n: isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
            and n.func.id == "is_already_finished"
        )
        start_line = _first_line(
            lambda n: isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
            and n.func.attr == "start_run"
        )
        assert guard_line < start_line, (
            f"is_already_finished(L{guard_line}) 必须早于 start_run(L{start_line})"
        )


class TestPostCommitNoRetry:
    @staticmethod
    def _inner_handler() -> ast.ExceptHandler:
        """`_run()` 里那个带 `is_transient_error` 的 except。"""
        fn = _task_fn()
        run_fn = next(n for n in ast.walk(fn) if isinstance(n, ast.AsyncFunctionDef) and n.name == "_run")
        for node in ast.walk(run_fn):
            if not isinstance(node, ast.ExceptHandler):
                continue
            calls = [
                c for c in ast.walk(node)
                if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)
                and c.func.id == "is_transient_error"
            ]
            if calls:
                return node
        raise AssertionError("找不到调用 is_transient_error 的 except 分支")

    def test_committed_check_precedes_transient_branch(self):
        """结构守卫：`committed` 分支必须排在 `is_transient_error(e)` 之前。

        顺序反了 = 提交点之后的一次 Redis 抖动会让**已完成的会议**整条流水线重跑一遍，
        并覆盖已落库的转录/纪要。
        """
        handler = self._inner_handler()

        def _stmt_index(pred) -> int:
            for i, stmt in enumerate(handler.body):
                if any(pred(n) for n in ast.walk(stmt)):
                    return i
            return len(handler.body)

        committed_idx = _stmt_index(
            lambda n: isinstance(n, ast.Name) and n.id == "committed"
        )
        transient_idx = _stmt_index(
            lambda n: isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
            and n.func.id == "is_transient_error"
        )
        assert committed_idx < transient_idx, (
            f"`committed` 分支(idx={committed_idx}) 必须早于 is_transient_error(idx={transient_idx})"
        )

    def test_committed_branch_never_calls_retry(self):
        """`committed` 分支里不得出现 `_retry_or_fail` / `self.retry`。"""
        handler = self._inner_handler()
        for stmt in handler.body:
            names = {
                n.func.id for n in ast.walk(stmt)
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
            } | {
                n.func.attr for n in ast.walk(stmt)
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
            }
            if "committed" in {n.id for n in ast.walk(stmt) if isinstance(n, ast.Name)}:
                assert "_retry_or_fail" not in names, "提交点之后不得重试整条流水线"
                assert "retry" not in names

    def test_committed_is_set_only_after_commit(self):
        """结构守卫：`committed = True` 必须出现在 `meeting.status = final_status` 之后。"""
        run_fn = next(
            n for n in ast.walk(_task_fn())
            if isinstance(n, ast.AsyncFunctionDef) and n.name == "_run"
        )
        # 找「把 final_status 赋给 meeting.status」的那一行
        status_line = min(
            n.lineno for n in ast.walk(run_fn)
            if isinstance(n, ast.Assign)
            and isinstance(n.value, ast.Name) and n.value.id == "final_status"
            and any(
                isinstance(t, ast.Attribute) and t.attr == "status"
                and isinstance(t.value, ast.Name) and t.value.id == "meeting"
                for t in n.targets
            )
        )
        committed_lines = [
            n.lineno for n in ast.walk(run_fn)
            if isinstance(n, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "committed" for t in n.targets)
            and isinstance(n.value, ast.Constant) and n.value.value is True
        ]
        assert committed_lines, "找不到 `committed = True`"
        assert min(committed_lines) > status_line, (
            f"committed=True(L{min(committed_lines)}) 必须晚于 meeting.status=final_status(L{status_line})"
        )

    def test_task_level_handler_does_not_touch_finished_meeting(self):
        """结构守卫：任务级 `except Exception` 必须先判 `POST_COMMIT_MARK` 并 raise。"""
        handler = next(
            h for h in _task_level_handlers() if "Exception" in _handler_exception_names(h)
        )
        guard_idx = next(
            (
                i for i, stmt in enumerate(handler.body)
                if "POST_COMMIT_MARK" in ast.dump(stmt)
            ),
            None,
        )
        fail_idx = next(
            (
                i for i, stmt in enumerate(handler.body)
                if any(
                    isinstance(c, ast.Call) and isinstance(c.func, ast.Name)
                    and c.func.id == "_fail_run_and_meeting"
                    for c in ast.walk(stmt)
                )
            ),
            None,
        )
        assert guard_idx is not None, "任务级 handler 必须检查 POST_COMMIT_MARK"
        assert fail_idx is not None
        assert guard_idx < fail_idx, "POST_COMMIT_MARK 判定必须早于 _fail_run_and_meeting"

    @pytest.mark.asyncio
    async def test_close_run_after_commit_matches_meeting_status(self):
        """会议已完成时把仍开着的 run 收成 success（不是 error）—— 两者必须一致。"""
        owner = _fake_owner()
        engine, factory, db, _ = _fake_session_ctx(owner)
        run = _run_row()
        db.execute = AsyncMock(side_effect=[MagicMock(scalar_one_or_none=lambda: run)])

        with patch.object(pm_patch_target(), "create_celery_engine_and_session",
                          return_value=(engine, factory)), \
             patch("app.services.meeting_processing_service.MeetingProcessingService",
                   return_value=owner):
            closed = await pmt._close_run_after_commit(
                259, final_status="completed", warning_count=1,
                error_summary=None, exc=ConnectionError("redis down"),
            )

        assert closed is True
        owner.finish_run.assert_awaited_once()
        owner.fail_run.assert_not_awaited()
        assert owner.finish_run.await_args.kwargs["overall_status"] == "success"

    @pytest.mark.asyncio
    async def test_close_run_after_commit_uses_fail_run_for_error_status(self):
        owner = _fake_owner()
        engine, factory, db, _ = _fake_session_ctx(owner)
        run = _run_row()
        db.execute = AsyncMock(side_effect=[MagicMock(scalar_one_or_none=lambda: run)])

        with patch.object(pm_patch_target(), "create_celery_engine_and_session",
                          return_value=(engine, factory)), \
             patch("app.services.meeting_processing_service.MeetingProcessingService",
                   return_value=owner):
            await pmt._close_run_after_commit(
                259, final_status="error", warning_count=0,
                error_summary="analysis failed", exc=ConnectionError("redis down"),
            )

        owner.fail_run.assert_awaited_once()
        owner.finish_run.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_close_run_after_commit_is_best_effort(self):
        """收尾本身失败（DB 抖）也不能掩盖原始异常 —— 只记日志、返回 False。"""
        engine = MagicMock()
        engine.dispose = AsyncMock()

        def _boom_factory():
            raise ConnectionError("db down")

        with patch.object(pm_patch_target(), "create_celery_engine_and_session",
                          return_value=(engine, _boom_factory)):
            closed = await pmt._close_run_after_commit(
                259, final_status="completed", warning_count=0,
                error_summary=None, exc=ConnectionError("redis down"),
            )
        assert closed is False
