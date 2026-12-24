"""缩略图状态所有者 + 服务层契约 + 任务层 + 回填脚本（2026-12-05）

## 守什么

`thumbnail_status` / `thumbnail_path` / `thumbnail_generated_at` 三个字段此前
**没有形状不变量**（`ready` 可以没有 path、`failed` 可以带着 path），且
`failed` 混了「不支持的类型」与「真失败」两种语义。生成链路自 2026-07-12 起
因 NameError 从未成功过 ⇒ 库里 `ready` **0 行**、MinIO `thumbnails/` **0 个对象**，
所以这些不变量从没被任何一行真实数据检验过。

本文件守四层：

1. **所有者**（`thumbnail_state`）：词汇表 + 形状不变量 + 单一写入者（AST 守卫）；
2. **服务层**（`thumbnail_service`）：不吞异常、上传后回读、视频不整文件入内存、
   内部消费方不用公网 URL；
3. **任务层**（`thumbnail_tasks`）：失败必须显式 `self.retry()`（直接 raise 不会
   重试 —— 容器内实测）、不支持标 `skipped`、源对象缺失不重试；
4. **回填脚本**：只动 drive 行、只调所有者、判据是「该不该有缩略图」而不是当前值。

全部纯 mock / 纯函数，**不连 DB / MinIO / Redis / broker**。
"""
from __future__ import annotations

import ast
import importlib.util
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

_OWNER = "app/services/thumbnail_state.py"
_THUMB_FIELDS = {"thumbnail_status", "thumbnail_path", "thumbnail_generated_at"}

from app.services import thumbnail_state as ts  # noqa: E402


# ============================================================================
# 1. 所有者：词汇表与形状不变量
# ============================================================================


class _K:
    """假的 Knowledge 行（只带三个字段）。"""

    def __init__(self):
        self.thumbnail_status = "pending"
        self.thumbnail_path = None
        self.thumbnail_generated_at = None


class TestOwnerInvariants:
    def test_vocabulary(self):
        assert ts.THUMBNAIL_STATUSES == ("pending", "ready", "failed", "skipped")
        assert ts.THUMBNAIL_FIELDS == (
            "thumbnail_status", "thumbnail_path", "thumbnail_generated_at",
        )

    def test_mark_ready_sets_all_three(self):
        k = _K()
        ts.mark_ready(k, "thumbnails/7.jpg")
        assert k.thumbnail_status == "ready"
        assert k.thumbnail_path == "thumbnails/7.jpg"
        assert isinstance(k.thumbnail_generated_at, datetime)

    def test_mark_ready_accepts_injected_timestamp_for_backfill(self):
        k = _K()
        when = datetime(2026, 9, 1, 12, 0, 0)
        ts.mark_ready(k, "thumbnails/7.jpg", generated_at=when)
        assert k.thumbnail_generated_at == when, "回填必须能用真实生成时刻，不是'今天'"

    @pytest.mark.parametrize("fn", [ts.mark_failed, ts.mark_skipped, ts.reset_to_pending])
    def test_non_ready_states_clear_path_and_timestamp(self, fn):
        k = _K()
        k.thumbnail_path = "thumbnails/7.jpg"
        k.thumbnail_generated_at = datetime(2026, 9, 1)
        fn(k)
        assert k.thumbnail_path is None, "非 ready 状态不得留 path（失败不许留半张图）"
        assert k.thumbnail_generated_at is None

    def test_ready_without_path_is_rejected(self):
        k = _K()
        with pytest.raises(ValueError, match="thumbnail_path"):
            ts._apply(k, "ready", None, datetime(2026, 9, 1))

    def test_ready_without_timestamp_is_rejected(self):
        k = _K()
        with pytest.raises(ValueError, match="thumbnail_generated_at"):
            ts._apply(k, "ready", "thumbnails/7.jpg", None)

    @pytest.mark.parametrize("status", ["pending", "failed", "skipped"])
    def test_non_ready_with_artifact_is_rejected(self, status):
        k = _K()
        with pytest.raises(ValueError, match="不得带"):
            ts._apply(k, status, "thumbnails/7.jpg", None)

    def test_unknown_status_is_rejected(self):
        k = _K()
        with pytest.raises(ValueError, match="词汇表外"):
            ts._apply(k, "processing", None, None)


# ============================================================================
# 1b. 单一所有者 AST 守卫
# ============================================================================


