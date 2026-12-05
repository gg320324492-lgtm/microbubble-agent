"""会议处理收割器的**判活/判死纯函数**测试（2026-12-05）

收割器最危险的失败模式不是"漏收一个死 run"，而是**把活任务收掉** ——
那会把正在跑的会议判死（收尾成 error 后 `meeting_auto_recovery` 还会再派发一次，
双重处理、双倍 GPU 成本）。所以判据必须是三态，且"查询失败"必须归到 `unknown`。

本文件覆盖：
* `evaluate_liveness` 的每条分支（含 RETRY 必须是 alive —— 重试的 countdown 期间
  消息在 worker 内存定时器里、**不在 broker 队列 list 中**，只看 broker 会误判）；
* broker 消息的真实形状：**wire 上 body 是 base64 字符串**（2026-12-05 在 scratch 队列上
  真发一条任务再读回原始字节确认过），不是 dict/list；
* `unacked` hash 的 value 形状 `[message._raw, exchange, routing_key]`；
* 阈值与"父 run 终态时卡住阶段行该收成什么"。

纯函数，不连 Redis / DB / Celery。
"""
from __future__ import annotations

import base64
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.services import meeting_run_reaper as reaper

TASK_NAME = "app.services.post_meeting_tasks.post_meeting_process"


# ============================================================================
# evaluate_liveness
# ============================================================================


class TestEvaluateLiveness:
    def test_query_failure_is_unknown_never_dead(self):
        """查询失败必须 unknown —— 宁可漏，不可误。"""
        v = reaper.evaluate_liveness(
            query_ok=False, task_id="t", meta_found=False, meta_status=None,
            in_broker=False, meeting_queued=False,
        )
        assert v == reaper.UNKNOWN

    def test_started_is_unknown_not_alive(self):
        """⛔ STARTED 不能当 alive —— 键只在开工时写一次、永不更新。

        若判 alive，worker 死后那条超时 run **永不收割**（库里那 5 条正是这么来的）。
        """
        assert reaper.evaluate_liveness(
            query_ok=True, task_id="t", meta_found=True, meta_status="STARTED",
            in_broker=False, meeting_queued=False,
        ) == reaper.UNKNOWN

    def test_started_but_still_in_broker_is_alive(self):
        """STARTED 且消息还在 broker 的 unacked 里 ⇒ 它确实还在跑（尚未到重投递时刻）。"""
        assert reaper.evaluate_liveness(
            query_ok=True, task_id="t", meta_found=True, meta_status="STARTED",
            in_broker=True, meeting_queued=False,
        ) == reaper.ALIVE

    def test_retry_is_alive(self):
        """⛔ 重试中不是死任务：countdown 期间消息不在 broker 的队列 list 里。"""
        assert reaper.evaluate_liveness(
            query_ok=True, task_id="t", meta_found=True, meta_status="RETRY",
            in_broker=False, meeting_queued=False,
        ) == reaper.ALIVE

    def test_terminal_states_are_dead(self):
        for st in ("SUCCESS", "FAILURE", "REVOKED"):
            assert reaper.evaluate_liveness(
                query_ok=True, task_id="t", meta_found=True, meta_status=st,
                in_broker=False, meeting_queued=False,
            ) == reaper.DEAD, st

    def test_pending_in_broker_is_alive(self):
        assert reaper.evaluate_liveness(
            query_ok=True, task_id="t", meta_found=False, meta_status=None,
            in_broker=True, meeting_queued=False,
        ) == reaper.ALIVE

    def test_pending_but_meeting_queued_is_alive(self):
        """task_id 对不上也要看会议：重投递后是新 task_id，但同一会议在排队。"""
        assert reaper.evaluate_liveness(
            query_ok=True, task_id="new-t", meta_found=False, meta_status=None,
            in_broker=False, meeting_queued=True,
        ) == reaper.ALIVE

    def test_pending_and_nothing_anywhere_is_dead(self):
        assert reaper.evaluate_liveness(
            query_ok=True, task_id="t", meta_found=False, meta_status=None,
            in_broker=False, meeting_queued=False,
        ) == reaper.DEAD

    def test_terminal_meta_beats_broker(self):
        """终态 meta 优先于 broker：任务已成功/失败 ⇒ 即使消息还挂在 unacked 里也是死的。"""
        for st in ("SUCCESS", "FAILURE", "REVOKED"):
            assert reaper.evaluate_liveness(
                query_ok=True, task_id="t", meta_found=True, meta_status=st,
                in_broker=True, meeting_queued=True,
            ) == reaper.DEAD, st

    def test_unparseable_meta_is_unknown_never_dead(self):
        """结果后端键在但解析不出 status ⇒ unknown（与 broker 解析失败同级）。"""
        assert reaper.evaluate_liveness(
            query_ok=True, task_id="t", meta_found=True, meta_status=None,
            in_broker=False, meeting_queued=False,
        ) == reaper.UNKNOWN


