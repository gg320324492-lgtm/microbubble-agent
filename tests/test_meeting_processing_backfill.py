"""历史归一脚本 + alembic 160 迁移的纯函数测试（2026-12-05）

被测对象：
* `scripts/backfill_meeting_processing_runs.py::plan_normalization` / `validate_after`
* `alembic/versions/160_meeting_proc_status_checks.py` 的词汇表常量

判据（全部来自 2026-12-05 的只读实测）：
* 15 行 `completed` → `success`（早于 2026-11-09 映射修复的残留）
* 1 行 `cancelled`（run 127）→ `error`
* 5 行超时 `running`（60/117/118/122/123）→ `error`，**只有**存在同 task_id 的更晚成功 run 时才处置
* 2 个卡住的 `quality` 阶段行（330/331）→ `success`，终点取父 run 的 finished_at
* 会议 255 的指针 84 → 106

⚠️ 计划必须**幂等**：对已归一的数据再跑一次返回空计划。
⚠️ 迁移的 revision id 必须 ≤ 32 字符（CI 是 VARCHAR(32)，类 20.227 ③）。
"""
from __future__ import annotations

import importlib.util
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))


def _load_script():
    path = REPO_ROOT / "scripts" / "backfill_meeting_processing_runs.py"
    spec = importlib.util.spec_from_file_location("backfill_mpr", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


bf = _load_script()

T0 = datetime(2026, 9, 15, 14, 19, 3)


def _run(id, meeting_id, status, *, task_id=None, started=T0, finished=T0 + timedelta(hours=1)):
    return bf.RunSnapshot(
        id=id, meeting_id=meeting_id, task_id=task_id,
        overall_status=status, started_at=started, finished_at=finished,
    )


def _stage(id, run_id, status, *, stage="quality", started=T0, finished=None):
    return bf.StageSnapshot(
        id=id, run_id=run_id, stage=stage, status=status,
        started_at=started, finished_at=finished,
    )


def _ptr(meeting_id, pointer, max_id):
    return bf.PointerSnapshot(
        meeting_id=meeting_id, last_processing_run_id=pointer, max_run_id=max_id,
    )


class TestPlanNormalization:
    def test_completed_becomes_success(self):
        plan = bf.plan_normalization([_run(54, 250, "completed")], [], [])
        assert [(r[0], r[1]) for r in plan.run_status] == [(54, "success")]

    def test_cancelled_becomes_error(self):
        plan = bf.plan_normalization(
            [_run(127, 259, "cancelled", finished=T0)], [], []
        )
        assert [(r[0], r[1]) for r in plan.run_status] == [(127, "error")]

    def test_running_without_successor_is_left_alone(self):
        """没有同 task_id 的更晚成功 run ⇒ 可能真的还在跑 ⇒ 不处置（留给收割器判活）。"""
        plan = bf.plan_normalization(
            [_run(500, 999, "running", task_id="t-x", finished=None)], [], []
        )
        assert plan.run_status == []

    def test_running_with_successor_is_reaped_with_evidence(self):
        runs = [
            _run(117, 259, "running", task_id="t-1", started=T0, finished=None),
            _run(129, 259, "success", task_id="t-1", started=T0 + timedelta(hours=6),
                 finished=T0 + timedelta(hours=7)),
        ]
        plan = bf.plan_normalization(runs, [], [])
        entry = next(r for r in plan.run_status if r[0] == 117)
        assert entry[1] == "error"
        assert entry[3]["superseded_by_run_id"] == 129
        assert entry[3]["task_id"] == "t-1"

    def test_successor_must_be_later(self):
        """同 task_id 但**更早**的 run 不能当"后继"（否则会把活 run 判死）。"""
        runs = [
            _run(129, 259, "success", task_id="t-1", started=T0),
            _run(117, 259, "running", task_id="t-1", started=T0 + timedelta(hours=1), finished=None),
        ]
        plan = bf.plan_normalization(runs, [], [])
        assert plan.run_status == []

    def test_orphan_started_stage_follows_parent_success(self):
        runs = [_run(90, 273, "success")]
        stages = [_stage(330, 90, "started")]
        plan = bf.plan_normalization(runs, stages, [])
        assert plan.stage_finish == [(330, "success", runs[0].finished_at)]

    def test_started_stage_under_running_parent_is_untouched(self):
        runs = [_run(90, 273, "running", finished=None)]
        plan = bf.plan_normalization(runs, [_stage(330, 90, "started")], [])
        assert plan.stage_finish == []

    def test_stage_target_uses_post_normalization_parent_status(self):
        """父 run 是 `completed`（归一前）⇒ 阶段行必须按**归一后**的 success 收，不是 error。

        2026-12-05 修（审核 #8）：旧实现读原值，`completed` 落进 else 被收成 error，
        而同一次写入里父 run 刚被改成 success ⇒ 两行终态互相矛盾。
        """
        runs = [_run(54, 250, "completed")]
        stages = [_stage(700, 54, "started")]
        plan = bf.plan_normalization(runs, stages, [])
        assert [(r[0], r[1]) for r in plan.run_status] == [(54, "success")]
        assert plan.stage_finish == [(700, "success", runs[0].finished_at)]

    def test_stage_under_reaped_running_parent_is_finished(self):
        """父 run 本轮就要被收成 error（有同 task_id 后继）⇒ 阶段行不能被跳过。"""
        runs = [
            _run(117, 259, "running", task_id="t-1", started=T0, finished=None),
            _run(129, 259, "success", task_id="t-1", started=T0 + timedelta(hours=6),
                 finished=T0 + timedelta(hours=7)),
        ]
        stages = [_stage(701, 117, "started")]
        plan = bf.plan_normalization(runs, stages, [])
        assert [(r[0], r[1]) for r in plan.run_status] == [(117, "error")]
        assert plan.stage_finish == [(701, "error", T0)]  # 父 run 无 finished_at ⇒ 退化为 started_at

    def test_stage_without_parent_is_left_alone(self):
        """父 run 不存在（库里没有这个外键）⇒ 不动。"""
        plan = bf.plan_normalization([], [_stage(702, 9999, "started")], [])
        assert plan.stage_finish == []

    def test_pointer_mismatch_is_fixed(self):
        plan = bf.plan_normalization([], [], [_ptr(255, 84, 106)])
        assert plan.pointer_fix == [(255, 106)]

    def test_matching_pointer_is_left_alone(self):
        assert bf.plan_normalization([], [], [_ptr(255, 106, 106)]).pointer_fix == []

    def test_plan_is_idempotent(self):
        """对已归一的数据再跑一次 ⇒ 空计划。"""
        normalized = [
            _run(54, 250, "success"),
            _run(127, 259, "error", finished=T0),
            _run(117, 259, "error", task_id="t-1"),
        ]
        stages = [_stage(330, 54, "success", finished=T0 + timedelta(hours=1))]
        pointers = [_ptr(255, 106, 106)]
        plan = bf.plan_normalization(normalized, stages, pointers)
        assert plan.empty

    def test_orphans_are_reported_not_planned(self):
        plan = bf.plan_normalization([], [], [], orphan_run_ids=[11, 12])
        assert plan.orphan_runs == [11, 12]
        assert plan.run_status == []


class TestValidateAfter:
    def test_clean_snapshot_passes(self):
        runs = [_run(1, 1, "success"), _run(2, 1, "running", finished=None)]
        stages = [_stage(1, 1, "success", finished=T0)]
        assert bf.validate_after(runs, stages, [_ptr(1, 2, 2)]) == []

    def test_out_of_vocabulary_detected(self):
        problems = bf.validate_after([_run(1, 1, "completed")], [], [])
        assert any("词汇表外" in p for p in problems)

    def test_running_with_finished_at_detected(self):
        problems = bf.validate_after([_run(1, 1, "running", finished=T0)], [], [])
        assert any("running ⇔ finished_at" in p for p in problems)

    def test_terminal_without_finished_at_detected(self):
        problems = bf.validate_after([_run(1, 1, "success", finished=None)], [], [])
        assert any("running ⇔ finished_at" in p for p in problems)

    def test_started_stage_with_finished_at_detected(self):
        problems = bf.validate_after([], [_stage(1, 1, "started", finished=T0)], [])
        assert any("started ⇔ finished_at" in p for p in problems)

    def test_pointer_mismatch_detected(self):
        problems = bf.validate_after([], [], [_ptr(255, 84, 106)])
        assert any("指针" in p for p in problems)


class TestSummarizeOpen:
    """写后「还开着几行」必须如实给数字 —— 旧版 `main()` 打印的是硬编码的 0（审核 #9）。"""

    def test_reports_actual_open_rows(self):
        runs = [_run(1, 1, "success"), _run(2, 1, "running", finished=None)]
        stages = [_stage(10, 2, "started"), _stage(11, 1, "success", finished=T0)]
        open_rows = bf.summarize_open(runs, stages)
        assert open_rows == {"running_runs": [2], "started_stages": [10]}

    def test_reports_zero_when_truly_clean(self):
        runs = [_run(1, 1, "success")]
        stages = [_stage(10, 1, "success", finished=T0)]
        assert bf.summarize_open(runs, stages) == {"running_runs": [], "started_stages": []}

    def test_open_rows_are_not_validation_problems(self):
        """一条 running 且 finished_at 为 NULL 的行**合法**（可能真的还在跑）
        ⇒ `validate_after` 不得把它算成违规（否则脚本会永远 FAILURE）。"""
        runs = [_run(2, 1, "running", finished=None)]
        stages = [_stage(10, 2, "started")]
        assert bf.validate_after(runs, stages, []) == []
        assert bf.summarize_open(runs, stages)["running_runs"] == [2]

    def test_format_never_claims_zero_when_open(self):
        text = bf._format_open({"running_runs": [60, 117], "started_stages": []})
        assert "2 条" in text
        assert "60" in text and "117" in text

    def test_main_does_not_hardcode_zero_open_counts(self):
        """结构守卫：`main()` 里不得再出现「running 未收尾 0」这类写死的数字。"""
        import ast

        src = (REPO_ROOT / "scripts" / "backfill_meeting_processing_runs.py").read_text(
            encoding="utf-8"
        )
        tree = ast.parse(src)
        main_fn = next(
            n for n in ast.walk(tree)
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == "main"
        )
        for node in ast.walk(main_fn):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                assert "未收尾 0" not in node.value, (
                    f"L{node.lineno} 仍在打印写死的『未收尾 0』——"
                    "数量必须来自 summarize_open()"
                )
        calls = {
            c.func.id for c in ast.walk(main_fn)
            if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)
        }
        assert "summarize_open" in calls, "main() 必须调用 summarize_open() 取真实数量"