def _py_files(root: Path):
    for base in ("app", "scripts"):
        for path in sorted((root / base).rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            yield path


class TestSingleOwnerAst:
    def test_only_owner_module_writes_thumbnail_fields(self):
        """`app/` + `scripts/` 里除 thumbnail_state 外，**任何**模块都不得给三个字段赋值。

        报结论时必须报分母（类 20.264 ②），否则「0 违规」可能只是探针漏了。
        """
        offenders = []
        scanned = 0
        for path in _py_files(REPO_ROOT):
            rel = path.relative_to(REPO_ROOT).as_posix()
            if rel == _OWNER:
                continue
            scanned += 1
            try:
                tree = ast.parse(path.read_text(encoding="utf-8-sig"))
            except SyntaxError as e:
                offenders.append(f"{rel}: 解析失败 {e}")
                continue
            for node in ast.walk(tree):
                targets = []
                if isinstance(node, ast.Assign):
                    targets = node.targets
                elif isinstance(node, ast.AnnAssign):
                    targets = [node.target]
                for t in targets:
                    if isinstance(t, ast.Attribute) and t.attr in _THUMB_FIELDS:
                        offenders.append(f"{rel}:{node.lineno} .{t.attr} = ...")
                if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                        and node.func.attr == "values"):
                    for kw in node.keywords:
                        if kw.arg in _THUMB_FIELDS:
                            offenders.append(f"{rel}:{node.lineno} .values({kw.arg}=...)")
        assert scanned > 300, f"探针只扫了 {scanned} 个文件 —— 分母不对，结论不可信"
        assert not offenders, "缩略图状态字段被非所有者写入:\n" + "\n".join(offenders)

    def test_owner_still_owns_all_three_fields(self):
        src = (REPO_ROOT / _OWNER).read_text(encoding="utf-8")
        tree = ast.parse(src)
        assigned = {
            t.attr
            for node in ast.walk(tree)
            if isinstance(node, (ast.Assign, ast.AnnAssign))
            for t in (node.targets if isinstance(node, ast.Assign) else [node.target])
            if isinstance(t, ast.Attribute) and t.attr in _THUMB_FIELDS
        }
        assert assigned == _THUMB_FIELDS, (
            f"所有者必须写全部三个字段（否则守卫的豁免会变成漏洞），实际 {assigned}"
        )


# ============================================================================
# 2. 服务层契约
# ============================================================================


def _svc():
    from app.services import thumbnail_service as svc

    return svc


