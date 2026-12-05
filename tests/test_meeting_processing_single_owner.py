"""run/stage 生命周期**单一所有者**结构守卫（2026-12-05）

背景：重写前有四个写入方各写子集 ——
`meeting_processing_service`（owner）、`meeting_reprocessing_service`（自己造 stage 行、
自己写 status/finished_at/latency_ms、自己写 run.overall_status/finished_at、
自己写 meeting.last_processing_run_id）、`post_meeting_tasks` 失败路径（裸写 run 三字段）、
`scripts/reeval_meeting_quality.py`（裸写 run.metrics）。
只要"多个写入者各自写子集"这个结构还在，字段就必然漂移（类 20.220）。

本文件守三件事：
1. `app/` + `scripts/` 里除 owner 外，**任何**模块都不得给这些字段赋值；
2. owner 自己必须真的写全（否则守卫是空的）；
3. 词汇表只有一个来源，且 `post_meeting_tasks` 仍能导出 `MEETING_TO_RUN_STATUS`
   （既有调用方与测试依赖这个 import 路径）。

纯 AST，不连 DB / Redis / Celery。
"""
from __future__ import annotations

import ast
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

OWNER = "app/services/meeting_processing_service.py"

# 只有 owner 能写的字段。
# ⚠️ 只列**专属**字段名：`status` / `started_at` / `metrics` 这类通用名在别的模型上
# 也合法（`recall_observability` 的 `trace.latency_ms` 就是无关的同名字段），
# 把它们列进来会制造大量假阳性（类 20.225：判据必须匹配用法，不能匹配提及）。
# 通用名由"不得直接构造 MeetingProcessingRun/Stage"这条一起守住 —— 见下面两个测试。
RUN_FIELDS = {
    "overall_status", "warning_count", "error_summary",
}
# ⚠️ `latency_ms` **不在这里**：`recall_observability` 的 `trace.latency_ms` 是完全无关的
# 同名字段，列进来会制造假阳性（类 20.225）。run/stage 上的 `latency_ms` 由
# "不得直接构造 MeetingProcessingRun/Stage" + owner 自检两条一起守住。
STAGE_FIELDS = {
    "retryable", "error_class", "error_code", "error_message",
}
MEETING_FIELDS = {"last_processing_run_id"}

ALL_OWNED = RUN_FIELDS | STAGE_FIELDS | MEETING_FIELDS

# 允许出现的**非所有者**模块（只读引用不算写；这里列的是"可以写"的例外，目前为空）
ALLOWED_WRITERS: set[str] = set()


def _repo_root() -> Path:
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "app" / "services" / "meeting_processing_service.py").exists():
            return parent
    container = Path("/app")
    if (container / "app" / "services" / "meeting_processing_service.py").exists():
        return container
    return here.parent.parent


def _py_files(root: Path):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [
            d for d in dirnames
            if d not in {"__pycache__", ".git", "node_modules", "dist", ".claude"}
        ]
        for fn in filenames:
            if fn.endswith(".py"):
                yield Path(dirpath) / fn


def _target_attrs(node: ast.AST) -> list[str]:
    targets = []
    if isinstance(node, ast.Assign):
        targets = node.targets
    elif isinstance(node, ast.AnnAssign):
        targets = [node.target]
    elif isinstance(node, ast.AugAssign):
        targets = [node.target]
    out = []
    for t in targets:
        if isinstance(t, ast.Attribute):
            out.append(t.attr)
    return out


def _is_model_ctor(node: ast.AST) -> str | None:
    """`MeetingProcessingRun(...)` / `MeetingProcessingStage(...)` 这类构造。"""
    if not isinstance(node, ast.Call):
        return None
    func = node.func
    name = None
    if isinstance(func, ast.Name):
        name = func.id
    elif isinstance(func, ast.Attribute):
        name = func.attr
    if name in {"MeetingProcessingRun", "MeetingProcessingStage"}:
        return name
    return None


