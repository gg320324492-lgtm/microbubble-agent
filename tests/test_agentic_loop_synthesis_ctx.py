"""`_synthesize_stream` 的 ctx 契约（2026-12-05）

## 守什么

`_synthesize_stream` 内部一直引用 `ctx`（grounding 守卫
`_is_rich_block_grounded(rb_data, ctx)` 与它后面的日志），但 **2026-07-13 那次
「把 ctx 换成 thinking_config 形参」的修改漏了这一处** ⇒ `ctx` 成了未定义名字：

* 只要模型在综合阶段吐出 rich_block ⇒ `NameError: name 'ctx' is not defined`
  ⇒ 整次对话 500（`tests/` 里此前没有任何用例驱动过这条路径）；
* Phase 4 重试与「正文为空再试一次」两处调用点**根本没传 ctx**
  ⇒ 走重试就是 `TypeError: missing required positional argument: 'ctx'`；
* 异常兜底分支引用 `_synthesize_stream` 的局部名字 `thinking_config` /
  `chosen_model` ⇒ 兜底自己 NameError，把原始异常盖掉（类 20.220 的掩盖层）。

三条都是**只有真跑一遍才暴露**的缺陷，所以本文件用假 LLM **真的驱动** `run()`
和 `_synthesize_stream()`，而不是只做静态检查。

不连 DB / Redis / LLM：`critique_response` / `dispatch_tool` / `get_all_tool_schemas`
全部 patch 掉。
"""
from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agent import agentic_loop as al
from app.agent.agentic_loop import AgenticLoop
from app.agent.critic import CritiqueResult
from app.agent.intent_classifier import IntentCategory, IntentResult
from app.agent.tool_registry import ToolContext

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC = REPO_ROOT / "app" / "agent" / "agentic_loop.py"


# ============================================================================
# 假 LLM
# ============================================================================


def _text_block(text: str):
    return SimpleNamespace(type="text", text=text)


def _tool_use_block(tid: str, name: str, inp: dict):
    return SimpleNamespace(type="tool_use", id=tid, name=name, input=inp)


class _Delta:
    def __init__(self, text: str):
        self.type = "text_delta"
        self.text = text


class _Event:
    def __init__(self, text: str):
        self.type = "content_block_delta"
        self.delta = _Delta(text)


class _Stream:
    """单个流：生产代码对它做 `async with stream as s` 然后 `async for event in s`。"""

    def __init__(self, text: str, fail: Exception | None = None):
        self._text = text
        self._fail = fail

    def __aiter__(self):
        async def _gen():
            if self._fail is not None:
                raise self._fail
            yield _Event(self._text)

        return _gen()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class _StreamList:
    """`llm.stream(...)` 的返回值：生产代码对它做 `async for stream in ...`。

    ⚠️ 两层不能压成一层 —— `llm.stream()` 是**异步迭代器**（产出 stream 对象），
    stream 对象才是 async context manager（`__aenter__` 返回事件迭代器）。
    """

    def __init__(self, streams):
        self._streams = streams

    def __aiter__(self):
        async def _gen():
            for s in self._streams:
                yield s

        return _gen()


class _FakeLLM:
    """Phase 1 的 `complete` 与 Phase 2 的 `stream` 分开可控。"""

    def __init__(self, *, phase1=None, phase2_text="", phase2_fail=None):
        self._phase1 = phase1 or []
        self._phase2_text = phase2_text
        self._phase2_fail = phase2_fail
        self.complete_calls = 0
        self.stream_calls = 0

    async def complete(self, **kwargs):
        self.complete_calls += 1
        idx = min(self.complete_calls - 1, len(self._phase1) - 1)
        content = self._phase1[idx] if self._phase1 else [_text_block("")]
        return SimpleNamespace(content=content)

    def stream(self, **kwargs):
        # 计数必须在**调用时**加（不是迭代时）—— 所以 stream 是普通方法返回可迭代对象，
        # 而不是 async generator（那样函数体要到第一次迭代才执行）。
        self.stream_calls += 1
        return _StreamList([_Stream(self._phase2_text, self._phase2_fail)])