class TestServiceContract:
    def test_unsupported_type_returns_none_not_error(self):
        """不支持的类型返回 None（不是失败，不抛）。"""
        import asyncio

        svc = _svc()
        assert asyncio.run(svc.generate_thumbnail(1, "x.pptx", "deck.pptx")) is None
        assert asyncio.run(svc.generate_thumbnail(1, "x.zip", "a.zip")) is None

    def test_source_missing_raises_dedicated_type(self):
        """源对象不存在 → 抛 `ThumbnailSourceMissing`（调用方据此不重试）。"""
        import asyncio

        svc = _svc()
        fs = MagicMock()
        fs.object_exists = AsyncMock(return_value=False)
        with patch.object(svc, "file_service", fs):
            with pytest.raises(svc.ThumbnailSourceMissing):
                asyncio.run(svc.generate_thumbnail(1, "drive/1/a.png", "a.png"))

    def test_download_failure_is_not_swallowed(self):
        """下载失败必须抛（旧实现 `except Exception: return None` 把一切压成 None）。"""
        import asyncio

        svc = _svc()
        fs = MagicMock()
        fs.object_exists = AsyncMock(return_value=True)
        fs.download_file = AsyncMock(side_effect=ConnectionError("minio down"))
        with patch.object(svc, "file_service", fs):
            with pytest.raises(svc.ThumbnailError) as ei:
                asyncio.run(svc.generate_thumbnail(1, "drive/1/a.png", "a.png"))
        assert "ConnectionError" in str(ei.value), "必须保留原始异常类型名，便于判断能否重试"

    def test_render_failure_raises(self):
        """渲染拿不到图（旧实现返回 None）现在必须抛，否则调用方会标 ready。"""
        import asyncio

        svc = _svc()
        fs = MagicMock()
        fs.object_exists = AsyncMock(return_value=True)
        fs.download_file = AsyncMock(return_value=b"not-an-image")
        with patch.object(svc, "file_service", fs), \
             patch.object(svc, "_generate_pil_image", return_value=None):
            with pytest.raises(svc.ThumbnailError, match="渲染失败"):
                asyncio.run(svc.generate_thumbnail(1, "drive/1/a.png", "a.png"))

    def test_upload_is_read_back(self):
        """上传后必须回读；回读不到就抛（类 20.265：副作用必须验）。"""
        import asyncio

        svc = _svc()
        calls = {"n": 0}

        async def _exists(_):
            calls["n"] += 1
            return calls["n"] == 1  # 源对象在，缩略图对象不在

        fs = MagicMock()
        fs.object_exists = AsyncMock(side_effect=_exists)
        fs.download_file = AsyncMock(return_value=b"png-bytes")
        fs.upload_to_path = AsyncMock()
        with patch.object(svc, "file_service", fs), \
             patch.object(svc, "_generate_pil_image", return_value=object()), \
             patch.object(svc, "_encode_jpeg", return_value=b"jpeg"):
            with pytest.raises(svc.ThumbnailError, match="回读不到"):
                asyncio.run(svc.generate_thumbnail(1, "drive/1/a.png", "a.png"))
        fs.upload_to_path.assert_awaited_once()

    def test_oversized_image_is_rejected_not_silently_skipped(self):
        import asyncio

        svc = _svc()
        fs = MagicMock()
        fs.object_exists = AsyncMock(return_value=True)
        fs.download_file = AsyncMock(return_value=b"x" * 16)
        with patch.object(svc, "file_service", fs), \
             patch.object(svc, "MAX_INMEMORY_BYTES", 8):
            with pytest.raises(svc.ThumbnailError, match="超过整文件入内存上限"):
                asyncio.run(svc.generate_thumbnail(1, "drive/1/a.png", "a.png"))

    def test_video_never_reads_whole_object_into_memory(self):
        """视频走 ffmpeg + 预签名 URL；**不得**调 `download_file`（4–6GB 会 OOM）。"""
        import asyncio

        svc = _svc()
        fs = MagicMock()
        fs.object_exists = AsyncMock(return_value=True)
        fs.download_file = AsyncMock(side_effect=AssertionError("视频不得整文件读入内存"))
        fs.upload_to_path = AsyncMock()
        client = MagicMock()
        client.presigned_get_object.return_value = "http://minio:9000/b/o?X-Amz-Signature=x"
        fs.client = client
        fs.bucket = "microbubble"
        with patch.object(svc, "file_service", fs), \
             patch.object(svc, "_render_video_frame", return_value=b"jpeg") as render:
            out = asyncio.run(svc.generate_thumbnail(9, "drive/9/v.mp4", "v.mp4"))
        assert out == "thumbnails/9.jpg"
        render.assert_called_once_with("drive/9/v.mp4")
        fs.download_file.assert_not_awaited()

    def test_video_frame_uses_internal_presigned_url_not_public(self):
        """ffmpeg 的输入必须是**内部** endpoint 签的 URL，不是 `get_url()` 的公网地址。"""
        svc = _svc()
        fs = MagicMock()
        client = MagicMock()
        client.presigned_get_object.return_value = "http://minio:9000/b/o?X-Amz-Signature=x"
        fs.client = client
        fs.bucket = "microbubble"
        fs.get_url = MagicMock(side_effect=AssertionError("不得用 get_url()（会绕外网）"))
        with patch.object(svc, "file_service", fs), \
             patch.object(svc.subprocess, "run", side_effect=svc.subprocess.TimeoutExpired("ffmpeg", 1)):
            with pytest.raises(svc.ThumbnailError, match="超时"):
                svc._render_video_frame("drive/9/v.mp4")
        client.presigned_get_object.assert_called_once()
        fs.get_url.assert_not_called()

    def test_object_key_has_single_source(self):
        svc = _svc()
        assert svc.thumb_object_name(42) == "thumbnails/42.jpg"
        src = (REPO_ROOT / "app/services/drive_object_gc.py").read_text(encoding="utf-8")
        assert 'f"{THUMB_BUCKET_PREFIX}/' not in src, (
            "回收层不得自己拼缩略图键 —— 必须调 thumb_object_name()"
        )
        assert "thumb_object_name" in src

    def test_no_module_level_exception_swallowing_in_generate(self):
        """`generate_thumbnail` 里不得出现 `except Exception: return None` 这类吞法。"""
        src = (REPO_ROOT / "app/services/thumbnail_service.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        fn = next(
            n for n in ast.walk(tree)
            if isinstance(n, ast.AsyncFunctionDef) and n.name == "generate_thumbnail"
        )
        for h in ast.walk(fn):
            if not isinstance(h, ast.ExceptHandler):
                continue
            is_bare_or_broad = h.type is None or (
                isinstance(h.type, ast.Name) and h.type.id in ("Exception", "BaseException")
            )
            if not is_bare_or_broad:
                continue
            returns_none = any(
                isinstance(n, ast.Return) and isinstance(n.value, ast.Constant) and n.value.value is None
                for n in ast.walk(h)
            )
            assert not returns_none, (
                f"thumbnail_service.py:{h.lineno} 宽 except 里 return None —— "
                "副作用类函数不许把失败压成「什么都没发生」（类 20.265）"
            )


# ============================================================================
# 3. 任务层
# ============================================================================


def _tasks():
    from app.services import thumbnail_tasks as t

    return t


class _FakeSessionCtx:
    def __init__(self, db):
        self._db = db

    async def __aenter__(self):
        return self._db

    async def __aexit__(self, *a):
        return False


def _fake_db(row):
    db = MagicMock()
    db.commit = AsyncMock()
    res = MagicMock()
    res.scalar_one_or_none.return_value = row
    db.execute = AsyncMock(return_value=res)
    return db


def _row(**kw):
    base = dict(id=7, storage_mode="drive", deleted_at=None, file_path="drive/7/a.png",
                file_name="a.png", thumbnail_status="pending",
                thumbnail_path=None, thumbnail_generated_at=None)
    base.update(kw)
    return SimpleNamespace(**base)


