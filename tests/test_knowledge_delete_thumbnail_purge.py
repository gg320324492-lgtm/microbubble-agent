"""知识侧硬删的两道守卫 + 缩略图对象清理（2026-12-05）

## 事故形态

`DELETE /knowledge/{id}` 端点直接 `db.delete(knowledge)`：

* **不校验 `storage_mode`** ⇒ 一条网盘文件行能被知识端点硬删，而网盘文件的删除
  只有 `DriveService.permanent_delete` 那条链会级联硬删 kb 孪生行并 purge 共享的
  MinIO 对象 ⇒ 走错端点 = 孪生行成 404 死链 + 对象永久泄漏；
* **不做索引清理** —— `KnowledgeService.delete_knowledge` 里那套 BM25 / kg_entities /
  Neo4j 引用清理因此**从未被执行过**（该方法全仓零调用方，等于死代码）；
* **不碰 MinIO** ⇒ `extract_to_kb` 把 drive 行**原地**翻成 kb 行时保留的缩略图
  （`ready` + `thumbnails/{id}.jpg`）被删后永久成为孤儿。缩略图自 2026-12-05 起
  第一次真的能生成，这个泄漏从「理论」变成「可达」。

## 本文件守什么

* 行为：drive 行被**拒绝**（`ValidationException`，fail-loud）；不存在的行 404；
  kb 行删除时**在 commit 之后** purge `thumbnails/{id}.jpg`（且**只** purge 缩略图键）。
* 结构：端点不得再出现 `db.delete(...)`；service 里守卫必须排在 `db.delete` 之前，
  purge 必须排在 `commit` 之后。
* 端到端：`DELETE /api/v1/knowledge/{id}` 对 kb 行返 204、对 drive 行返 422。

mock 层不连 DB / MinIO；端到端用例用 conftest 的 `client` / `auth_headers`。
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from app.core.exceptions import NotFoundException, ValidationException  # noqa: E402
from app.services.knowledge_service import KnowledgeService  # noqa: E402

SERVICE_PATH = REPO_ROOT / "app/services/knowledge_service.py"
ENDPOINT_PATH = REPO_ROOT / "app/api/v1/knowledge.py"


# ============================================================================
# mock 夹具
# ============================================================================


def _fake_db(row):
    db = MagicMock()
    res = MagicMock()
    res.scalar_one_or_none.return_value = row
    res.rowcount = 0
    db.execute = AsyncMock(return_value=res)
    db.delete = AsyncMock()
    db.commit = AsyncMock()
    return db


def _patches(purge):
    """把所有外部副作用换成 mock（它们都在函数体内延迟 import ⇒ patch 模块属性即可）。"""
    return (
        patch("app.services.drive_object_gc.purge_minio_keys", purge),
        patch("app.services.base_semantic_cache.bump_kb_version", AsyncMock()),
        patch("app.services.bm25_service._incremental_remove_document", MagicMock()),
        patch("app.services.neo4j_service.get_neo4j_service", MagicMock()),
    )


def _run(row):
    purge = MagicMock(return_value=0)
    db = _fake_db(row)
    with _patches(purge)[0], _patches(purge)[1], _patches(purge)[2], _patches(purge)[3]:
        return db, purge


# ============================================================================
# 行为
# ============================================================================


class TestDeleteKnowledgeGuards:
    @pytest.mark.asyncio
    async def test_drive_row_is_rejected_fail_loud(self):
        """drive 行必须被拒绝 —— 不是静默返回 False，更不能删。"""
        db = _fake_db(SimpleNamespace(id=7, storage_mode="drive"))
        purge = MagicMock(return_value=0)
        with _patches(purge)[0], _patches(purge)[1], _patches(purge)[2], _patches(purge)[3]:
            with pytest.raises(ValidationException) as exc:
                await KnowledgeService(db).delete_knowledge(7)
        assert "drive" in str(exc.value)
        db.delete.assert_not_awaited()
        purge.assert_not_called()

    @pytest.mark.asyncio
    async def test_missing_row_raises_not_found(self):
        db = _fake_db(None)
        purge = MagicMock(return_value=0)
        with _patches(purge)[0], _patches(purge)[1], _patches(purge)[2], _patches(purge)[3]:
            with pytest.raises(NotFoundException):
                await KnowledgeService(db).delete_knowledge(999)
        db.delete.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_kb_row_is_deleted_and_thumbnail_purged(self):
        db = _fake_db(SimpleNamespace(id=42, storage_mode="kb"))
        purge = MagicMock(return_value=0)
        with _patches(purge)[0], _patches(purge)[1], _patches(purge)[2], _patches(purge)[3]:
            assert await KnowledgeService(db).delete_knowledge(42) is True
        db.delete.assert_awaited_once()
        purge.assert_called_once_with(["thumbnails/42.jpg"])

    @pytest.mark.asyncio
    async def test_purge_never_touches_the_shared_source_object(self):
        """kb 孪生与网盘源共享同一个 `file_path` 对象 ⇒ 知识删除绝不能 purge 它。"""
        db = _fake_db(SimpleNamespace(id=42, storage_mode="kb", file_path="drive/42/a.pdf"))
        purge = MagicMock(return_value=0)
        with _patches(purge)[0], _patches(purge)[1], _patches(purge)[2], _patches(purge)[3]:
            await KnowledgeService(db).delete_knowledge(42)
        purged = purge.call_args.args[0]
        assert purged == ["thumbnails/42.jpg"]
        assert "drive/42/a.pdf" not in purged

    @pytest.mark.asyncio
    async def test_purge_failure_does_not_undo_the_delete(self):
        """MinIO 失败只记 warning —— 已成功的 DB 硬删不回滚（与 drive 那条链同一取舍）。"""
        db = _fake_db(SimpleNamespace(id=42, storage_mode="kb"))
        purge = MagicMock(return_value=1)
        with _patches(purge)[0], _patches(purge)[1], _patches(purge)[2], _patches(purge)[3]:
            assert await KnowledgeService(db).delete_knowledge(42) is True
        db.delete.assert_awaited_once()


# ============================================================================
# 结构守卫
# ============================================================================


def _service_fn():
    tree = ast.parse(SERVICE_PATH.read_text(encoding="utf-8"))
    return next(
        n for n in ast.walk(tree)
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == "delete_knowledge"
    )


def _endpoint_fn():
    tree = ast.parse(ENDPOINT_PATH.read_text(encoding="utf-8"))
    fns = [
        n for n in ast.walk(tree)
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == "delete_knowledge"
    ]
    assert len(fns) == 1, f"knowledge.py 里应只有一个 delete_knowledge，实际 {len(fns)}"
    return fns[0]


def _body_calls(fn, attr: str) -> list:
    """只在**函数体**里找 `.attr(...)` 调用 —— **不含装饰器**。

    ⚠️ `ast.walk(fn)` 会把 `decorator_list` 也走一遍，于是
    `@router.delete("/knowledge/{knowledge_id}")` 被误判成「端点自己删行」
    （本守卫第二版就栽在这里；第一版栽在把 `service.delete_knowledge(...)` 算进去）。
    判据必须同时匹配「用法」与「位置」，两者都要圈界。
    """
    return [
        c for stmt in fn.body for c in ast.walk(stmt)
        if isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute)
        and c.func.attr == attr
    ]


class TestStructure:
    def test_endpoint_no_longer_deletes_rows_itself(self):
        """端点体里不得出现**会话对象**的 `.delete(...)`。

        ⚠️ 判据必须同时匹配「用法」与「位置」：
        第一版把任何 `.attr.startswith('delete')` 都算作直接删行 ⇒ 误判转发调用
        `service.delete_knowledge(...)`；第二版只看 `.attr == 'delete'` 但用
        `ast.walk(fn)` ⇒ 把装饰器 `@router.delete(...)` 也算进去（类 20.226 ⑨ /
        类 20.225：探针只产候选，结论要读代码；判据要圈界）。
        """
        fn = _endpoint_fn()
        calls = _body_calls(fn, "delete")
        assert not calls, (
            f"端点体不得再直接删行：{[ast.unparse(c) for c in calls]} —— "
            "守卫与清理必须收拢在 service"
        )
        # 函数体（去掉 docstring）应只有两件事：构造 service + 转发
        body = [n for n in fn.body if not (isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant))]
        assert len(body) == 2, (
            f"端点体应只剩「构造 service + 转发」两句，实际 {len(body)} 句："
            f"{[ast.unparse(n) for n in body]}"
        )
        forwarded = _body_calls(fn, "delete_knowledge")
        assert forwarded, "端点必须转发给 KnowledgeService.delete_knowledge"

    def test_storage_mode_guard_precedes_row_deletion(self):
        fn = _service_fn()

        def _line(pred):
            hits = [n.lineno for n in ast.walk(fn) if pred(n)]
            return min(hits) if hits else None

        guard = _line(
            lambda n: isinstance(n, ast.Compare) and "storage_mode" in ast.unparse(n)
        )
        delete = _line(
            lambda n: isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
            and n.func.attr == "delete"
        )
        assert guard is not None and delete is not None
        assert guard < delete, f"storage_mode 守卫(L{guard}) 必须早于 db.delete(L{delete})"

    def test_purge_happens_after_commit(self):
        fn = _service_fn()

        def _line(pred):
            hits = [n.lineno for n in ast.walk(fn) if pred(n)]
            return min(hits) if hits else None

        commit = _line(
            lambda n: isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
            and n.func.attr == "commit"
        )
        purge = _line(
            lambda n: isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
            and n.func.id == "purge_minio_keys"
        )
        assert commit is not None and purge is not None
        assert commit < purge, f"commit(L{commit}) 必须早于 purge_minio_keys(L{purge})"

    def test_thumbnail_key_is_derived_from_id_not_from_the_column(self):
        """键必须现算 —— `failed`/`skipped` 的行 `thumbnail_path` 是 NULL，而对象可能已上传过。"""
        fn = _service_fn()
        src = ast.unparse(fn)
        assert "thumb_object_name(knowledge_id)" in src
        assert "thumbnail_path" not in src.replace("不读 `thumbnail_path`", "")


# ============================================================================
# 端到端（需 DB）
# ============================================================================


class TestEndpointContract:
    @pytest.mark.asyncio
    async def test_kb_row_returns_204_and_purges_thumbnail(self, db, client, test_member, auth_headers):
        from app.models.knowledge import Knowledge

        k = Knowledge(title="kb-to-delete", content="c", created_by=test_member.id,
                      storage_mode="kb")
        db.add(k)
        await db.commit()
        await db.refresh(k)

        purge = MagicMock(return_value=0)
        with patch("app.services.drive_object_gc.purge_minio_keys", purge):
            resp = await client.delete(f"/api/v1/knowledge/{k.id}", headers=auth_headers)
        assert resp.status_code == 204, resp.text
        purge.assert_called_once_with([f"thumbnails/{k.id}.jpg"])

        from sqlalchemy import select

        left = (await db.execute(select(Knowledge).where(Knowledge.id == k.id))).scalar_one_or_none()
        assert left is None, "kb 行必须真的被删掉"

    @pytest.mark.asyncio
    async def test_drive_row_returns_422_and_survives(self, db, client, test_member, auth_headers):
        from sqlalchemy import select

        from app.models.knowledge import Knowledge

        f = Knowledge(title="drive-untouchable", content="", created_by=test_member.id,
                      storage_mode="drive", file_name="a.pdf", file_path="drive/a.pdf")
        db.add(f)
        await db.commit()
        await db.refresh(f)

        resp = await client.delete(f"/api/v1/knowledge/{f.id}", headers=auth_headers)
        assert resp.status_code == 422, resp.text

        still = (await db.execute(select(Knowledge).where(Knowledge.id == f.id))).scalar_one_or_none()
        assert still is not None, "drive 行绝不能被知识端点硬删"