# ============================================================================
# broker 消息形状（2026-12-05 实测）
# ============================================================================


def _wire_message(task_id: str, meeting_id: int, *, task=TASK_NAME, encoding="base64"):
    body_obj = [[meeting_id], {}, {"callbacks": None, "errbacks": None,
                                   "chain": None, "chord": None}]
    if encoding == "base64":
        body = base64.b64encode(json.dumps(body_obj).encode()).decode()
    else:
        body = body_obj
    return {
        "body": body,
        "content-encoding": "utf-8",
        "content-type": "application/json",
        "headers": {"lang": "py", "task": task, "id": task_id, "eta": None},
        "properties": {
            "body_encoding": encoding,
            "delivery_info": {"exchange": "", "routing_key": "meeting-processing"},
        },
    }


class TestWireShapes:
    def test_queue_message_body_is_base64_on_the_wire(self):
        """wire 上的 body 是 base64 字符串（kombu virtual channel 的 encode_body 做的）。"""
        msg = _wire_message("tid-1", 259)
        raw = json.dumps(msg)
        tid, mid = reaper.parse_queue_message(raw)
        assert tid == "tid-1"
        assert mid == 259

    def test_queue_message_with_plain_body(self):
        msg = _wire_message("tid-2", 254, encoding=None)
        tid, mid = reaper.parse_queue_message(json.dumps(msg))
        assert (tid, mid) == ("tid-2", 254)

    def test_unacked_hash_payload_shape(self):
        """`unacked` 的 value 是 `dumps([message._raw, exchange, routing_key])`。"""
        msg = _wire_message("tid-3", 117)
        value = json.dumps([msg, "", "meeting-processing"])
        tid, mid = reaper.parse_unacked_payload(value)
        assert (tid, mid) == ("tid-3", 117)

    def test_unacked_payload_bytes(self):
        msg = _wire_message("tid-4", 118)
        value = json.dumps([msg, "", "q"]).encode()
        assert reaper.parse_unacked_payload(value) == ("tid-4", 118)

    def test_other_tasks_do_not_yield_meeting_id(self):
        """别的任务的 args[0] 不是 meeting_id —— 不能拿来判"会议还有活任务"。"""
        msg = _wire_message("tid-5", 999, task="app.services.reminder_service.process_reminders_task")
        tid, mid = reaper.parse_queue_message(json.dumps(msg))
        assert tid == "tid-5"
        assert mid is None

    def test_garbage_is_tolerated(self):
        assert reaper.parse_queue_message("not json") == (None, None)
        assert reaper.parse_unacked_payload("{}") == (None, None)
        assert reaper.decode_wire_body("!!!not-base64!!!", "base64") is None

    def test_queue_keys_include_priority_suffixes(self):
        keys = reaper.queue_keys(("meeting-processing",))
        assert "meeting-processing" in keys
        assert "meeting-processing\x06\x163" in keys  # kombu Channel.sep + priority step

    def test_meeting_id_from_body(self):
        assert reaper.meeting_id_from_body([[259], {}, {}]) == 259
        assert reaper.meeting_id_from_body([["x"], {}, {}]) is None
        assert reaper.meeting_id_from_body([]) is None


# ============================================================================
# 阈值 / 阶段收尾目标
# ============================================================================