def _ctx(llm, *, seen_names=("王天志",), seen_ids=(1,), trace_session="sess-1"):
    ctx = ToolContext(llm=llm, user_id=1)
    ctx.seen_member_names = set(seen_names)
    ctx.seen_member_ids = set(seen_ids)
    ctx.trace = SimpleNamespace(
        session_id=trace_session,
        tool_rounds_used=0,
        compression_applied_count=0,
    )
    return ctx


async def _collect(agen):
    return [e async for e in agen]


def _patch_loop(*, critique_score=9, dispatch=None):
    """把 Phase 0/1/3 里所有外部依赖桩掉。"""
    critique = CritiqueResult(score=critique_score, addresses_question=True)
    return (
        patch.object(al, "critique_response", AsyncMock(return_value=critique)),
        patch.object(al, "critique_to_sse_event", MagicMock(return_value=SimpleNamespace(type="critique"))),
        patch.object(al, "dispatch_tool", AsyncMock(return_value=dispatch or {"status": "success", "data": []})),
        patch.object(al, "get_all_tool_schemas", MagicMock(return_value=[])),
        patch.object(al, "maybe_dump", MagicMock()),
    )


# ============================================================================
# 行为：富文本块不再让对话 500
# ============================================================================


class TestRichBlockNoLongerCrashes:
    @pytest.mark.asyncio
    async def test_synthesize_stream_emits_grounded_rich_block(self):
        """综合阶段吐 rich_block：grounded 的必须被 yield 出来（旧实现 NameError）。"""
        text = (
            "王天志负责这个方向。\n\n"
            "```json\n"
            '{"rich_blocks": [{"type": "member", "title": "成员", '
            '"data": {"name": "王天志", "id": 1}}]}\n'
            "```"
        )
        ctx = _ctx(_FakeLLM(phase2_text=text))
        events = await _collect(
            AgenticLoop()._synthesize_stream(
                messages=[{"role": "user", "content": "谁负责"}],
                system="s",
                llm=ctx.llm,
                ctx=ctx,
                thinking_config=None,
            )
        )
        blocks = [e.block for e in events if e.type == "rich_block"]
        assert len(blocks) == 1, f"grounded 的 rich_block 必须 yield 出来，实际事件 {[e.type for e in events]}"
        assert blocks[0].type == "member"

    @pytest.mark.asyncio
    async def test_ungrounded_rich_block_is_dropped_not_crashed(self):
        """编造的姓名（不在 ctx.seen_member_names）必须被丢弃，而不是 NameError。"""
        text = (
            "有人负责。\n\n"
            "```json\n"
            '{"rich_blocks": [{"type": "member", "data": {"name": "查无此人", "id": 999}}]}\n'
            "```"
        )
        ctx = _ctx(_FakeLLM(phase2_text=text))
        events = await _collect(
            AgenticLoop()._synthesize_stream(
                messages=[{"role": "user", "content": "谁负责"}],
                system="s",
                llm=ctx.llm,
                ctx=ctx,
                thinking_config=None,
            )
        )
        assert not [e for e in events if e.type == "rich_block"], "未 grounded 的块必须被丢"

    @pytest.mark.asyncio
    async def test_run_end_to_end_with_rich_block_reaches_done(self):
        """整条 run()：Phase 1 调一次工具 → Phase 2 吐 rich_block → done。"""
        llm = _FakeLLM(
            phase1=[[_tool_use_block("tu_1", "query_members", {})], [_text_block("")]],
            phase2_text=(
                "王天志负责。\n\n```json\n"
                '{"rich_blocks": [{"type": "member", "data": {"name": "王天志", "id": 1}}]}\n```'
            ),
        )
        ctx = _ctx(llm)
        intent = IntentResult(category=IntentCategory.RECOMMEND_PERSON, confidence=0.9)
        p1, p2, p3, p4, p5 = _patch_loop()
        with p1, p2, p3, p4, p5:
            events = await _collect(
                AgenticLoop().run(
                    messages=[{"role": "user", "content": "谁负责这个方向"}],
                    system="s",
                    intent=intent,
                    ctx=ctx,
                    max_rounds=3,
                )
            )
        types = [e.type for e in events]
        assert "rich_block" in types, f"rich_block 必须穿过 run()，实际事件 {types}"
        done = [e for e in events if e.type == "done"]
        assert done, f"必须有 done，实际事件 {types}"
        assert done[0].session_id == "sess-1"