class TestBackupNames:
    def test_backup_names_carry_date(self):
        for name in (bf.BACKUP_RUNS, bf.BACKUP_STAGES, bf.BACKUP_MEETINGS):
            assert bf.BACKFILL_DATE in name

    def test_backup_creation_happens_before_mutation(self):
        """结构守卫：`_apply` 必须在 `_create_backups` **之后**调用。

        否则 autoflush 会把改后的行刷进备份表 —— 这是"备份了但备份的是改后值"的经典坑。
        """
        import ast

        src = (REPO_ROOT / "scripts" / "backfill_meeting_processing_runs.py").read_text(
            encoding="utf-8"
        )
        tree = ast.parse(src)
        # ⚠️ `async def main()` 是 AsyncFunctionDef，不是 FunctionDef
        fn = next(
            n for n in ast.walk(tree)
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == "main"
        )
        calls = []
        for node in ast.walk(fn):
            if not isinstance(node, ast.Call):
                continue
            name = None
            if isinstance(node.func, ast.Name):
                name = node.func.id          # `await _create_backups(db)`
            elif isinstance(node.func, ast.Attribute):
                name = node.func.attr
            if name in {"_create_backups", "_apply"}:
                calls.append((node.lineno, name))
        calls.sort()
        names = [c[1] for c in calls]
        assert "_create_backups" in names and "_apply" in names
        assert names.index("_create_backups") < names.index("_apply")


