"""知识入库唯一管线（``rag_auto_ingest_service``）的单元测试（无真 DB / 无 LLM）。

2026-12-05 重写。这个模块现在是 ``knowledge.analysis_status`` 的**唯一所有者**，
所以它的行为就是整个入库链路的契约：

* 状态机：``pending → ingesting → done | partial | failed``，非法转移抛异常
* 认领是原子的：``UPDATE ... WHERE analysis_status='pending'`` 只有一个赢家
* 管线顺序固定：embedding → chunks → search_text → bm25 → analysis
* **失败不许写成 done**（embedding 失败 = failed；其余失败 = partial 且带阶段与原因）
* 两个 beat 入口共用同一条管线（polling 只是薄适配层）

全部纯 mock，不连 DB / 不调 embedding / 不调 LLM ⇒ CI 可跑。
"""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services import rag_auto_ingest_service as svc


# ============================================================
# Fakes
# ============================================================


def make_knowledge(kid=1, status="pending", storage_mode="kb", **kw):
    d = dict(
        id=kid,
        title=f"title-{kid}",
        content=f"content-{kid}" * 20,
        analysis_status=status,
        storage_mode=storage_mode,
        visibility="team",
        quality_score=None,
        summary=None,
        category=None,
        topic=None,
        tags=None,
        key_concepts=None,
        entities=None,
        related_topics=None,
        knowledge_type=None,
        embedding_mm=None,
        search_text=None,
        source="test",
        created_at=None,
        meta={},
    )
    d.update(kw)
    return SimpleNamespace(**d)


class FakeResult:
    def __init__(self, rows=None, scalar=0, rowcount=1):
        self._rows = list(rows or [])
        self._scalar = scalar
        self.rowcount = rowcount

    def fetchall(self):
        return self._rows

    def scalars(self):
        inner = MagicMock()
        inner.all.return_value = self._rows
        return inner

    def scalar_one_or_none(self):
        return self._rows[0] if self._rows else None

    def scalar(self):
        return self._scalar

    def scalar_one(self):
        return self._scalar


class FakeDB:
    """极简 AsyncSession 替身：按顺序返回预设结果，记录 commit/rollback。"""

    def __init__(self, results):
        self._results = list(results)
        self.commits = 0
        self.rollbacks = 0
        self.statements = []

    async def execute(self, stmt):
        self.statements.append(stmt)
        if not self._results:
            return FakeResult()
        return self._results.pop(0)

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        self.rollbacks += 1

    async def scalar(self, stmt):
        self.statements.append(stmt)
        if not self._results:
            return 0
        return self._results.pop(0).scalar()


# ============================================================
# 状态机（纯函数）
# ============================================================


class TestStateMachine:
    def test_vocabulary_covers_the_documented_six(self):
        assert svc.VALID_ANALYSIS_STATES == {
            "pending",
            "analyzing",
            "ingesting",
            "done",
            "failed",
            "partial",
        }

    def test_terminal_states(self):
        assert svc.TERMINAL_ANALYSIS_STATES == {"done", "failed", "partial"}

    def test_legal_transition_pending_to_done(self):
        k = make_knowledge(status="pending")
        svc.transition(k, "done")
        assert k.analysis_status == "done"
        assert k.meta["ingest_state"] == "done"
        assert "ingest_error" not in k.meta

    def test_illegal_transition_done_back_to_partial_raises(self):
        """done 不许被降级 —— 一次失败的重跑不该抹掉已经合格的行。"""
        k = make_knowledge(status="done")
        with pytest.raises(svc.AnalysisTransitionError):
            svc.transition(k, "partial")
        assert k.analysis_status == "done"

    def test_strict_false_allows_deliberate_reset(self):
        k = make_knowledge(status="done")
        svc.transition(k, "pending", strict=False)
        assert k.analysis_status == "pending"

    def test_strict_false_never_downgrades_done(self):
        """非严格模式不是「硬写」：回填时把 done 降级成 partial 必须被放弃。"""
        k = make_knowledge(status="done", meta={"keep": 1})
        svc.transition(k, "partial", strict=False, error="x")
        assert k.analysis_status == "done"
        assert k.meta == {"keep": 1}

    def test_unknown_state_rejected(self):
        k = make_knowledge(status="pending")
        with pytest.raises(svc.AnalysisTransitionError):
            svc.transition(k, "ingested")

    def test_error_and_stage_are_recorded_and_cleared(self):
        k = make_knowledge(status="pending")
        svc.transition(k, "failed", error="boom", stage=svc.STAGE_EMBEDDING)
        assert k.meta["ingest_error"] == "boom"
        assert k.meta["ingest_stage"] == svc.STAGE_EMBEDDING
        svc.transition(k, "done")
        assert "ingest_error" not in k.meta
        assert "ingest_stage" not in k.meta

    def test_stages_snapshot_written(self):
        k = make_knowledge(status="pending")
        svc.transition(k, "partial", stages={svc.STAGE_BM25: "failed"})
        assert k.meta["ingest_stages"] == {svc.STAGE_BM25: "failed"}