# ============================================================================
# 行为：三条会走 _synthesize_stream 的路径都传了 ctx
# ============================================================================


class TestAllSynthesizeCallSitesPassCtx:
    @pytest.mark.asyncio
    async def test_phase4_retry_path_passes_ctx(self):
        """Phase 4 自评不过 → 重试；重试那次调用必须带 ctx（曾漏 → TypeError）。"""
        llm = _FakeLLM(phase1=[[_text_block("")]], phase2_text="第一次的回答")
        ctx = _ctx(llm)
        intent = IntentResult(category=IntentCategory.CASUAL_CHAT, confidence=0.9)
        # 第一次自评低分触发重试，第二次高分结束
        critiques = [CritiqueResult(score=3, suggestion="补充细节"),
                     CritiqueResult(score=9)]
        p1, p2, p3, p4, p5 = _patch_loop()
        with p1, p2, p3, p4, \
             patch.object(al, "critique_response", AsyncMock(side_effect=critiques)), \
             patch.object(al.settings, "AGENT_MAX_REFLECTION_RETRIES", 1):
            events = await _collect(
                AgenticLoop().run(
                    messages=[{"role": "user", "content": "你好"}],
                    system="s",
                    intent=intent,
                    ctx=ctx,
                    max_rounds=1,
                )
            )
        types = [e.type for e in events]
        assert "retry" in types, f"必须真的走了重试路径，实际事件 {types}"
        assert llm.stream_calls >= 2, f"重试必须再调一次 stream，实际 {llm.stream_calls}"
        assert "done" in types

    @pytest.mark.asyncio
    async def test_empty_answer_retry_path_passes_ctx(self):
        """正文为空 → 「再试一次」；那次调用也必须带 ctx。"""
        llm = _FakeLLM(phase1=[[_text_block("")]], phase2_text="   ")
        ctx = _ctx(llm)
        intent = IntentResult(category=IntentCategory.CASUAL_CHAT, confidence=0.9)
        p1, p2, p3, p4, p5 = _patch_loop()
        with p1, p2, p3, p4, p5:
            events = await _collect(
                AgenticLoop().run(
                    messages=[{"role": "user", "content": "你好"}],
                    system="s",
                    intent=intent,
                    ctx=ctx,
                    max_rounds=1,
                )
            )
        assert llm.stream_calls >= 2, f"空正文必须触发再试一次，实际 stream 调用 {llm.stream_calls}"
        assert [e for e in events if e.type == "done"], f"必须收尾到 done，实际 {[e.type for e in events]}"


# ============================================================================
# 行为：异常兜底不许把原始异常盖掉
# ============================================================================


class TestExceptionFallbackDoesNotMask:
    @pytest.mark.asyncio
    async def test_fallback_yields_done_when_synthesis_fails_but_tool_blocks_exist(self):
        """综合阶段炸了但 Phase 1 有 rich_blocks ⇒ 兜底必须产出 done，而不是 NameError。

        旧实现的兜底分支引用 `_synthesize_stream` 的局部名字
        `thinking_config` / `chosen_model`（在 `_run_legacy` 里不存在）⇒ 兜底自己
        NameError ⇒ 把原始错误盖掉。
        """
        llm = _FakeLLM(
            phase1=[[_tool_use_block("tu_1", "query_members", {})]],
            phase2_fail=RuntimeError("strict backend 400"),
        )
        ctx = _ctx(llm)
        intent = IntentResult(category=IntentCategory.RECOMMEND_PERSON, confidence=0.9)
        # `_extract_rich_block` 的隐式映射要求 status == "success"（"ok" 不算），
        # 否则 Phase 1 不产出 rich_block，兜底分支也就不会进。
        dispatch = {"status": "success", "members": [{"id": 1, "name": "王天志"}]}
        p1, p2, p3, p4, p5 = _patch_loop(dispatch=dispatch)
        with p1, p2, p3, p4, p5:
            events = await _collect(
                AgenticLoop().run(
                    messages=[{"role": "user", "content": "谁负责"}],
                    system="s",
                    intent=intent,
                    ctx=ctx,
                    max_rounds=1,
                )
            )
        done = [e for e in events if e.type == "done"]
        assert done, f"兜底必须 yield done（否则前端拿不到 text_without_json），实际 {[e.type for e in events]}"
        assert done[0].model, "兜底 done 必须带 model（旧实现此处 NameError）"
        assert done[0].mode in ("balanced", "fast", "deep")

    @pytest.mark.asyncio
    async def test_fallback_without_blocks_still_raises_original(self):
        """没有 rich_blocks 时，原始异常必须照常冒出去（不吞）。"""
        llm = _FakeLLM(phase1=[[_text_block("")]], phase2_fail=RuntimeError("boom"))
        ctx = _ctx(llm)
        intent = IntentResult(category=IntentCategory.CASUAL_CHAT, confidence=0.9)
        p1, p2, p3, p4, p5 = _patch_loop()
        with p1, p2, p3, p4, pytest.raises(RuntimeError, match="boom"):
            await _collect(
                AgenticLoop().run(
                    messages=[{"role": "user", "content": "你好"}],
                    system="s",
                    intent=intent,
                    ctx=ctx,
                    max_rounds=1,
                )
            )