class TestSingleOwnerAst:
    def test_only_owner_module_writes_run_and_stage_state(self):
        root = _repo_root()
        offenders: list[str] = []
        for path in _py_files(root / "app"):
            rel = path.relative_to(root).as_posix()
            if rel == OWNER or rel in ALLOWED_WRITERS:
                continue
            try:
                tree = ast.parse(path.read_text(encoding="utf-8-sig"))
            except SyntaxError as e:  # pragma: no cover
                offenders.append(f"{rel}: 解析失败 {e}")
                continue
            for node in ast.walk(tree):
                for attr in _target_attrs(node):
                    if attr in ALL_OWNED:
                        offenders.append(f"{rel}:{node.lineno} .{attr} = ...")
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                    if node.func.attr == "values":
                        for kw in node.keywords:
                            if kw.arg in ALL_OWNED:
                                offenders.append(f"{rel}:{node.lineno} .values({kw.arg}=...)")
                ctor = _is_model_ctor(node)
                if ctor:
                    offenders.append(f"{rel}:{node.lineno} 直接构造 {ctor}(...)")

        assert not offenders, (
            "run/stage 状态字段被非所有者写入（唯一所有者是 "
            f"{OWNER}）:\n" + "\n".join(offenders)
        )

    def test_scripts_do_not_write_run_or_stage_state(self):
        root = _repo_root()
        offenders: list[str] = []
        for path in _py_files(root / "scripts"):
            rel = path.relative_to(root).as_posix()
            try:
                tree = ast.parse(path.read_text(encoding="utf-8-sig"))
            except SyntaxError:  # pragma: no cover
                continue
            for node in ast.walk(tree):
                for attr in _target_attrs(node):
                    if attr in ALL_OWNED:
                        offenders.append(f"{rel}:{node.lineno} .{attr} = ...")
                ctor = _is_model_ctor(node)
                if ctor:
                    offenders.append(f"{rel}:{node.lineno} 直接构造 {ctor}(...)")
        assert not offenders, "脚本不得写 run/stage 状态字段:\n" + "\n".join(offenders)

    def test_owner_module_still_owns_every_field(self):
        """守卫的反面：owner 必须真的写全（否则上面两条是空的）。"""
        tree = ast.parse((_repo_root() / OWNER).read_text(encoding="utf-8-sig"))
        written = set()
        for node in ast.walk(tree):
            for attr in _target_attrs(node):
                written.add(attr)
            # 构造时传的 kwargs 也算（`started_at=` 走的是构造函数，不是属性赋值）
            if _is_model_ctor(node):
                for kw in node.keywords:
                    if kw.arg:
                        written.add(kw.arg)
        missing = {
            "overall_status", "started_at", "finished_at", "warning_count",
            "error_summary", "metrics", "status", "latency_ms", "retryable",
            "error_class", "error_code", "error_message",
        } - written
        assert not missing, f"owner 必须真的写这些字段，缺失: {sorted(missing)}"

    def test_generic_fields_reach_run_and_stage_only_through_owner(self):
        """`status` / `started_at` / `finished_at` / `metrics` 是通用名，但**落到 run/stage 行上**
        只能经 owner。

        判据 = 模块 import 了 run/stage 模型 **且** 赋值目标是名为 run/stage 的变量。
        ⚠️ 不能只按"import 了模型"筛：`meeting_reprocessing_service` / `post_meeting_tasks` /
        `meeting_run_reaper` 都会写 `meeting.status`（会议生命周期，另一个字段），
        按 import 筛会把它们全判成越权（类 20.225：判据要匹配用法）。
        """
        root = _repo_root()
        offenders: list[str] = []
        for base in ("app", "scripts"):
            for path in _py_files(root / base):
                rel = path.relative_to(root).as_posix()
                if rel == OWNER:
                    continue
                text = path.read_text(encoding="utf-8-sig")
                if "MeetingProcessingRun" not in text and "MeetingProcessingStage" not in text:
                    continue
                tree = ast.parse(text)
                for node in ast.walk(tree):
                    targets = []
                    if isinstance(node, ast.Assign):
                        targets = node.targets
                    elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
                        targets = [node.target]
                    for t in targets:
                        if not isinstance(t, ast.Attribute):
                            continue
                        if t.attr not in {"status", "started_at", "finished_at", "metrics"}:
                            continue
                        base_name = t.value.id if isinstance(t.value, ast.Name) else None
                        if base_name and (
                            "run" in base_name.lower() or "stage" in base_name.lower()
                        ):
                            offenders.append(f"{rel}:{node.lineno} {base_name}.{t.attr} = ...")
        assert not offenders, (
            "导入 run/stage 模型的模块直接写它们的通用状态字段；必须走 owner:\n"
            + "\n".join(offenders)
        )

    def test_last_processing_run_id_written_only_via_owner(self):
        root = _repo_root()
        for path in list(_py_files(root / "app")) + list(_py_files(root / "scripts")):
            rel = path.relative_to(root).as_posix()
            if rel == OWNER:
                continue
            text = path.read_text(encoding="utf-8-sig")
            if "last_processing_run_id" not in text:
                continue
            tree = ast.parse(text)
            for node in ast.walk(tree):
                assert "last_processing_run_id" not in _target_attrs(node), (
                    f"{rel}:{getattr(node, 'lineno', '?')} 直接给 last_processing_run_id 赋值；"
                    "必须走 MeetingProcessingService.attach_to_meeting"
                )


class TestVocabularySingleSource:
    def test_owner_exposes_vocabulary(self):
        from app.services.meeting_processing_service import (
            RUN_STATUSES,
            STAGE_STATUSES,
        )

        assert RUN_STATUSES == ("running", "success", "warning", "error")
        # warning 是库里真实存在的合法值（会议 273 的 generating_analysis）
        assert STAGE_STATUSES == (
            "started", "success", "warning", "error", "retry", "skipped",
        )

    def test_post_meeting_tasks_reexports_mapping(self):
        """既有调用方 `from app.services.post_meeting_tasks import MEETING_TO_RUN_STATUS` 不能断。"""
        from app.services import meeting_processing_service as mps
        from app.services.post_meeting_tasks import MEETING_TO_RUN_STATUS

        assert MEETING_TO_RUN_STATUS is mps.MEETING_TO_RUN_STATUS

    def test_validate_rejects_out_of_vocabulary(self):
        from app.services.meeting_processing_service import (
            validate_run_status,
            validate_stage_status,
        )

        with pytest.raises(ValueError):
            validate_run_status("completed")
        with pytest.raises(ValueError):
            validate_run_status("completed_with_warnings")
        with pytest.raises(ValueError):
            validate_stage_status("done")
        assert validate_run_status("warning") == "warning"
        assert validate_stage_status("warning") == "warning"