class TestTaskLayer:
    """任务体用 `generate_thumbnail_task.run(id)` 直接调用 ⇒ `self` 是**真实** Celery task。

    所以要拦 `self.retry` 必须 `patch.object(task, "retry", ...)`（实例属性覆盖），
    给一个 MagicMock 当 self 是无效的 —— `retry` 会落到真实实现上
    （直接调用模式下它重抛原始异常，看起来像「没重试」）。
    """

    @staticmethod
    def _patched(t, row, gen, retry):
        engine = MagicMock()
        engine.dispose = AsyncMock()
        db = _fake_db(row)
        return (
            patch.object(t, "_create_session_factory", return_value=(engine, lambda: _FakeSessionCtx(db))),
            patch.object(t, "generate_thumbnail", gen),
            patch.object(t.generate_thumbnail_task, "retry", retry),
        )

    def test_failure_calls_self_retry_explicitly(self):
        """失败必须显式 `self.retry()` —— 直接 raise **不会**重试（容器内实测）。"""
        t = _tasks()
        row = _row()
        retry = MagicMock(side_effect=RuntimeError("retry-scheduled"))
        gen = AsyncMock(side_effect=RuntimeError("boom"))
        p1, p2, p3 = self._patched(t, row, gen, retry)
        with p1, p2, p3:
            with pytest.raises(RuntimeError, match="retry-scheduled"):
                t.generate_thumbnail_task.run(row.id)
        retry.assert_called_once()
        assert row.thumbnail_status == "failed", "失败时状态不许停在 pending（状态不许说谎）"

    def test_unsupported_type_marked_skipped_without_retry(self):
        t = _tasks()
        row = _row(file_name="deck.pptx", file_path="drive/7/deck.pptx")
        retry = MagicMock(side_effect=AssertionError("不支持的类型不得重试"))
        gen = AsyncMock(side_effect=AssertionError("不支持的类型不得进入生成"))
        p1, p2, p3 = self._patched(t, row, gen, retry)
        with p1, p2, p3:
            t.generate_thumbnail_task.run(row.id)
        assert row.thumbnail_status == "skipped"
        gen.assert_not_awaited()
        retry.assert_not_called()

    def test_source_missing_is_failed_without_retry(self):
        t = _tasks()
        from app.services.thumbnail_service import ThumbnailSourceMissing

        row = _row()
        retry = MagicMock(side_effect=AssertionError("源对象缺失不得重试"))
        gen = AsyncMock(side_effect=ThumbnailSourceMissing("gone"))
        p1, p2, p3 = self._patched(t, row, gen, retry)
        with p1, p2, p3:
            t.generate_thumbnail_task.run(row.id)
        assert row.thumbnail_status == "failed"
        retry.assert_not_called()

    def test_success_marks_ready_with_path(self):
        t = _tasks()
        row = _row()
        retry = MagicMock(side_effect=AssertionError("成功不得重试"))
        gen = AsyncMock(return_value="thumbnails/7.jpg")
        p1, p2, p3 = self._patched(t, row, gen, retry)
        with p1, p2, p3:
            t.generate_thumbnail_task.run(row.id)
        assert row.thumbnail_status == "ready"
        assert row.thumbnail_path == "thumbnails/7.jpg"
        assert isinstance(row.thumbnail_generated_at, datetime)
        retry.assert_not_called()

    def test_retry_handler_precedes_generic_exception(self):
        """任务级 `except Retry: raise` 必须排在 `except Exception` 之前（类 20.270）。"""
        t = _tasks()
        tree = ast.parse((REPO_ROOT / "app/services/thumbnail_tasks.py").read_text(encoding="utf-8"))
        fn = next(
            n for n in ast.walk(tree)
            if isinstance(n, ast.FunctionDef) and n.name == "generate_thumbnail_task"
        )
        outer = [n for n in fn.body if isinstance(n, ast.Try)]
        assert outer, "任务体应有一个最外层 try"
        names = []
        for h in outer[0].handlers:
            names.append(h.type.id if isinstance(h.type, ast.Name) else "<expr>")
        assert "Retry" in names, "必须有 `except Retry:`"
        if "Exception" in names:
            assert names.index("Retry") < names.index("Exception")


