"""``scripts/backfill_knowledge_ingest.py`` 的选行谓词与安全约定测试。

不连真 DB：用 ``FakeDB`` 记录 ``db.execute`` 实际收到的 SQL，断言：

* 四类缺口的选行谓词（与任务书给的实测数字同一口径）
* 占位行判据用 ``content LIKE '[drive upload]%'``（不能误伤有真实正文的行）
* drive 行收尾判据与索引服务共用 ``finalize_drive_ingest_state``（不各写一套）
* 备份表已存在 ⇒ 拒绝执行
* dry-run 不调 embedding / LLM
* 打印计划时**不打印 content**（2997 含 token 前缀）
"""
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_script_module():
    spec = importlib.util.spec_from_file_location(
        "backfill_knowledge_ingest",
        REPO_ROOT / "scripts/backfill_knowledge_ingest.py",
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


bf = _load_script_module()


class FakeMappings:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows

    def one(self):
        return self._rows[0]


class FakeResult:
    def __init__(self, *, rows=None, scalar=None):
        self._rows = rows or []
        self._scalar = scalar

    def mappings(self):
        return FakeMappings(self._rows)

    def scalars(self):
        inner = MagicMock()
        inner.all.return_value = self._rows
        return inner

    def scalar(self):
        return self._scalar

    def one(self):
        return self._rows[0] if self._rows else None


class FakeDB:
    def __init__(self, results):
        self._results = list(results)
        self.statements = []
        self.commits = 0

    async def execute(self, stmt, params=None):
        self.statements.append((str(stmt), params))
        return self._results.pop(0) if self._results else FakeResult()

    async def scalar(self, stmt, params=None):
        self.statements.append((str(stmt), params))
        r = self._results.pop(0) if self._results else FakeResult(scalar=0)
        return r.scalar() if isinstance(r, FakeResult) else r

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        pass

    async def get(self, model, kid):
        return None

    async def close(self):
        pass


# ============================================================
# 选行谓词
# ============================================================


@pytest.mark.asyncio
async def test_kb_scope_selects_rows_missing_any_index_piece():
    db = FakeDB([FakeResult(rows=[{"id": 1}]), FakeResult(scalar=7)])
    plan = await bf.build_plan(db, ["kb"])
    sql, _ = db.statements[0]
    assert "storage_mode = 'kb'" in sql
    assert "NOT EXISTS (SELECT 1 FROM knowledge_chunks" in sql
    assert "embedding_mm IS NULL" in sql
    assert "btrim(k.summary)" in sql
    assert "btrim(k.search_text)" in sql
    # ⑤ 软删除 kb 行的 search_text 缺口只统计、不进 kb_rows（软删行不进检索语料）
    assert plan.deleted_kb_null_search_text == 7
    assert [r["id"] for r in plan.kb_rows] == [1]
    report_sql, _ = db.statements[1]
    assert "deleted_at IS NOT NULL" in report_sql
    assert "storage_mode = 'kb'" in report_sql


@pytest.mark.asyncio
async def test_drive_chunks_scope_selects_only_null_embeddings():
    db = FakeDB([FakeResult(rows=[11, 12])])
    plan = await bf.build_plan(db, ["drive_chunks"])
    sql, _ = db.statements[0]
    assert "c.embedding_mm IS NULL" in sql
    assert plan.drive_chunk_ids == [11, 12]


@pytest.mark.asyncio
async def test_drive_chunks_scope_is_actually_drive_scoped():
    """⑧ 名字叫 drive_chunks 就必须真按 storage_mode 过滤（kb 的 chunk 归管线）。"""
    db = FakeDB([FakeResult(rows=[])])
    await bf.build_plan(db, ["drive_chunks"])
    sql, _ = db.statements[0]
    assert "k.storage_mode = 'drive'" in sql, f"drive_chunks scope 未过滤 storage_mode: {sql}"


@pytest.mark.asyncio
async def test_drive_pending_scope_uses_pending_and_drive():
    db = FakeDB([FakeResult(rows=[{"id": 2997}])])
    plan = await bf.build_plan(db, ["drive_pending"])
    sql, params = db.statements[0]
    assert "analysis_status = 'pending'" in sql
    assert "storage_mode = 'drive'" in sql
    assert params["prefix"] == "[drive upload]%"
    assert plan.drive_pending[0]["id"] == 2997


@pytest.mark.asyncio
async def test_placeholder_scope_matches_only_placeholder_content():
    """判据是 content 仍为占位串 —— 有真实正文的 drive 行其分析是有效的，不能清。"""
    db = FakeDB([FakeResult(rows=[{"id": 1}])])
    await bf.build_plan(db, ["drive_placeholder"])
    sql, params = db.statements[0]
    assert "content LIKE :prefix" in sql
    assert params["prefix"] == "[drive upload]%"
    # 只选「确实有分析字段」的行，避免空跑
    assert "summary IS NOT NULL" in sql


def test_placeholder_analysis_fields_cover_every_llm_output():
    expected = {
        "summary",
        "category",
        "topic",
        "tags",
        "key_concepts",
        "related_topics",
        "knowledge_type",
        "entities",
        "quality_score",
    }
    assert set(bf.PLACEHOLDER_ANALYSIS_FIELDS) == expected


# ============================================================
# 安全约定
# ============================================================


@pytest.mark.asyncio
async def test_backup_refuses_when_table_already_exists():
    db = FakeDB([FakeResult(scalar=True)])  # to_regclass 返回已存在
    plan = bf.Plan(kb_rows=[{"id": 1}])
    with pytest.raises(RuntimeError, match="已存在"):
        await bf.ensure_backups(db, plan, knowledge_ids=[1], chunk_ids=[])


@pytest.mark.asyncio
async def test_backup_creates_table_before_any_orm_write():
    """备份必须是纯 SQL ``CREATE TABLE AS SELECT``，且在建表后才 commit。"""
    db = FakeDB([FakeResult(scalar=False), FakeResult()])
    plan = bf.Plan(kb_rows=[{"id": 1}])
    names = await bf.ensure_backups(db, plan, knowledge_ids=[1], chunk_ids=[])

    sql, params = db.statements[1]
    assert sql.upper().startswith("CREATE TABLE")
    assert "SELECT * FROM knowledge WHERE id = ANY(:ids)" in sql
    assert params["ids"] == [1]
    assert db.commits == 1
    assert names["knowledge"].startswith("knowledge_backfill_")


@pytest.mark.asyncio
async def test_dry_run_never_touches_embedding_or_llm():
    """dry-run 只统计：不调 embedding、不调 LLM、不写库。"""
    db = FakeDB(
        [
            FakeResult(rows=[{"id": 1}]),
            FakeResult(scalar=0),   # kb scope 的软删 search_text 统计
            FakeResult(rows=[]),
            FakeResult(rows=[]),
            FakeResult(rows=[]),
        ]
    )
    with patch.object(bf, "apply_kb_rows", AsyncMock()) as apply_kb, \
         patch.object(bf, "apply_drive_chunks", AsyncMock()) as apply_chunks, \
         patch.object(bf, "apply_drive_pending", AsyncMock()) as apply_pending, \
         patch.object(bf, "apply_placeholder_cleanup", AsyncMock()) as apply_ph:
        plan = await bf.build_plan(db, list(bf.SCOPES))

    assert plan.summary().startswith("kb_rows=1")
    assert db.commits == 0
    apply_kb.assert_not_awaited()
    apply_chunks.assert_not_awaited()
    apply_pending.assert_not_awaited()
    apply_ph.assert_not_awaited()


@pytest.mark.asyncio
async def test_apply_kb_rows_resets_via_owner_and_zeroes_attempts():
    """③④ 重置必须走所有者的 reset_to_pending（它会归零 ingest_attempts）。"""
    import app.services.rag_auto_ingest_service as svc

    row = SimpleNamespace(id=5, analysis_status="done")
    db = FakeDB([])
    db.get = AsyncMock(return_value=row)

    calls = {}

    def _fake_reset(k, *, reason, clear_analysis=False):
        calls["id"] = k.id
        calls["reason"] = reason
        calls["clear_analysis"] = clear_analysis
        return True

    outcome = svc.IngestOutcome(state="done", stages={})
    # apply_kb_rows 用的是函数体内的 `from ... import reset_to_pending`，
    # 所以必须 patch 源模块的属性。
    with patch.object(svc, "reset_to_pending", _fake_reset), patch.object(
        svc, "ingest_one", AsyncMock(return_value=outcome)
    ):
        stats = await bf.apply_kb_rows(
            db, bf.Plan(kb_rows=[{"id": 5}]), delay=0, timeout=5
        )

    assert calls["id"] == 5
    assert calls["reason"] == "backfill_gap"
    assert calls["clear_analysis"] is False, "回填不该清掉已有分析字段"
    assert stats["done"] == 1


def test_apply_kb_rows_source_has_no_stages_kwarg_for_reset():
    """⑨ 结构守卫：apply_kb_rows 里重置不得再走 transition(stages={非阶段键})。"""
    import ast
    from pathlib import Path

    src = Path(bf.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    func = next(
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.AsyncFunctionDef) and n.name == "apply_kb_rows"
    )
    offenders = []
    for node in ast.walk(func):
        if not isinstance(node, ast.Call):
            continue
        name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
        if name not in {"transition", "reset_to_pending"}:
            continue
        for kw in node.keywords:
            if kw.arg == "stages":
                offenders.append(node.lineno)
    assert not offenders, f"apply_kb_rows 仍在用 stages= 传非阶段信息: 行 {offenders}"
    assert "reset_to_pending" in ast.unparse(func), "必须用所有者的 reset_to_pending"


def test_plan_printer_never_prints_content(capsys):
    """2997 的 content 含 ``[file_request] token=<前缀>***`` —— 计划输出不许带正文。"""
    plan = bf.Plan(
        drive_pending=[
            {
                "id": 2997,
                "file_name": "Screenshot.jpg",
                "chunk_count": 0,
                "missing_emb": 0,
                "is_placeholder": True,
            }
        ]
    )
    bf.print_plan(plan)
    out = capsys.readouterr().out
    assert "2997" in out
    assert "Screenshot.jpg" in out
    assert "file_request" not in out
    assert "token" not in out


# ============================================================
# drive 收尾判据（与索引服务共用）
# ============================================================


def test_drive_finalize_is_shared_with_index_service():
    from app.services import drive_index_service as dis

    assert bf_finalize_is(dis)


def bf_finalize_is(dis):
    """脚本里必须 import 这个函数，而不是自己再写一遍判据。"""
    src = (REPO_ROOT / "scripts/backfill_knowledge_ingest.py").read_text(encoding="utf-8")
    return (
        "finalize_drive_ingest_state" in src
        and hasattr(dis, "finalize_drive_ingest_state")
    )


def test_drive_finalize_state_semantics():
    from types import SimpleNamespace

    from app.services.drive_index_service import finalize_drive_ingest_state

    row = SimpleNamespace(storage_mode="drive", meta={}, analysis_status="pending")
    assert finalize_drive_ingest_state(row, chunks=3, missing_embeddings=0) == "done"
    assert row.meta["drive_index"] == {"chunks": 3, "embedded": 3}

    row2 = SimpleNamespace(storage_mode="drive", meta={}, analysis_status="pending")
    assert finalize_drive_ingest_state(row2, chunks=3, missing_embeddings=2) == "partial"
    assert "2/3" in row2.meta["ingest_error"]

    row3 = SimpleNamespace(storage_mode="drive", meta={}, analysis_status="pending")
    assert (
        finalize_drive_ingest_state(row3, chunks=0, missing_embeddings=0, reason="no chunks")
        == "failed"
    )
    assert row3.meta["ingest_error"] == "no chunks"


def test_drive_finalize_rejects_kb_rows():
    from types import SimpleNamespace

    from app.services.drive_index_service import finalize_drive_ingest_state

    row = SimpleNamespace(storage_mode="kb", meta={}, analysis_status="pending")
    with pytest.raises(ValueError):
        finalize_drive_ingest_state(row, chunks=1, missing_embeddings=0)
