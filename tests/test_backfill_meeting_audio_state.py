"""回填与清理脚本的纯逻辑（2026-12-04）。

两个脚本的副作用（写库 / 删 MinIO 对象）需要真环境，测不了也不该在测试里做；
这里守的是**判定**与**结构**：

* ``plan_fix`` —— 每一行该由所有者的哪个函数来改；没有音频时必须按
  ``upload_status`` 选那个状态自己的写入函数，否则会把 ``failed`` / ``cancelled``
  这些失败信号抹成 ``pending``；
* ``mark_never_uploaded`` 补全后必须写全六个字段（原先只写状态）；
* 两个脚本都**不得**直接给音频六字段赋值 —— 结构守卫
  ``tests/test_meeting_audio.py::TestSingleOwnerAst`` 已扫 ``scripts/``，
  这条用例只是把它显式点名，免得将来有人以为脚本是「例外」。
"""
from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services.meeting_audio import (
    mark_cancelled,
    mark_never_uploaded,
    mark_oneshot_uploaded,
    mark_orphan_cleaned,
)
from scripts.backfill_meeting_audio_state import plan_fix

REPO_ROOT = Path(__file__).resolve().parents[1]
AUDIO_FIELDS = {
    "audio_url", "upload_status", "media_duration_seconds",
    "audio_duration", "last_chunk_index", "total_chunks",
}
SCRIPTS = [
    "scripts/backfill_meeting_audio_state.py",
    "scripts/cleanup_unreferenced_meeting_audio.py",
]


def _m(**kw):
    base = dict(
        audio_url=None, upload_status="pending",
        media_duration_seconds=None, audio_duration=None,
        last_chunk_index=-1, total_chunks=0,
    )
    base.update(kw)
    return SimpleNamespace(**base)


class TestPlanFix:
    @pytest.mark.parametrize(
        "upload_status,expected",
        [
            ("orphan_cleaned", "mark_orphan_cleaned"),
            ("never_uploaded", "mark_never_uploaded"),
            ("cancelled", "mark_cancelled"),
            ("pending", "clear_audio_state"),
        ],
    )
    def test_no_audio_routes_to_the_states_own_writer(self, upload_status, expected):
        assert plan_fix(None, upload_status) == expected

    @pytest.mark.parametrize("upload_status", ["failed", "uploading", "completed", None, "weird"])
    def test_no_audio_with_unknown_semantics_is_not_touched(self, upload_status):
        """不能一律 clear_audio_state —— 那会把失败信号抹成 pending。"""
        assert plan_fix(None, upload_status) is None

    def test_audio_present_is_one_shot(self):
        assert plan_fix("recordings/1/merged.webm", "completed") == "mark_oneshot_uploaded"

    @pytest.mark.parametrize("upload_status", ["failed", "pending", "never_uploaded"])
    def test_audio_present_but_not_completed_is_not_touched(self, upload_status):
        assert plan_fix("recordings/1/merged.webm", upload_status) is None

    def test_every_planned_action_exists_on_the_owner(self):
        from app.services import meeting_audio as owner

        for action in {
            "mark_orphan_cleaned", "mark_never_uploaded", "mark_cancelled",
            "clear_audio_state", "mark_oneshot_uploaded",
        }:
            assert callable(getattr(owner, action)), action


class TestOwnerShapesAreComplete:
    """每个「无音频」状态的写入函数都必须写全六个字段。"""

    @pytest.mark.parametrize(
        "fn,status",
        [
            (mark_never_uploaded, "never_uploaded"),
            (mark_orphan_cleaned, "orphan_cleaned"),
            (mark_cancelled, "cancelled"),
        ],
    )
    def test_no_audio_states_leave_nothing_behind(self, fn, status):
        m = _m(audio_url="recordings/9/merged.webm", upload_status="completed",
               media_duration_seconds=1120, audio_duration=1120,
               last_chunk_index=None, total_chunks=None)
        fn(m)
        assert m.upload_status == status
        assert m.audio_url is None
        assert m.media_duration_seconds is None and m.audio_duration is None
        assert (m.last_chunk_index, m.total_chunks) == (-1, 0)

    def test_one_shot_counters(self):
        m = _m(audio_url="recordings/272/merged.m4a", upload_status="completed",
               last_chunk_index=-1, total_chunks=None)
        mark_oneshot_uploaded(m)
        assert (m.last_chunk_index, m.total_chunks) == (0, 1)


class TestScriptsAreNotSecondWriters:
    @pytest.mark.parametrize("rel", SCRIPTS)
    def test_no_direct_assignment_to_audio_fields(self, rel):
        tree = ast.parse((REPO_ROOT / rel).read_text(encoding="utf-8-sig"))
        offenders = []
        for node in ast.walk(tree):
            targets = []
            if isinstance(node, ast.Assign):
                targets = node.targets
            elif isinstance(node, ast.AnnAssign):
                targets = [node.target]
            for t in targets:
                if isinstance(t, ast.Attribute) and t.attr in AUDIO_FIELDS:
                    offenders.append(f"{rel}:{node.lineno} .{t.attr} = ...")
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "values"):
                offenders += [f"{rel}:{node.lineno} .values({kw.arg}=...)"
                              for kw in node.keywords if kw.arg in AUDIO_FIELDS]
        assert not offenders, "脚本不得直接写音频六字段（只能调所有者函数）:\n" + "\n".join(offenders)