class TestDispatchDedup:
    @pytest.mark.asyncio
    async def test_dedup_hit_does_not_enqueue(self):
        t = _tasks()
        r = MagicMock()
        r.set = AsyncMock(return_value=None)  # NX 命中 ⇒ None
        r.aclose = AsyncMock()
        with patch.object(t, "_redis_client", return_value=r), \
             patch.object(t.generate_thumbnail_task, "delay") as delay:
            assert await t.dispatch_thumbnail(7) is False
        delay.assert_not_called()

    @pytest.mark.asyncio
    async def test_fresh_mark_enqueues(self):
        t = _tasks()
        r = MagicMock()
        r.set = AsyncMock(return_value=True)
        r.aclose = AsyncMock()
        with patch.object(t, "_redis_client", return_value=r), \
             patch.object(t.generate_thumbnail_task, "delay") as delay:
            assert await t.dispatch_thumbnail(7) is True
        delay.assert_called_once_with(7)

    @pytest.mark.asyncio
    async def test_redis_down_still_enqueues(self):
        """去重是优化不是正确性前提 —— Redis 不可达时照常派发（宁可重复，不可漏）。"""
        t = _tasks()
        with patch.object(t, "_redis_client", side_effect=ConnectionError("down")), \
             patch.object(t.generate_thumbnail_task, "delay") as delay:
            assert await t.dispatch_thumbnail(7) is True
        delay.assert_called_once_with(7)

    @pytest.mark.asyncio
    async def test_enqueue_failure_clears_mark(self):
        """入队失败必须清标记，否则这行被周期任务永久跳过。"""
        t = _tasks()
        r = MagicMock()
        r.set = AsyncMock(return_value=True)
        r.delete = AsyncMock()
        r.aclose = AsyncMock()
        with patch.object(t, "_redis_client", return_value=r), \
             patch.object(t.generate_thumbnail_task, "delay", side_effect=ConnectionError("broker down")):
            assert await t.dispatch_thumbnail(7) is False
        r.delete.assert_awaited_once()

    def test_dispatch_is_async_and_awaited_at_every_call_site(self):
        """所有现役上传派发点都在 async 请求链路里 ⇒ 必须 `await dispatch_thumbnail(...)`。

        2026-12-17 0453ad375 删除了已无调用方的旧分片上传会话端点，
        drive_service.py 里的那一处调用随之退役，故不再把它列为必需派发点。
        """
        import inspect

        t = _tasks()
        assert inspect.iscoroutinefunction(t.dispatch_thumbnail)
        for rel in (
            "app/api/v1/drive_files.py",
            "app/services/drive_chunked_upload_service.py",
        ):
            src = (REPO_ROOT / rel).read_text(encoding="utf-8")
            calls = [
                line.strip() for line in src.split("\n")
                if "dispatch_thumbnail(" in line and not line.strip().startswith("#")
                and "import" not in line
            ]
            assert calls, f"{rel} 应有 dispatch_thumbnail 调用"
            for c in calls:
                assert c.startswith("await dispatch_thumbnail("), (
                    f"{rel}: `{c}` 缺 await —— 同步调用会阻塞事件循环"
                )


# ============================================================================
# 4. 回填脚本
# ============================================================================