class TestThresholds:
    def test_stale_threshold_is_visibility_timeout(self):
        """阈值必须等于 broker 的 visibility_timeout —— 小于它会把长会议误收。"""
        from app.core.celery import celery_app

        assert reaper.RUN_STALE_SECONDS == celery_app.conf.broker_transport_options["visibility_timeout"]

    def test_should_reap_only_after_threshold(self):
        now = datetime(2026, 12, 5, 12, 0, 0)
        assert not reaper.should_reap_run(started_at=now - timedelta(hours=1), now=now)
        assert not reaper.should_reap_run(
            started_at=now - timedelta(seconds=reaper.RUN_STALE_SECONDS - 1), now=now
        )
        assert reaper.should_reap_run(
            started_at=now - timedelta(seconds=reaper.RUN_STALE_SECONDS), now=now
        )

    def test_orphan_stage_target_follows_parent(self):
        assert reaper.terminal_status_for_orphan_stage("success") == "success"
        assert reaper.terminal_status_for_orphan_stage("warning") == "warning"
        assert reaper.terminal_status_for_orphan_stage("error") == "error"


class TestMeetingLevelLiveness:
    """会议级收割必须与 run 级**同源判活**（2026-12-05）。

    事故形态：`_retry_or_fail` 在重试前把 run 收尾成 error、会议保持 processing，
    countdown 60s 期间消息在 worker 内存定时器里（不在 broker 队列）、下一轮 run 还没建。
    旧实现只看「无 running run + 不在队列」⇒ 把会议翻成 error ⇒
    `meeting_auto_recovery` 随即再派发一次 ⇒ 双流水线同时处理同一场会议。

    `_reap_once` 要真 DB 才能跑，所以这里用**结构守卫**钉住判活在翻状态之前。
    """

    @staticmethod
    def _reap_fn():
        import ast

        src = (Path(__file__).resolve().parent.parent
               / "app/services/meeting_run_reaper.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        return next(
            n for n in ast.walk(tree)
            if isinstance(n, ast.AsyncFunctionDef) and n.name == "_reap_once"
        )

    def test_evaluate_liveness_is_called_before_flipping_meeting_to_error(self):
        import ast

        fn = self._reap_fn()

        def _first_line(pred) -> int:
            return min(n.lineno for n in ast.walk(fn) if pred(n))

        liveness_line = _first_line(
            lambda n: isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
            and n.func.id == "evaluate_liveness"
        )
        flip_line = _first_line(
            lambda n: isinstance(n, ast.Assign)
            and any(
                isinstance(t, ast.Attribute) and t.attr == "status"
                and isinstance(t.value, ast.Name) and t.value.id == "m"
                for t in n.targets
            )
            and isinstance(n.value, ast.Constant) and n.value.value == "error"
        )
        assert liveness_line < flip_line, (
            f"evaluate_liveness(L{liveness_line}) 必须早于 m.status='error'(L{flip_line}) —— "
            "否则重试 countdown 期间的会议会被翻成 error 并被自动恢复重复派发"
        )

    def test_retry_status_keeps_meeting_alive(self):
        """纯函数层：重试中（RETRY）的会议判活必须是 alive。"""
        assert reaper.evaluate_liveness(
            query_ok=True, task_id="t", meta_found=True, meta_status="RETRY",
            in_broker=False, meeting_queued=False,
        ) == reaper.ALIVE

    def test_meeting_with_no_run_at_all_is_dead(self):
        """该会议一条 run 都没有（任务在建 run 之前就死了）⇒ 判死，让自动恢复接手。"""
        assert reaper.evaluate_liveness(
            query_ok=True, task_id=None, meta_found=False, meta_status=None,
            in_broker=False, meeting_queued=False,
        ) == reaper.DEAD


class TestReaperRegistration:
    """类 20.219：定义 @celery_app.task 的模块必须同时进 imports 与 beat_schedule。"""

    def test_module_registered_in_celery(self):
        from app.core.celery import celery_app

        assert "app.services.meeting_run_reaper" in celery_app.conf.imports
        entry = celery_app.conf.beat_schedule["reap-stale-meeting-runs"]
        assert entry["task"] == "app.services.meeting_run_reaper.reap_stale_meeting_runs"
        assert entry["schedule"] > 0

    def test_task_is_registered_by_name(self):
        from app.core.celery import celery_app

        import app.services.meeting_run_reaper  # noqa: F401 — 触发注册

        assert "app.services.meeting_run_reaper.reap_stale_meeting_runs" in celery_app.tasks