class TestAlembicMigration:
    def _load(self):
        path = REPO_ROOT / "alembic" / "versions" / "160_meeting_proc_status_checks.py"
        spec = importlib.util.spec_from_file_location("mig160", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_revision_id_fits_ci_column(self):
        mod = self._load()
        assert len(mod.revision) <= 32, (
            f"revision id {mod.revision!r} 长 {len(mod.revision)} > 32 —— "
            "CI 的 alembic_version.version_num 是 VARCHAR(32)（类 20.227 ③）"
        )

    def test_down_revision_chains_to_159(self):
        mod = self._load()
        assert mod.down_revision == "159_drop_meeting_proc_status"

    def test_vocabulary_matches_owner(self):
        from app.services.meeting_processing_service import RUN_STATUSES, STAGE_STATUSES

        mod = self._load()
        assert tuple(mod.RUN_STATUSES) == RUN_STATUSES
        assert tuple(mod.STAGE_STATUSES) == STAGE_STATUSES

    def test_stage_vocabulary_includes_warning(self):
        """`warning` 是库里真实存在的合法值（会议 273 的 generating_analysis）。

        旧注释漏了它；若照旧注释建约束，那条合法行会被判成脏数据。
        """
        mod = self._load()
        assert "warning" in mod.STAGE_STATUSES