# ============================================================================
# 结构守卫：防回归
# ============================================================================


def _synthesize_fn():
    tree = ast.parse(SRC.read_text(encoding="utf-8"))
    return next(
        n for n in ast.walk(tree)
        if isinstance(n, ast.AsyncFunctionDef) and n.name == "_synthesize_stream"
    ), tree


def test_ctx_is_an_explicit_parameter():
    fn, _ = _synthesize_fn()
    names = [a.arg for a in fn.args.args + fn.args.kwonlyargs]
    assert "ctx" in names, f"_synthesize_stream 必须显式接收 ctx，实际参数 {names}"


def test_every_call_site_passes_ctx():
    _, tree = _synthesize_fn()
    sites = [
        n for n in ast.walk(tree)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
        and n.func.attr == "_synthesize_stream"
    ]
    assert len(sites) >= 3, f"应至少 3 处调用（首次 / 重试 / 空正文再试），实际 {len(sites)}"
    for call in sites:
        kwargs = {kw.arg for kw in call.keywords}
        assert "ctx" in kwargs, f"agentic_loop.py:{call.lineno} 调用 _synthesize_stream 没传 ctx"


def test_run_legacy_fallback_does_not_reference_synthesize_locals():
    """`_run_legacy` 的异常兜底不得引用 `_synthesize_stream` 的局部名字。"""
    _, tree = _synthesize_fn()
    legacy = next(
        n for n in ast.walk(tree)
        if isinstance(n, ast.AsyncFunctionDef) and n.name == "_run_legacy"
    )
    loaded = {
        n.id for n in ast.walk(legacy)
        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)
    }
    stored = {
        n.id for n in ast.walk(legacy)
        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)
    } | {a.arg for a in legacy.args.args}
    for forbidden in ("chosen_model",):
        assert forbidden not in loaded or forbidden in stored, (
            f"_run_legacy 引用了未在自身绑定/赋值的 `{forbidden}`（它是 _synthesize_stream 的局部名字）"
        )
    # thinking_config 在 _run_legacy 里**没有**形参 —— 若被引用则必是未定义名字
    assert "thinking_config" not in (loaded - stored), (
        "_run_legacy 引用了未绑定的 `thinking_config`"
    )


def test_no_dir_probe_for_round_idx():
    """不许用 `"x" in dir()` 探测局部名字 —— 编译期未定义的名字永远探测不到。

    判据用 AST（不是 grep 源码文本）：**注释里提到它会造成假阳性**（类 20.225）。
    """
    _, tree = _synthesize_fn()
    hits = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Compare):
            continue
        if not any(isinstance(op, ast.In) for op in node.ops):
            continue
        if not any(
            isinstance(c, ast.Call) and isinstance(c.func, ast.Name) and c.func.id == "dir"
            for c in node.comparators
        ):
            continue
        left = node.left
        if isinstance(left, ast.Constant) and isinstance(left.value, str):
            hits.append((node.lineno, left.value))
    assert not hits, (
        f"agentic_loop.py:{hits} 用 `in dir()` 探测局部名字 —— "
        "那是个恒为 False 的假判据（名字在编译期就不存在，dir() 永远不会返回它）"
    )