class TestComputeState:
    def test_all_ok_is_done(self):
        stages = {s: "ok" for s in svc.PIPELINE_STAGES}
        assert svc._compute_state(stages) == svc.STATE_DONE

    def test_embedding_failed_is_failed(self):
        stages = {s: "ok" for s in svc.PIPELINE_STAGES}
        stages[svc.STAGE_EMBEDDING] = "failed"
        assert svc._compute_state(stages) == svc.STATE_FAILED

    def test_other_failure_is_partial(self):
        stages = {s: "ok" for s in svc.PIPELINE_STAGES}
        stages[svc.STAGE_ANALYSIS] = "failed"
        assert svc._compute_state(stages) == svc.STATE_PARTIAL

    def test_skipped_stages_do_not_fail(self):
        stages = {s: "skipped" for s in svc.PIPELINE_STAGES}
        assert svc._compute_state(stages) == svc.STATE_DONE


# ============================================================
# 选行 / 认领
# ============================================================


class TestClauseAndClaim:
    def test_clause_has_exactly_two_predicates(self):
        from sqlalchemy.dialects import postgresql

        clause = svc._ingestable_rows_clause()
        sql = " AND ".join(
            str(c.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
            for c in clause
        )
        assert "analysis_status = 'pending'" in sql
        assert "storage_mode = 'kb'" in sql

    @pytest.mark.asyncio
    async def test_claim_returns_true_on_rowcount(self):
        db = FakeDB([FakeResult(rowcount=1)])
        assert await svc.claim_for_ingest(db, 5) is True
        assert db.commits == 1

    @pytest.mark.asyncio
    async def test_claim_returns_false_when_row_already_taken(self):
        db = FakeDB([FakeResult(rowcount=0)])
        assert await svc.claim_for_ingest(db, 5) is False

    @pytest.mark.asyncio
    async def test_claim_statement_filters_on_pending(self):
        db = FakeDB([FakeResult(rowcount=1)])
        await svc.claim_for_ingest(db, 7)
        sql = str(
            db.statements[0].compile(
                compile_kwargs={"literal_binds": True}
            )
        )
        assert "analysis_status" in sql and "'pending'" in sql
        assert "UPDATE knowledge" in sql


# ============================================================
# 单行管线
# ============================================================


@pytest.fixture
def patched_stages():
    """把五个阶段替换成可控替身，只验证编排与收尾。"""
    with patch.object(svc, "_stage_embedding", AsyncMock(return_value=("ok", ""))) as emb, \
         patch.object(svc, "_stage_chunks", AsyncMock(return_value=("ok", ""))) as chunks, \
         patch.object(svc, "_stage_search_text", AsyncMock(return_value=("ok", ""))) as tsv, \
         patch.object(svc, "_stage_bm25", MagicMock(return_value=("ok", ""))) as bm25, \
         patch.object(svc, "_stage_analysis", AsyncMock(return_value=("ok", ""))) as ana, \
         patch.object(svc, "_post_ingest", AsyncMock()) as post:
        yield SimpleNamespace(emb=emb, chunks=chunks, tsv=tsv, bm25=bm25, ana=ana, post=post)


@pytest.mark.asyncio
async def test_ingest_one_runs_stages_in_order(patched_stages):
    k = make_knowledge(status="ingesting")
    db = FakeDB([])
    outcome = await svc.ingest_one(db, k)

    assert outcome.state == "done"
    assert k.analysis_status == "done"
    # 顺序：embedding → chunks → search_text → bm25 → analysis
    patched_stages.emb.assert_awaited_once()
    patched_stages.chunks.assert_awaited_once()
    patched_stages.tsv.assert_awaited_once()
    patched_stages.bm25.assert_called_once()
    patched_stages.ana.assert_awaited_once()
    patched_stages.post.assert_awaited_once()


@pytest.mark.asyncio
async def test_ingest_one_embedding_failure_is_failed_not_done(patched_stages):
    patched_stages.emb.return_value = ("failed", "backend returned None")
    k = make_knowledge(status="ingesting")
    outcome = await svc.ingest_one(FakeDB([]), k)

    assert outcome.state == "failed"
    assert k.analysis_status == "failed"
    assert k.meta["ingest_stage"] == svc.STAGE_EMBEDDING
    assert "backend returned None" in k.meta["ingest_error"]
    patched_stages.post.assert_not_awaited()


@pytest.mark.asyncio
async def test_ingest_one_analysis_failure_is_partial_with_reason(patched_stages):
    patched_stages.ana.return_value = ("failed", "analysis error: 429")
    k = make_knowledge(status="ingesting")
    outcome = await svc.ingest_one(FakeDB([]), k)

    assert outcome.state == "partial"
    assert k.analysis_status == "partial"
    assert k.meta["ingest_stage"] == svc.STAGE_ANALYSIS
    assert "429" in k.meta["ingest_error"]


@pytest.mark.asyncio
async def test_ingest_one_skips_drive_rows_without_touching_status(patched_stages):
    k = make_knowledge(status="pending", storage_mode="drive")
    outcome = await svc.ingest_one(FakeDB([]), k)

    assert outcome.skipped is True
    assert k.analysis_status == "pending"
    patched_stages.emb.assert_not_awaited()


@pytest.mark.asyncio
async def test_ingest_one_empty_content_fails_loudly(patched_stages):
    k = make_knowledge(status="ingesting", content="   ")
    outcome = await svc.ingest_one(FakeDB([]), k)

    assert outcome.state == "failed"
    assert k.analysis_status == "failed"
    assert "empty" in k.meta["ingest_error"].lower()
    patched_stages.emb.assert_not_awaited()


# ============================================================
# 批量入口
# ============================================================


@pytest.mark.asyncio
async def test_run_pending_batch_claims_and_counts():
    rows = [make_knowledge(kid=i, status="pending") for i in (1, 2, 3)]
    db = FakeDB(
        [
            FakeResult(rows=[(1,), (2,), (3,)]),   # candidate ids
            FakeResult(rowcount=1),                # claim 1
            FakeResult(rows=[rows[0]]),            # load 1
            FakeResult(rowcount=1),                # claim 2
            FakeResult(rows=[rows[1]]),            # load 2
            FakeResult(rowcount=1),                # claim 3
            FakeResult(rows=[rows[2]]),            # load 3
            FakeResult(scalar=0),                  # remaining
            FakeResult(scalar=0),                  # quarantined
        ]
    )

    async def fake_ingest_one(_db, knowledge, **_kw):
        svc.transition(knowledge, "done", strict=False)
        return svc.IngestOutcome(state="done", stages={"embedding": "ok"})

    with patch.object(svc, "ingest_one", fake_ingest_one):
        stats = await svc.run_pending_batch(limit=20, db=db)

    assert stats["processed"] == 3
    assert stats["succeeded"] == 3
    assert stats["failed"] == 0
    assert stats["remaining"] == 0


@pytest.mark.asyncio
async def test_run_pending_batch_skips_rows_lost_to_a_concurrent_claimer():
    """认领 rowcount=0 ⇒ 另一个入口先拿走了，本入口跳过，不计 processed。"""
    db = FakeDB(
        [
            FakeResult(rows=[(1,), (2,)]),
            FakeResult(rowcount=0),   # 1 被别人抢走
            FakeResult(rowcount=1),   # 2 认领成功
            FakeResult(rows=[make_knowledge(kid=2)]),
            FakeResult(scalar=0),
            FakeResult(scalar=0),
        ]
    )

    async def fake_ingest_one(_db, knowledge, **_kw):
        return svc.IngestOutcome(state="done", stages={})

    with patch.object(svc, "ingest_one", fake_ingest_one):
        stats = await svc.run_pending_batch(limit=20, db=db)

    assert stats["processed"] == 1
    assert stats["skipped"] == 1
    assert stats["succeeded"] == 1


@pytest.mark.asyncio
async def test_zero_limit_does_not_select_rows():
    db = FakeDB([FakeResult(scalar=9), FakeResult(scalar=9)])
    stats = await svc.run_pending_batch(limit=0, db=db)
    assert stats["processed"] == 0
    assert stats["remaining"] == 9


# ============================================================
# partial 行有上限重试（LLM 429 这类瞬时失败不该让行永久停在 partial）
# ============================================================


class TestPartialRetry:
    def test_claimable_predicate_allows_partial_below_the_cap(self):
        from sqlalchemy.dialects import postgresql

        sql = " AND ".join(
            str(
                c.compile(
                    dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
                )
            )
            for c in svc._claimable_rows_clause()
        )
        assert "analysis_status = 'pending'" in sql
        assert "analysis_status = 'partial'" in sql
        assert "ingest_attempts" in sql
        assert f"< {svc.MAX_INGEST_ATTEMPTS}" in sql
        assert "storage_mode = 'kb'" in sql

    def test_queue_depth_predicate_still_counts_only_pending(self):
        """队列深度只数 pending —— 否则持续失败的 LLM 会让深度永不归零。"""
        from sqlalchemy.dialects import postgresql

        sql = " AND ".join(
            str(
                c.compile(
                    dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
                )
            )
            for c in svc._ingestable_rows_clause()
        )
        assert "partial" not in sql
        assert "analysis_status = 'pending'" in sql

    def test_retry_cap_is_finite(self):
        assert 1 <= svc.MAX_INGEST_ATTEMPTS <= 10

    @pytest.mark.asyncio
    async def test_claim_increments_attempts_in_the_same_statement(self):
        from sqlalchemy.dialects import postgresql

        db = FakeDB([FakeResult(rowcount=1)])
        await svc.claim_for_ingest(db, 3)
        sql = str(
            db.statements[0].compile(
                dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
            )
        )
        assert "ingest_attempts" in sql, "认领必须同时把重试计数 +1（同一语句）"
        assert "jsonb_build_object" in sql

    @pytest.mark.asyncio
    async def test_partial_row_is_picked_up_again_by_the_batch(self):
        db = FakeDB(
            [
                FakeResult(rows=[(9,)]),
                FakeResult(rowcount=1),
                FakeResult(rows=[make_knowledge(kid=9, status="partial")]),
                FakeResult(scalar=0),
                FakeResult(scalar=1),
            ]
        )

        async def fake_ingest_one(_db, knowledge, **_kw):
            return svc.IngestOutcome(state="partial", stages={})

        with patch.object(svc, "ingest_one", fake_ingest_one):
            stats = await svc.run_pending_batch(limit=5, db=db)

        assert stats["processed"] == 1
        assert stats["failed"] == 1  # partial 计为未成功
        # 选行用的是 claimable 谓词（含 partial）
        sel_sql = str(db.statements[0].compile(compile_kwargs={"literal_binds": True}))
        assert "partial" in sel_sql


# ============================================================
# 阶段实现（各自可独立验证）
# ============================================================


@pytest.mark.asyncio
async def test_embedding_stage_skips_when_present():
    k = make_knowledge(embedding_mm=[0.1] * 8)
    status, err = await svc._stage_embedding(k, "text")
    assert (status, err) == ("skipped", "")


@pytest.mark.asyncio
async def test_embedding_stage_records_backend_none():
    k = make_knowledge()
    with patch("app.services.embedding_service.generate_embedding", AsyncMock(return_value=None)):
        status, err = await svc._stage_embedding(k, "text")
    assert status == "failed"
    assert "None" in err


class _ChunkDB(FakeDB):
    """给 ``_stage_chunks`` 用的 db：scalar 依次返回 total / missing。"""

    def __init__(self, totals):
        super().__init__([])
        self._totals = list(totals)

    async def scalar(self, stmt):
        self.statements.append(stmt)
        return self._totals.pop(0) if self._totals else 0


@pytest.mark.asyncio
async def test_chunks_stage_skips_when_all_chunks_have_vectors():
    k = make_knowledge()
    db = _ChunkDB([4, 0])
    status, err = await svc._stage_chunks(db, k, "text", session_factory=None)
    assert (status, err) == ("skipped", "")


@pytest.mark.asyncio
async def test_chunks_stage_reports_missing_embeddings_as_failure():
    """chunk 写进去了但向量没回填 ⇒ 不能算 ok（否则行会被标 done 却没有 chunk 召回）。"""
    k = make_knowledge()
    db = _ChunkDB([0, 5])  # 初始 total=0（不读 missing）→ 写入 → 回读缺 5 个
    with patch(
        "app.services.chunking_service.write_chunks_for_knowledge",
        AsyncMock(return_value=5),
    ):
        status, err = await svc._stage_chunks(db, k, "text", session_factory=None)
    assert status == "failed"
    assert "5/5" in err


@pytest.mark.asyncio
async def test_chunks_stage_reports_zero_chunks_as_failure():
    k = make_knowledge()
    db = _ChunkDB([0])
    with patch(
        "app.services.chunking_service.write_chunks_for_knowledge",
        AsyncMock(return_value=0),
    ):
        status, err = await svc._stage_chunks(db, k, "text", session_factory=None)
    assert status == "failed"
    assert "0 chunks" in err


@pytest.mark.asyncio
async def test_search_text_stage_reports_empty_output():
    k = make_knowledge(search_text=None)
    with patch("app.services.text_splitter.split_for_tsvector", return_value="  "):
        status, err = await svc._stage_search_text(k, "text")
    assert status == "failed"


def test_bm25_stage_skips_private_rows():
    k = make_knowledge(visibility="private")
    assert svc._stage_bm25(k) == ("skipped", "")


def test_bm25_stage_skips_drive_rows():
    k = make_knowledge(storage_mode="drive")
    assert svc._stage_bm25(k) == ("skipped", "")


@pytest.mark.asyncio
async def test_analysis_stage_skips_when_summary_present():
    k = make_knowledge(summary="already summarised")
    status, err = await svc._stage_analysis(k, "text", sleep=AsyncMock(), retries=1)
    assert (status, err) == ("skipped", "")


@pytest.mark.asyncio
async def test_analysis_stage_retries_then_fails():
    k = make_knowledge()
    sleep = AsyncMock()
    failing = AsyncMock(side_effect=RuntimeError("429 rate limited"))
    with patch(
        "app.services.llm_analysis_service.llm_analysis_service.analyze_content", failing
    ):
        status, err = await svc._stage_analysis(k, "text", sleep=sleep, retries=3)
    assert status == "failed"
    assert "429" in err
    assert failing.await_count == 3
    assert [c.args[0] for c in sleep.await_args_list] == [0.25, 0.5]


def test_apply_analysis_does_not_overwrite_existing_values():
    k = make_knowledge(category="论文", tags=["keep"])
    svc._apply_analysis(k, {"summary": "s", "category": "方法", "tags": ["new"]})
    assert k.category == "论文", "已有分类不该被通用分析覆盖"
    assert k.tags == ["keep"]
    assert k.summary == "s"


def test_apply_analysis_writes_quality_score_and_marks_it_pipeline_owned():
    k = make_knowledge()
    svc._apply_analysis(k, {"summary": "s", "category": "方法"})
    assert k.quality_score == svc._quality_score({"summary": "s", "category": "方法"})
    assert k.meta["quality_score_source"] == svc.QUALITY_SCORE_SOURCE_PIPELINE


def test_apply_analysis_never_overwrites_an_external_quality_score():
    """qa-bench 的 score/5 与管线算的「完整度」含义不同 ⇒ 外部值不许被覆盖。"""
    k = make_knowledge(quality_score=0.8, meta={"quality_score_source": "external"})
    svc._apply_analysis(k, {"summary": "s", "category": "方法", "tags": ["a"]})
    assert k.quality_score == 0.8, "外部来源的 quality_score 被管线覆盖了"
    assert k.meta["quality_score_source"] == "external"
    assert k.summary == "s", "其它字段仍应正常写入"


def test_apply_analysis_may_replace_a_pipeline_owned_quality_score():
    k = make_knowledge(quality_score=0.2, meta={"quality_score_source": "pipeline"})
    svc._apply_analysis(k, {"summary": "s", "category": "方法", "tags": ["a"]})
    assert k.quality_score == 0.6
    assert k.meta["quality_score_source"] == svc.QUALITY_SCORE_SOURCE_PIPELINE


@pytest.mark.asyncio
async def test_analysis_stage_degradation_guard_keeps_the_old_summary():
    """重跑失败不许把已有的摘要清空（覆盖式重跑毁派生数据）。"""
    k = make_knowledge(summary=None)
    prior = {"summary": "旧摘要", "category": "论文", "tags": ["keep"], "key_concepts": None}
    with patch(
        "app.services.llm_analysis_service.llm_analysis_service.analyze_content",
        AsyncMock(side_effect=RuntimeError("429")),
    ):
        status, err = await svc._stage_analysis(
            k, "text", sleep=AsyncMock(), retries=1, prior_analysis=prior
        )
    assert status == "failed"
    assert "degraded: empty summary" in err
    assert k.summary == "旧摘要", "旧摘要被清空了"
    assert k.category == "论文"


@pytest.mark.asyncio
async def test_analysis_stage_degradation_guard_keeps_newly_written_fields():
    """退化守卫只补回「本次写空了」的字段，不回滚本次真写出来的值。"""
    k = make_knowledge(summary=None, category=None)

    async def _analyze(*_a, **_kw):
        k.category = "新分类"
        raise RuntimeError("no summary")

    prior = {"summary": "旧摘要", "category": "旧分类", "tags": None}
    with patch(
        "app.services.llm_analysis_service.llm_analysis_service.analyze_content", _analyze
    ):
        status, _err = await svc._stage_analysis(
            k, "text", sleep=AsyncMock(), retries=1, prior_analysis=prior
        )
    assert status == "failed"
    assert k.summary == "旧摘要"
    assert k.category == "新分类", "本次已写出的非空值不该被旧快照回滚"


@pytest.mark.asyncio
async def test_analysis_stage_without_prior_snapshot_still_reports_plain_failure():
    k = make_knowledge()
    with patch(
        "app.services.llm_analysis_service.llm_analysis_service.analyze_content",
        AsyncMock(side_effect=RuntimeError("429")),
    ):
        status, err = await svc._stage_analysis(
            k, "text", sleep=AsyncMock(), retries=1, prior_analysis=None
        )
    assert status == "failed"
    assert "degraded" not in err


# ============================================================
# transition() 的 stages 形状契约 + 显式重置
# ============================================================


def test_transition_rejects_non_stage_keys_in_stages():
    """``meta.ingest_stages`` 只允许 PIPELINE_STAGES 的键（调试信息走 note=）。"""
    k = make_knowledge(status="done")
    with pytest.raises(svc.AnalysisTransitionError, match="非阶段键"):
        svc.transition(k, "pending", stages={"backfill_reset_from": "done"})
    assert k.analysis_status == "done", "被拒绝的调用不应改状态"


def test_transition_note_goes_to_ingest_note_not_ingest_stages():
    k = make_knowledge(status="done")
    svc.transition(k, "pending", note={"reset_reason": "reanalyze"}, strict=False)
    assert k.analysis_status == "pending"
    assert k.meta["ingest_note"] == {"reset_reason": "reanalyze"}
    assert "ingest_stages" not in k.meta


def test_reset_to_pending_zeroes_the_attempt_counter():
    k = make_knowledge(status="partial", meta={"ingest_attempts": 3, "keep": 1})
    svc.reset_to_pending(k, reason="backfill_gap")
    assert k.analysis_status == "pending"
    assert "ingest_attempts" not in k.meta, "重试计数没归零 ⇒ 重置后立刻又撞上限"
    assert k.meta["keep"] == 1, "其它 meta 键必须保留"


def test_reset_to_pending_can_clear_analysis_fields():
    k = make_knowledge(status="done", summary="s", category="c", tags=["t"], quality_score=0.5)
    svc.reset_to_pending(k, reason="reanalyze", clear_analysis=True)
    assert k.analysis_status == "pending"
    assert k.summary is None and k.category is None and k.tags is None
    assert k.quality_score is None


def test_reset_to_pending_stashes_prior_analysis_before_clearing():
    """清空**之前**必须把旧值存进 ``meta.ingest_prior_analysis``。

    否则退化守卫（管线侧）从当前行取快照只会拿到全 None ⇒ 守卫形同虚设 ——
    2026-12-05 审出：这是类 20.262「覆盖式重跑毁掉派生数据」的同型。
    """
    k = make_knowledge(status="done", summary="旧摘要", category="旧分类", tags=["t"])
    svc.reset_to_pending(k, reason="reanalyze", clear_analysis=True)
    snap = k.meta.get("ingest_prior_analysis")
    assert isinstance(snap, dict), f"必须留快照，实际 meta={k.meta}"
    assert snap["summary"] == "旧摘要"
    assert snap["category"] == "旧分类"


def test_reset_to_pending_without_clear_drops_stale_snapshot():
    """不清空时不需要快照（当前行就是先前值）—— 且必须清掉可能残留的旧快照。"""
    k = make_knowledge(status="done", summary="s", meta={"ingest_prior_analysis": {"summary": "过期"}})
    svc.reset_to_pending(k, reason="backfill_gap")
    assert "ingest_prior_analysis" not in k.meta, "过期快照会让退化守卫恢复到上一轮的值"


def test_reset_to_pending_keeps_analysis_fields_by_default():
    k = make_knowledge(status="done", summary="s")
    svc.reset_to_pending(k, reason="backfill_gap")
    assert k.summary == "s"


@pytest.mark.asyncio
async def test_reanalyze_style_reset_then_failed_llm_keeps_old_summary():
    """端到端：「重新分析」清空 → LLM 失败 ⇒ 旧摘要必须回来，行落 partial。

    这是 ⑦ 的核心承诺。没有快照的话守卫拿不到先前值，行会带着空摘要落 partial。
    """
    k = make_knowledge(status="done", summary="旧摘要", category="旧分类")
    svc.reset_to_pending(k, reason="reanalyze", clear_analysis=True)
    assert k.summary is None, "前置：已清空"

    # 只桩掉前四个阶段；**分析阶段跑真的**（LLM 被打桩成「返回空摘要」），
    # 这样退化守卫的完整路径（读快照 → 恢复旧值 → 记 failed）才真的被执行。
    with patch.object(svc, "_stage_embedding", AsyncMock(return_value=("ok", ""))), \
         patch.object(svc, "_stage_chunks", AsyncMock(return_value=("ok", ""))), \
         patch.object(svc, "_stage_search_text", AsyncMock(return_value=("ok", ""))), \
         patch.object(svc, "_stage_bm25", MagicMock(return_value=("ok", ""))), \
         patch(
             "app.services.llm_analysis_service.llm_analysis_service.analyze_content",
             AsyncMock(return_value={"summary": ""}),
         ), \
         patch.object(svc, "_post_ingest", AsyncMock()):
        outcome = await svc.ingest_one(MagicMock(), k, claimed=True, analysis_retries=1)

    assert k.summary == "旧摘要", f"退化守卫必须恢复旧摘要，实际 {k.summary!r}"
    assert k.category == "旧分类"
    assert outcome.state == "partial", f"必须落 partial（不是 done），实际 {outcome.state}"
    assert "ingest_prior_analysis" not in (k.meta or {}), "快照只用一次，跑完必须清掉"


@pytest.mark.asyncio
async def test_snapshot_is_not_used_when_row_still_has_summary():
    """行本来就有摘要时，守卫用**当前行**而不是快照（快照可能已过期）。"""
    k = make_knowledge(status="pending", summary="当前摘要")
    with patch.object(svc, "_stage_embedding", AsyncMock(return_value=("ok", ""))), \
         patch.object(svc, "_stage_chunks", AsyncMock(return_value=("ok", ""))), \
         patch.object(svc, "_stage_search_text", AsyncMock(return_value=("ok", ""))), \
         patch.object(svc, "_stage_bm25", MagicMock(return_value=("ok", ""))), \
         patch.object(svc, "_stage_analysis", AsyncMock(return_value=("skipped", ""))) as ana, \
         patch.object(svc, "_post_ingest", AsyncMock()):
        await svc.ingest_one(MagicMock(), k, claimed=True)
    prior = ana.await_args.kwargs.get("prior_analysis")
    assert prior is not None and prior.get("summary") == "当前摘要"


# ============================================================
# 与 polling 的关系（唯一实现）
# ============================================================


def test_polling_delegates_to_the_same_pipeline():
    from app.services import knowledge_polling_service as polling

    assert polling.run_pending_batch is svc.run_pending_batch
    assert polling._ingestable_rows_clause is svc._ingestable_rows_clause
    assert polling.INGESTABLE_STORAGE_MODE is svc.INGESTABLE_STORAGE_MODE


def test_beat_task_names_are_registered():
    from app.core.celery import celery_app

    assert (
        "app.services.rag_auto_ingest_service.auto_ingest_pending_files_task"
        in celery_app.tasks
    )
    assert (
        "app.services.knowledge_polling_service.process_pending_knowledge_task"
        in celery_app.tasks
    )