def _load_backfill():
    spec = importlib.util.spec_from_file_location(
        "backfill_thumbnail_state", REPO_ROOT / "scripts/backfill_thumbnail_state.py"
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


class TestBackfillPlan:
    def test_unsupported_pending_goes_skipped(self):
        bf = _load_backfill()
        plan = bf.plan_normalization([(1, "deck.pptx", "pending", True, True)])
        assert plan.to_skipped == [1]
        assert plan.empty is False

    def test_plan_has_no_to_pending_field(self):
        """脚本已不再把任何行改回 pending ⇒ 不该留一个恒为空的字段。"""
        bf = _load_backfill()
        assert not hasattr(bf.Plan(), "to_pending")

    def test_failed_is_never_touched(self):
        """`failed` 一律不动 —— 回填脚本不该替生成任务下「不支持」的结论。

        库里 275 行 `failed` 全是 pptx、全部在 2026-10-10 10:02:02–07 这 5 秒内被人工
        一次性写入（不是任务写的）。要重试由人显式重置回 `pending`（走所有者），
        再由周期任务接手。
        """
        bf = _load_backfill()
        plan = bf.plan_normalization([
            (2, "deck.pptx", "failed", True, True),
            (3, "a.png", "failed", True, True),
        ])
        assert plan.empty
        assert plan.already_clean == 2

    def test_supported_pending_is_left_alone(self):
        """已经是目标状态 ⇒ 幂等，不动（等周期任务派发）。"""
        bf = _load_backfill()
        plan = bf.plan_normalization([(4, "a.png", "pending", True, True)])
        assert plan.empty
        assert plan.already_clean == 1

    def test_ready_is_never_touched(self):
        bf = _load_backfill()
        plan = bf.plan_normalization([(5, "a.png", "ready", False, False)])
        assert plan.empty

    def test_idempotent_second_run_is_empty(self):
        bf = _load_backfill()
        rows = [
            (1, "deck.pptx", "pending", True, True),
            (2, "deck.pptx", "failed", True, True),
            (3, "a.png", "failed", True, True),
        ]
        first = bf.plan_normalization(rows)
        assert first.to_skipped == [1], "只该动那一行 pending + 不支持"
        after = [
            (1, "deck.pptx", "skipped", True, True),
            (2, "deck.pptx", "failed", True, True),
            (3, "a.png", "failed", True, True),
        ]
        assert bf.plan_normalization(after).empty

    def test_validate_after_flags_shape_violations(self):
        """`validate_after` 按**类别**汇总（一条消息含多行 id），不是每行一条。"""
        bf = _load_backfill()
        problems = bf.validate_after([
            (1, "a.png", "ready", True, True),      # ready 却没 path
            (2, "a.png", "pending", False, True),   # pending 却有 path
            (3, "a.png", "processing", True, True), # 词汇表外
        ])
        assert len(problems) == 2
        assert any("词汇表外" in p and "[3]" in p for p in problems)
        assert any("ready ⇔ path" in p and "[1, 2]" in p for p in problems)

    def test_validate_after_clean(self):
        bf = _load_backfill()
        assert bf.validate_after([
            (1, "a.png", "ready", False, False),
            (2, "a.png", "pending", True, True),
            (3, "a.pptx", "skipped", True, True),
        ]) == []

    def test_scope_is_drive_only(self):
        """选行 SQL 必须限定 `storage_mode='drive'`（kb 行从不生成缩略图）。"""
        bf = _load_backfill()
        src = (REPO_ROOT / "scripts/backfill_thumbnail_state.py").read_text(encoding="utf-8")
        assert "storage_mode = 'drive'" in src
        assert bf.BACKUP_KNOWLEDGE.startswith("knowledge_backup_pre_thumbnail_state_")


# ============================================================================
# 5. `pending` 只属于 drive 行（2026-12-05）
# ============================================================================


class TestPendingOnlyForDrive:
    """不变量：`storage_mode <> 'drive'` ⇒ `thumbnail_status <> 'pending'`。

    kb 行永远不会有缩略图（生成任务与周期任务都硬校验 `storage_mode == 'drive'`），
    它们的 `pending` 是列 `server_default='pending'` 造成的假状态（类 20.220）。

    全部用**瞬时** ORM 对象（不连库）。语义由测试库探针实测确定：
    * INSERT 事件里未赋值的字段是 `None`（`server_default` 由数据库补，事件看不到）；
    * UPDATE 只看**已加载**的值 —— `defer` / commit 后 expire 时不得猜，
      否则可能把一个实际是 `ready` 的 kb 行错改成 `skipped`（那是毁数据）。
    """

    @staticmethod
    def _k(**kw):
        from app.models.knowledge import Knowledge

        return Knowledge(title="t", content="c", **kw)

    @staticmethod
    def _loaded(k):
        from sqlalchemy import inspect

        return inspect(k).dict

    def test_kb_insert_with_defaults_becomes_skipped(self):
        k = self._k()
        ts.enforce_pending_only_for_drive(k, is_insert=True)
        assert k.thumbnail_status == "skipped"
        assert k.thumbnail_path is None
        assert k.thumbnail_generated_at is None

    def test_drive_insert_is_untouched(self):
        """drive 行不得被守卫碰 —— `pending` 是它的合法起点（由 DB 默认值落）。"""
        k = self._k(storage_mode="drive")
        ts.enforce_pending_only_for_drive(k, is_insert=True)
        assert "thumbnail_status" not in self._loaded(k)

    @pytest.mark.parametrize("status,path", [
        ("ready", "thumbnails/1.jpg"), ("failed", None), ("skipped", None),
    ])
    def test_kb_non_pending_is_never_touched(self, status, path):
        """`ready`（extract_to_kb 带过来的真缩略图）与 `failed`（如实留痕）一律不动。"""
        k = self._k(storage_mode="kb", thumbnail_status=status, thumbnail_path=path)
        ts.enforce_pending_only_for_drive(k, is_insert=True)
        assert k.thumbnail_status == status
        assert k.thumbnail_path == path

    def test_update_with_loaded_values_normalises(self):
        k = self._k(storage_mode="kb", thumbnail_status="pending")
        ts.enforce_pending_only_for_drive(k, is_insert=False)
        assert k.thumbnail_status == "skipped"

    def test_update_with_unloaded_field_does_not_guess(self):
        """字段未加载（defer / expire）⇒ 看不到真实值 ⇒ 不动。"""
        k = self._k(thumbnail_status="pending")  # storage_mode 未加载
        assert "storage_mode" not in self._loaded(k)
        ts.enforce_pending_only_for_drive(k, is_insert=False)
        assert k.thumbnail_status == "pending"

    def test_server_defaults_are_read_from_the_columns(self):
        assert ts._server_default("storage_mode") == "kb"
        assert ts._server_default("thumbnail_status") == "pending"
        assert ts._server_default("title") is None

    def test_model_alone_registers_hooks(self):
        """钩子必须随**模型**注册：只导入模型（不导入所有者）时监听器也要在。

        2026-12-05 实测：若把监听器注册在所有者模块里，只导入模型时监听器是 0 个 ——
        而 API / Celery / 测试库（`create_all`，没有 DB 触发器）都不保证导入所有者。
        用子进程测，避免本测试模块自己 import 所有者造成的假阳性。
        """
        import os
        import subprocess
        import sys as _sys

        code = (
            "import sys\n"
            "from sqlalchemy import inspect\n"
            "from app.models.knowledge import Knowledge\n"
            "m = inspect(Knowledge)\n"
            "n = len(m.dispatch.before_insert.listeners)"
            " + len(m.dispatch.before_update.listeners)\n"
            "print('LISTENERS=%d OWNER_IMPORTED=%s'"
            " % (n, 'app.services.thumbnail_state' in sys.modules))\n"
        )
        env = {**os.environ, "PYTHONPATH": str(REPO_ROOT)}
        out = subprocess.run(
            [_sys.executable, "-c", code], cwd=str(REPO_ROOT), env=env,
            capture_output=True, text=True, timeout=180,
        )
        assert out.returncode == 0, out.stderr[-2000:]
        assert "LISTENERS=2 OWNER_IMPORTED=False" in out.stdout, out.stdout

    def test_model_does_not_import_services_at_module_level(self):
        """模型层不得在模块级导入服务层（会成环 + 让 alembic 链背上服务层依赖）。"""
        tree = ast.parse((REPO_ROOT / "app/models/knowledge.py").read_text(encoding="utf-8"))
        for node in tree.body:  # 只看模块顶层
            mods = []
            if isinstance(node, ast.ImportFrom):
                mods = [node.module or ""]
            elif isinstance(node, ast.Import):
                mods = [a.name for a in node.names]
            for mod in mods:
                assert not mod.startswith("app.services"), (
                    f"app/models/knowledge.py:{node.lineno} 在模块级导入 {mod}"
                )
        guard = next(
            n for n in ast.walk(tree)
            if isinstance(n, ast.FunctionDef) and n.name == "_thumbnail_pending_guard"
        )
        delayed = [
            n for n in ast.walk(guard)
            if isinstance(n, ast.ImportFrom) and n.module == "app.services.thumbnail_state"
        ]
        assert delayed, "策略函数必须是函数内延迟 import"


class TestBackfillKbPlan:
    """`--scope kb`：非 drive 行的 `pending` → `skipped`（不按扩展名判）。"""

    def test_pending_goes_skipped_regardless_of_extension(self):
        bf = _load_backfill()
        plan = bf.plan_kb_normalization([
            (1, "a.png", "pending", True, True),
            (2, "deck.pptx", "pending", True, True),
        ])
        assert plan.to_skipped == [1, 2]

    @pytest.mark.parametrize("status,path_null", [("ready", False), ("failed", True), ("skipped", True)])
    def test_non_pending_is_never_touched(self, status, path_null):
        bf = _load_backfill()
        plan = bf.plan_kb_normalization([(3, "a.png", status, path_null, path_null)])
        assert plan.empty
        assert plan.already_clean == 1

    def test_idempotent_second_run_is_empty(self):
        bf = _load_backfill()
        rows = [(1, "a.png", "pending", True, True), (3, "a.png", "ready", False, False)]
        assert bf.plan_kb_normalization(rows).to_skipped == [1]
        after = [(1, "a.png", "skipped", True, True), (3, "a.png", "ready", False, False)]
        assert bf.plan_kb_normalization(after).empty

    def test_validate_kb_flags_remaining_pending(self):
        bf = _load_backfill()
        problems = bf.validate_kb_after([(1, "a.png", "pending", True, True)])
        assert any("pending" in p and "[1]" in p for p in problems)

    def test_validate_kb_clean(self):
        bf = _load_backfill()
        assert bf.validate_kb_after([
            (1, "a.png", "skipped", True, True),
            (2, "a.png", "ready", False, False),
        ]) == []

    def test_scope_predicates_are_complementary(self):
        """两个范围的选行谓词必须互补：不重不漏（否则有行被两个范围各改一次或都不改）。"""
        bf = _load_backfill()
        assert bf._SCOPE_WHERE["drive"] == "storage_mode = 'drive'"
        assert bf._SCOPE_WHERE["kb"] == "storage_mode <> 'drive'"

    def test_kb_backup_table_is_separate(self):
        bf = _load_backfill()
        assert bf.BACKUP_KNOWLEDGE_KB != bf.BACKUP_KNOWLEDGE
        assert bf.BACKFILL_DATE in bf.BACKUP_KNOWLEDGE_KB

    def test_default_scope_is_drive(self):
        bf = _load_backfill()
        assert bf.parse_args([]).scope == "drive"
        assert bf.parse_args(["--scope", "kb"]).scope == "kb"
        assert bf.parse_args(["--scope", "all"]).scope == "all"
        with pytest.raises(SystemExit):
            bf.parse_args(["--scope", "bogus"])


class TestAlembic162:
    """DB 层触发器：兜住绕过 ORM 的写入（Core update / psql / pg_restore / 迁移 141）。"""

    @staticmethod
    def _load():
        path = REPO_ROOT / "alembic/versions/162_knowledge_thumbnail_pending_drive.py"
        spec = importlib.util.spec_from_file_location("mig162", path)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
        return mod

    def test_revision_id_fits_ci_column(self):
        mod = self._load()
        assert len(mod.revision) <= 32, (
            f"revision id {mod.revision!r} 长 {len(mod.revision)} > 32 —— "
            "CI 的 alembic_version.version_num 是 VARCHAR(32)（类 20.227 ③）"
        )

    def test_down_revision_chains_to_161(self):
        assert self._load().down_revision == "161_knowledge_thumbnail_checks"

    def test_is_the_single_head(self):
        """不变量：恰为 1 个 head（类 20.220 ③，禁止写死会漂移的 head 编号）。"""
        pytest.importorskip("alembic")
        from alembic.config import Config
        from alembic.script import ScriptDirectory

        cfg = Config()
        cfg.set_main_option("script_location", str(REPO_ROOT / "alembic"))
        heads = ScriptDirectory.from_config(cfg).get_heads()
        assert len(heads) == 1, f"alembic 必须单 head，实际 {heads}"

    def test_uses_trigger_not_check_constraint(self):
        """CHECK 会拒绝写入 ⇒ 旧 dump 的 data-only 恢复会整次失败；触发器是归一。"""
        mod = self._load()
        src = (REPO_ROOT / "alembic/versions/162_knowledge_thumbnail_pending_drive.py").read_text(
            encoding="utf-8"
        )
        assert "RETURNS trigger" in mod.FUNCTION_SQL
        assert "BEFORE INSERT OR UPDATE ON knowledge" in mod.TRIGGER_SQL
        assert "create_check_constraint" not in src

    def test_trigger_only_normalises_non_drive_pending(self):
        mod = self._load()
        assert "IS DISTINCT FROM 'drive'" in mod.FUNCTION_SQL
        assert "= 'pending'" in mod.FUNCTION_SQL
        assert "'skipped'" in mod.FUNCTION_SQL

    def test_is_idempotent(self):
        """重放本迁移不得炸：函数 `CREATE OR REPLACE`，触发器**无条件**先 `DROP IF EXISTS` 再建。

        ⚠️ 判据是 AST（调用点 + 常量），不是源码里的字面文本 —— 源码写的是 f-string，
        按字符串 grep 找不到触发器名（第一版测试就栽在这里）。
        """
        import ast

        mod = self._load()
        src = (REPO_ROOT / "alembic/versions/162_knowledge_thumbnail_pending_drive.py").read_text(
            encoding="utf-8"
        )
        assert "CREATE OR REPLACE FUNCTION" in mod.FUNCTION_SQL

        tree = ast.parse(src)
        up = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "upgrade")
        down = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "downgrade")
        consts = {
            t.id: ast.unparse(n.value)
            for n in tree.body if isinstance(n, ast.Assign)
            for t in n.targets if isinstance(t, ast.Name)
        }

        def _executed_sql(fn):
            """`op.execute(...)` 的实参源码；传模块常量名时解析成它的值。

            ⚠️ 只收字面量 / f-string 会漏掉 `op.execute(TRIGGER_SQL)` 这种传常量的调用
            （第一版探针就是这么漏掉 CREATE 的）；而 `TRIGGER_SQL` 本身是 f-string
            （JoinedStr）不是 Constant，所以常量表要按「赋值右值的源码」收，不能只收 Constant。
            """
            out = []
            for n in ast.walk(fn):
                if not (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                        and n.func.attr == "execute" and n.args):
                    continue
                arg = n.args[0]
                if isinstance(arg, ast.Name) and arg.id in consts:
                    out.append(consts[arg.id])
                elif isinstance(arg, (ast.JoinedStr, ast.Constant)):
                    out.append(ast.unparse(arg))
            return out

        up_sql = _executed_sql(up)
        drop_idx = next(
            (i for i, s in enumerate(up_sql) if "DROP TRIGGER IF EXISTS" in s),
            None,
        )
        create_idx = next((i for i, s in enumerate(up_sql) if "CREATE TRIGGER" in s), None)
        assert drop_idx is not None, f"upgrade() 必须先 DROP TRIGGER IF EXISTS，实际 {up_sql}"
        assert create_idx is not None and drop_idx < create_idx, (
            f"DROP 必须排在 CREATE 之前，实际 {up_sql}"
        )
        # 必须是**无条件**的：不能包在 `if _trigger_exists(...)` 里（那样重放时 CREATE 会炸）
        guarded = [
            h for h in ast.walk(up)
            if isinstance(h, ast.If) and "_trigger_exists" in ast.unparse(h.test)
            and any("DROP TRIGGER" in s for s in _executed_sql(h))
        ]
        assert not guarded, "DROP TRIGGER 不得包在 `if _trigger_exists` 里（重放会炸）"

        down_sql = _executed_sql(down)
        assert any("DROP FUNCTION IF EXISTS" in s for s in down_sql), "downgrade 必须把函数也删掉"
