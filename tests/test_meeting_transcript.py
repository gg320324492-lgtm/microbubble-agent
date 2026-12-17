"""转录条目形状单一权威 + 纪要覆盖守卫（2026-12-04 底层重写）。

2026-12-04 事故：会议 85 的 `transcript_polished` 条目**只有** `text_polished` 键，
读方写死 `seg.get("text")` ⇒ 111 段全读成空串 ⇒ 重跑 `analysis` 时 LLM 收到
「徐佳乐: \\n徐佳乐: \\n…」，纪要变成「转录里没有可识别的发言正文」并**覆盖了旧纪要**
（657 字 / 19 要点 / 6 决议 → 202 字 / 3 要点 / 0 决议）。

本文件锁住四件事：
* 读取器 / 归一器的形状契约 —— raw 与 polished 的正文优先级**相反**
* `_stage_analysis` 的三道拒写：正文为空 / LLM 失败 / 实质性退化
* 规范形状的幂等性与无损性
* 消费方**不得**再直接读历史别名键（`text_polished` / `ts`）—— AST 结构守卫

全部纯 mock，不连 DB ⇒ CI 可跑。
"""
import ast
import os

os.environ.setdefault("SKIP_DB_SETUP", "1")

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from app.services.meeting_analysis_service import MeetingAnalysisService
from app.services.meeting_minutes import (
    LOSS_RATIO,
    SUMMARY_MAX_CHARS,
    MinutesRefused,
    apply_minutes,
    clear_minutes,
    contract_summary,
    degraded_reason,
    rename_in_minutes,
    summary_contract_violation,
)
from app.services.meeting_reprocessing_service import MeetingReprocessingService
from app.services.meeting_transcript import (
    build_polished_entries,
    content_chars,
    display_entries,
    entry_end,
    entry_speaker,
    entry_start,
    entry_text,
    format_for_prompt,
    normalize_polished_transcript,
    normalize_raw_transcript,
    polished_entry_text,
    to_polish_segments,
)

def _repo_root() -> Path:
    """找到含 `app/services/meeting_transcript.py` 的仓库根。

    容器里测试文件常被拷到 `/tmp` 跑（镜像不含 tests/），此时往上找不到仓库根 ⇒
    回退到容器的 `/app`（它下面就是 `app/services/...`）。
    """
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "app" / "services" / "meeting_transcript.py").exists():
            return parent
    container = Path("/app")
    if (container / "app" / "services" / "meeting_transcript.py").exists():
        return container
    return here.parent.parent


REPO_ROOT = _repo_root()

# 会议 85 的真实形状（事故原样）
M85_POLISHED = {
    "speaker": "徐佳乐", "speaker_label": "speaker_0",
    "start": 0.0, "end": 4.0,
    "text_polished": "好，那我就开始讲了。",
}
# raw 里同时带 text 与 text_polished 的形状（实测 5 场，两者多段不同）
RAW_WITH_POLISHED_COPY = {
    "speaker": "王天志", "speaker_label": "speaker_0",
    "start": 1, "end": 2,
    "text": "原始转写", "text_polished": "润色后的转写",
}


class TestEntryReaders:
    def test_entry_text_prefers_raw_text(self):
        assert entry_text(RAW_WITH_POLISHED_COPY) == "原始转写"

    def test_entry_text_falls_back_to_polished_copy(self):
        assert entry_text({"text_polished": "润色"}) == "润色"
        assert entry_text({"text": "", "text_polished": "润色"}) == "润色"

    def test_polished_entry_text_prefers_text_polished(self):
        assert polished_entry_text(RAW_WITH_POLISHED_COPY) == "润色后的转写"
        assert polished_entry_text({"text": "规范正文"}) == "规范正文"

    def test_entry_start_prefers_start_then_ts(self):
        assert entry_start({"start": 1.5, "ts": 9}) == 1.5
        assert entry_start({"ts": 9}) == 9.0
        assert entry_start({}) is None

    def test_entry_start_rejects_unusable_values(self):
        for bad in ("abc", True, float("nan"), float("inf")):
            assert entry_start({"start": bad}) is None

    def test_entry_end_missing_is_none(self):
        assert entry_end({"start": 1.0}) is None
        assert entry_end({"end": 2}) == 2.0

    def test_entry_speaker_blank_becomes_unknown(self):
        assert entry_speaker({"speaker": "  王天志 "}) == "王天志"
        assert entry_speaker({"speaker": "   "}) == "未知"
        assert entry_speaker({}) == "未知"
        assert entry_speaker({"speaker": 123}) == "未知"

    def test_readers_tolerate_non_dict(self):
        for bad in (None, "x", [], 3):
            assert entry_text(bad) == ""
            assert polished_entry_text(bad) == ""
            assert entry_start(bad) is None
            assert entry_end(bad) is None
            assert entry_speaker(bad) == "未知"


class TestNormalize:
    def test_raw_drops_legacy_keys_and_keeps_text(self):
        out = normalize_raw_transcript([RAW_WITH_POLISHED_COPY])[0]
        assert out["text"] == "原始转写"
        assert out["start"] == 1.0 and isinstance(out["start"], float)
        assert out["end"] == 2.0
        assert out["speaker"] == "王天志"
        assert out["speaker_label"] == "speaker_0"
        assert "text_polished" not in out and "ts" not in out

    def test_polished_promotes_text_polished(self):
        """会议 85 形状：归一后正文必须在 `text` 键下（事故回归）。"""
        out = normalize_polished_transcript([M85_POLISHED])[0]
        assert out["text"] == "好，那我就开始讲了。"
        assert out["speaker"] == "徐佳乐"
        assert out["start"] == 0.0 and out["end"] == 4.0
        assert out["speaker_label"] == "speaker_0"
        assert "text_polished" not in out

    def test_ts_becomes_start(self):
        out = normalize_raw_transcript([{"speaker": "张三", "text": "只有 ts", "ts": 3.5}])[0]
        assert out["start"] == 3.5
        assert out["end"] is None
        assert "ts" not in out

    def test_canonical_keys_always_present(self):
        samples = [
            {"speaker": "A", "text": "x", "start": 0, "end": 1},
            {"speaker": "A", "text": "x", "ts": 0},
            {"speaker": "A", "text": "x"},
            {"text_polished": "x"},
            {},
            "不是 dict",
            None,
        ]
        for sample in samples:
            for entries in (
                normalize_raw_transcript([sample]),
                normalize_polished_transcript([sample]),
            ):
                if not entries:  # 非 dict 条目被丢弃
                    continue
                assert {"speaker", "text", "start", "end"} <= set(entries[0])

    def test_non_list_returns_empty(self):
        assert normalize_raw_transcript(None) == []
        assert normalize_polished_transcript("字符串") == []

    def test_non_dict_entries_dropped(self):
        out = normalize_raw_transcript([{"speaker": "A", "text": "x"}, "坏条目", None, 3])
        assert len(out) == 1

    def test_extras_preserved(self):
        seg = {"speaker": "A", "text": "x", "start": 0, "end": 1,
               "cluster_id": 7, "time_precision": "clip", "removed": True}
        out = normalize_raw_transcript([seg])[0]
        assert out["cluster_id"] == 7
        assert out["time_precision"] == "clip"
        assert out["removed"] is True

    def test_idempotent(self):
        for sample in (RAW_WITH_POLISHED_COPY, M85_POLISHED,
                       {"speaker": "A", "text": "x", "ts": 2.0}):
            once_r = normalize_raw_transcript([sample])
            assert normalize_raw_transcript(once_r) == once_r
            once_p = normalize_polished_transcript([sample])
            assert normalize_polished_transcript(once_p) == once_p

    def test_normalization_is_lossless_for_text(self):
        """归一前后正文总字数不变（raw 认 text、polished 认 text_polished 优先）。"""
        raw = [RAW_WITH_POLISHED_COPY] * 3
        pol = [M85_POLISHED] * 3
        assert sum(len(e["text"]) for e in normalize_raw_transcript(raw)) == \
            sum(len(e["text"]) for e in raw)
        assert sum(len(e["text"]) for e in normalize_polished_transcript(pol)) == \
            sum(len(e["text_polished"]) for e in pol)


class TestDisplayEntries:
    def test_prefers_polished(self):
        m = SimpleNamespace(
            transcript=[{"speaker": "A", "text": "原文", "start": 0, "end": 1}],
            transcript_polished=[{"speaker": "A", "text": "润色", "start": 0, "end": 1}],
        )
        assert [e["text"] for e in display_entries(m)] == ["润色"]

    def test_falls_back_to_raw_when_polished_empty(self):
        """回归：重跑路径原先只看 transcript_polished（为空就静默 return）。"""
        m = SimpleNamespace(
            transcript=[{"speaker": "A", "text": "原文", "start": 0, "end": 1}],
            transcript_polished=[],
        )
        assert [e["text"] for e in display_entries(m)] == ["原文"]

    def test_accepts_dict_and_object(self):
        d = {"transcript": [{"speaker": "A", "text": "x"}], "transcript_polished": None}
        assert [e["text"] for e in display_entries(d)] == ["x"]
        assert [e["text"] for e in display_entries(SimpleNamespace(**d))] == ["x"]

    def test_meeting_85_shape_is_readable(self):
        """事故回归：会议 85 的 111 段必须读得到正文，而不是 111 段空串。"""
        m = SimpleNamespace(
            transcript=[{"speaker": "徐佳乐", "text": "好，那我就开始讲了。",
                         "start": 0.0, "end": 4.0}],
            transcript_polished=[dict(M85_POLISHED) for _ in range(111)],
        )
        entries = display_entries(m)
        assert len(entries) == 111
        assert content_chars(entries) == 111 * len("好，那我就开始讲了。")
        assert "徐佳乐: 好，那我就开始讲了。" in format_for_prompt(entries)


class TestPromptAndChars:
    def test_format_for_prompt_shape(self):
        entries = normalize_raw_transcript([
            {"speaker": "王天志", "text": "你好"},
            {"text": "没有说话人"},
        ])
        assert format_for_prompt(entries) == "王天志: 你好\n未知: 没有说话人"

    def test_format_for_prompt_limit(self):
        entries = normalize_raw_transcript(
            [{"speaker": f"S{i}", "text": str(i)} for i in range(5)]
        )
        assert format_for_prompt(entries, limit=2) == "S0: 0\nS1: 1"

    def test_format_for_prompt_tolerates_non_list(self):
        assert format_for_prompt(None) == ""

    def test_content_chars_counts_stripped_text(self):
        assert content_chars([{"text": "  ab  "}, {"text": ""}, {"text": None}]) == 2

    def test_content_chars_zero_for_label_only_entries(self):
        """只有说话人标签、没有正文的转录 ⇒ 0 字（重跑必须拒绝）。"""
        assert content_chars([{"speaker": "徐佳乐"}, {"speaker": "徐佳乐", "text": "  "}]) == 0


class TestPolishedBuilder:
    def test_overrides_by_index(self):
        raw = [{"speaker": "A", "text": "原一", "start": 0, "end": 1},
               {"speaker": "B", "text": "原二", "start": 1, "end": 2}]
        out = build_polished_entries(raw, {1: "润色二"})
        assert [e["text"] for e in out] == ["原一", "润色二"]
        assert out[1]["speaker"] == "B" and out[1]["start"] == 1.0

    def test_without_overrides_mirrors_raw(self):
        raw = [{"speaker": "A", "text": "原文", "start": 0, "end": 1}]
        out = build_polished_entries(raw)
        assert out == normalize_raw_transcript(raw)

    def test_blank_override_is_ignored(self):
        raw = [{"speaker": "A", "text": "原文"}]
        assert build_polished_entries(raw, {0: ""})[0]["text"] == "原文"

    def test_to_polish_segments_has_ts_key(self):
        """润色服务内部读 `s["ts"]`（另一个形状契约），本函数是它的唯一入口。"""
        segs = to_polish_segments([
            {"speaker": "A", "text": "x", "start": 2.5, "end": 3},
            {"speaker": "B", "text": "y"},
        ])
        assert segs == [
            {"speaker": "A", "text": "x", "ts": 2.5},
            {"speaker": "B", "text": "y", "ts": 0.0},
        ]


class TestDegradedReason:
    def test_decisions_to_zero(self):
        reason = degraded_reason("旧", ["a"], ["决议一"], "新", ["a"], [])
        assert reason and "决议" in reason

    def test_key_points_to_zero(self):
        reason = degraded_reason("旧", ["要点一"], [], "新", [], [])
        assert reason and "要点" in reason

    def test_summary_to_empty(self):
        reason = degraded_reason("旧摘要", [], [], "", [], ["新决议"])
        assert reason and "摘要" in reason

    def test_total_below_half(self):
        reason = degraded_reason("一" * 100, [], [], "一" * 40, [], [])
        assert reason and f"{LOSS_RATIO:.0%}" in reason

    def test_slight_shrink_is_not_degraded(self):
        assert degraded_reason("一" * 100, [], [], "一" * 80, [], []) is None

    def test_no_old_minutes_never_degraded(self):
        assert degraded_reason("", [], [], "", [], []) is None
        assert degraded_reason(None, None, None, "", [], []) is None

    def test_improvement_is_not_degraded(self):
        assert degraded_reason("旧", ["a"], ["b"], "新摘要更长", ["a", "b"], ["b", "c"]) is None

    def test_real_incident_signatures(self):
        """2026-12-04 两场被毁的会议：12 (120/7/5 → 44/3/0)、85 (657/19/6 → 202/3/0)。"""
        assert degraded_reason("摘" * 120, ["要"] * 7, ["决"] * 5,
                               "摘" * 44, ["要"] * 3, []) is not None
        assert degraded_reason("摘" * 657, ["要"] * 19, ["决"] * 6,
                               "摘" * 202, ["要"] * 3, []) is not None


def _meeting(**kw):
    d = dict(
        transcript=[{"speaker": "徐佳乐", "text": "好，那我就开始讲了。", "start": 0.0, "end": 4.0}],
        transcript_polished=None,
        summary="旧摘要" * 10,
        key_points=["旧要点一", "旧要点二", "旧要点三"],
        decisions=["旧决议一", "旧决议二"],
        status="completed",
        error_reason=None,
    )
    d.update(kw)
    return SimpleNamespace(**d)


def _patch_analysis(monkeypatch, result):
    calls = []

    async def fake_analyze(self, transcript_text, speaker_mapping=None):
        calls.append(transcript_text)
        return result

    monkeypatch.setattr(MeetingAnalysisService, "analyze_transcript", fake_analyze)
    return calls


class TestStageAnalysisGuard:
    """`_stage_analysis` 的三道拒写 —— 任何一道命中都不动已有纪要。"""

    async def test_empty_transcript_refuses(self, monkeypatch):
        calls = _patch_analysis(monkeypatch, {"summary": "新", "key_points": [], "decisions": []})
        m = _meeting(transcript=[], transcript_polished=[])
        svc = MeetingReprocessingService(db=None)
        with pytest.raises(ValueError, match="转录为空"):
            await svc._stage_analysis(m)
        assert calls == []
        assert m.summary == "旧摘要" * 10

    async def test_zero_content_refuses_without_calling_llm(self, monkeypatch):
        calls = _patch_analysis(monkeypatch, {"summary": "新", "key_points": [], "decisions": []})
        m = _meeting(transcript_polished=[{"speaker": "徐佳乐", "text_polished": "  "} for _ in range(111)])
        svc = MeetingReprocessingService(db=None)
        with pytest.raises(ValueError, match="0 字"):
            await svc._stage_analysis(m)
        assert calls == []
        assert m.decisions == ["旧决议一", "旧决议二"]

    async def test_meeting_85_shape_feeds_real_text(self, monkeypatch):
        calls = _patch_analysis(monkeypatch, {
            "summary": "新摘要" * 20, "key_points": ["新要点一", "新要点二", "新要点三"],
            "decisions": ["新决议一", "新决议二", "新决议三"],
        })
        m = _meeting(transcript_polished=[dict(M85_POLISHED) for _ in range(3)])
        svc = MeetingReprocessingService(db=None)
        await svc._stage_analysis(m)
        assert len(calls) == 1
        assert calls[0].count("徐佳乐: 好，那我就开始讲了。") == 3
        assert m.decisions == ["新决议一", "新决议二", "新决议三"]

    async def test_llm_failure_keeps_old_minutes(self, monkeypatch):
        _patch_analysis(monkeypatch, {
            "summary": "", "key_points": [], "decisions": [],
            "failure": True, "errors": [{"message": "boom"}],
        })
        m = _meeting()
        svc = MeetingReprocessingService(db=None)
        with pytest.raises(RuntimeError, match="analysis failure"):
            await svc._stage_analysis(m)
        assert m.summary == "旧摘要" * 10
        assert m.key_points == ["旧要点一", "旧要点二", "旧要点三"]
        assert m.status == "completed"

    async def test_degraded_result_keeps_old_minutes(self, monkeypatch):
        _patch_analysis(monkeypatch, {"summary": "新摘要", "key_points": ["新要点一"], "decisions": []})
        m = _meeting()
        svc = MeetingReprocessingService(db=None)
        with pytest.raises(RuntimeError, match="analysis_degraded"):
            await svc._stage_analysis(m)
        assert m.summary == "旧摘要" * 10
        assert m.decisions == ["旧决议一", "旧决议二"]

    async def test_degraded_allowed_with_explicit_flag(self, monkeypatch):
        _patch_analysis(monkeypatch, {"summary": "新摘要", "key_points": ["新要点一"], "decisions": []})
        m = _meeting()
        svc = MeetingReprocessingService(db=None)
        await svc._stage_analysis(m, allow_degraded=True)
        assert m.summary == "新摘要"
        assert m.decisions == []

    async def test_normal_result_is_written(self, monkeypatch):
        _patch_analysis(monkeypatch, {
            "summary": "新摘要" * 20,
            "key_points": ["新要点一", "新要点二", "新要点三"],
            "decisions": ["新决议一", "新决议二", "新决议三"],
        })
        m = _meeting(status="error", error_reason="旧错误")
        svc = MeetingReprocessingService(db=None)
        await svc._stage_analysis(m)
        assert m.summary == "新摘要" * 20
        assert m.status == "completed" and m.error_reason is None


# 消费方里**不允许**再直接读历史别名键（规则 1）。
# 新增消费方时把它加进这个列表 —— 否则形状漂移会静默回来。
_CONSUMERS = [
    "app/services/meeting_reprocessing_service.py",
    "app/services/meeting_quality_service.py",
    "app/services/meeting_chunk_service.py",
    "app/services/meeting_service.py",
    "app/services/speaker_adjudication_service.py",
    "app/services/low_occupancy_filter.py",
    "app/services/cluster_naming_service.py",
    "app/services/meeting_analysis_service.py",
    "app/services/post_meeting_tasks.py",
    "app/agent/tools/meeting_tools.py",
    # 2026-12-04 第二轮：API 层与脚本层的读方也必须走形状权威
    "app/api/v1/meeting.py",
    "app/api/v1/voice.py",
    "app/services/voiceprint_service.py",
    "scripts/reprocess_meeting.py",
    "scripts/voiceprint/fill_gap2.py",
    "scripts/voiceprint/fix_meeting_speakers.py",
    "scripts/consistency_filter_v2.py",
    "scripts/prepare_asr_finetune_data_db.py",
    "scripts/export_meeting_minutes.py",
]
_LEGACY_KEYS = {"text_polished", "ts"}


class TestNoDirectLegacyKeyReads:
    @pytest.mark.parametrize("rel_path", _CONSUMERS)
    def test_consumer_does_not_read_legacy_keys(self, rel_path):
        tree = ast.parse((REPO_ROOT / rel_path).read_text(encoding="utf-8"))
        offenders = []
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "get" and node.args
                    and isinstance(node.args[0], ast.Constant)
                    and node.args[0].value in _LEGACY_KEYS):
                offenders.append(f"line {node.lineno}: .get({node.args[0].value!r})")
            if (isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant)
                    and node.slice.value in _LEGACY_KEYS):
                offenders.append(f"line {node.lineno}: [{node.slice.value!r}]")
        assert not offenders, f"{rel_path} 直接读历史别名键: {offenders}"

    def test_owner_module_still_knows_the_aliases(self):
        """守卫的反面：别名必须在唯一权威里被识别（否则历史数据读不出来）。"""
        from app.services import meeting_transcript as mt
        assert mt._LEGACY_KEYS == ("text_polished", "ts")
        assert mt._RAW_TEXT_KEYS[0] == "text"
        assert mt._POLISHED_TEXT_KEYS[0] == "text_polished"


# ============================================================================
# 纪要三字段的唯一写入者（2026-12-04 收拢）
# ============================================================================
class TestApplyMinutes:
    """`apply_minutes` 是 summary/key_points/decisions 的唯一写入者。"""

    def _m(self, **kw):
        return SimpleNamespace(
            summary="旧摘要" * 10,
            key_points=["旧要点一", "旧要点二", "旧要点三"],
            decisions=["旧决议一", "旧决议二"],
            **kw,
        )

    def test_writes_all_three_fields_together(self):
        m = self._m()
        new_summary = "新摘要" * 10
        apply_minutes(m, {"summary": new_summary,
                         "key_points": ["新要点一", "新要点二", "新要点三"],
                         "decisions": ["新决议一", "新决议二"]})
        assert m.summary == new_summary
        assert m.key_points == ["新要点一", "新要点二", "新要点三"]
        assert m.decisions == ["新决议一", "新决议二"]

    def test_llm_failure_refuses_and_touches_nothing(self):
        m = self._m()
        with pytest.raises(MinutesRefused, match="analysis failure"):
            apply_minutes(m, {"summary": "", "key_points": [], "decisions": [],
                              "failure": True, "errors": [{"message": "boom"}]})
        assert m.summary == "旧摘要" * 10
        assert m.key_points == ["旧要点一", "旧要点二", "旧要点三"]
        assert m.decisions == ["旧决议一", "旧决议二"]

    def test_non_dict_analysis_refuses(self):
        m = self._m()
        with pytest.raises(MinutesRefused):
            apply_minutes(m, None)
        assert m.decisions == ["旧决议一", "旧决议二"]

    def test_degraded_refuses_and_touches_nothing(self):
        m = self._m()
        with pytest.raises(MinutesRefused, match="analysis_degraded"):
            apply_minutes(m, {"summary": "新摘要", "key_points": ["新要点"], "decisions": []})
        assert m.summary == "旧摘要" * 10
        assert m.decisions == ["旧决议一", "旧决议二"]

    def test_allow_degraded_writes(self):
        m = self._m()
        apply_minutes(m, {"summary": "新摘要", "key_points": ["新要点"], "decisions": []},
                      allow_degraded=True)
        assert m.summary == "新摘要" and m.decisions == []

    def test_first_time_meeting_is_never_refused(self):
        """新会议没有旧纪要 ⇒ 守卫恒不触发（否则原始流水线会被自己拦死）。"""
        m = SimpleNamespace(summary=None, key_points=None, decisions=None)
        apply_minutes(m, {"summary": "短", "key_points": [], "decisions": []})
        assert m.summary == "短" and m.key_points == [] and m.decisions == []

    def test_transform_applied_before_guard(self):
        """守卫判定必须用纠错**之后**的值 —— 否则写进去的和判定的不是同一份。"""
        m = self._m()
        with pytest.raises(MinutesRefused):
            apply_minutes(
                m, {"summary": "小七助手主持", "key_points": ["【小七助手】汇报"], "decisions": []},
                transform=lambda t: t.replace("小七助手", "小气助手"),
            )
        # 纠错后要点仍在，但决议归零 ⇒ 仍被拒；且旧纪要一个字没动
        assert m.key_points == ["旧要点一", "旧要点二", "旧要点三"]

    def test_transform_result_is_what_gets_written(self):
        m = SimpleNamespace(summary=None, key_points=None, decisions=None)
        apply_minutes(m, {"summary": "小七助手", "key_points": ["小七助手说"], "decisions": ["小七助手定"]},
                      transform=lambda t: t.replace("小七助手", "小气助手"))
        assert m.summary == "小气助手"
        assert m.key_points == ["小气助手说"]
        assert m.decisions == ["小气助手定"]


class TestClearAndRenameMinutes:
    def test_clear_writes_none_not_empty(self):
        """「没有纪要」与「有纪要但没有决议」在库里必须能分开。"""
        m = SimpleNamespace(summary="旧", key_points=["a"], decisions=["b"])
        clear_minutes(m)
        assert m.summary is None and m.key_points is None and m.decisions is None

    def test_rename_replaces_everywhere_and_counts(self):
        m = SimpleNamespace(
            summary="蒋芦笛汇报，蒋芦笛补充",
            key_points=["【蒋芦笛】第一段", "无关"],
            decisions=["【蒋芦笛】决定"],
        )
        changed = rename_in_minutes(m, "蒋芦笛", "刘子煜")
        assert changed == {"summary": 2, "key_points": 1, "decisions": 1}
        assert m.summary == "刘子煜汇报，刘子煜补充"
        assert m.key_points == ["【刘子煜】第一段", "无关"]
        assert m.decisions == ["【刘子煜】决定"]

    def test_rename_rejects_empty_arguments(self):
        m = SimpleNamespace(summary="x", key_points=[], decisions=[])
        with pytest.raises(ValueError):
            rename_in_minutes(m, "", "新")


_MINUTES_OWNER = "app/services/meeting_minutes.py"
_MINUTES_FIELDS = {"key_points", "decisions"}
# summary 是通用属性名（知识库 / 论文 / 任务都有），只对会议对象变量名设防
_SUMMARY_ROOTS = {"meeting", "m", "m2", "meeting_obj"}


def _py_files(root: Path):
    for base in ("app", "scripts"):
        for path in sorted((root / base).rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            yield path


class TestMinutesSingleWriterAst:
    def test_only_owner_module_writes_minutes_fields(self):
        """`app/` + `scripts/` 里除 meeting_minutes 外不得给纪要三字段赋值。

        2026-12-04 实测的越权写入方：`generate-minutes` 端点（LLM 失败也写空）、
        `post_meeting_tasks`（失败时主动清空已有纪要）、`reprocess_meeting.regen_summary`
        （自调 LLM、无退化守卫）、`recover_meeting_audio`（重置场景，应走 clear_minutes）。
        """
        offenders = []
        for path in _py_files(REPO_ROOT):
            rel = path.relative_to(REPO_ROOT).as_posix()
            if rel == _MINUTES_OWNER:
                continue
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
                    if isinstance(t, ast.Attribute):
                        if t.attr in _MINUTES_FIELDS:
                            offenders.append(f"{rel}:{node.lineno} .{t.attr} = ...")
                        elif (t.attr == "summary" and isinstance(t.value, ast.Name)
                              and t.value.id in _SUMMARY_ROOTS):
                            offenders.append(f"{rel}:{node.lineno} .{t.attr} = ...")
                    elif (isinstance(t, ast.Subscript)
                          and isinstance(t.slice, ast.Constant)
                          and t.slice.value in _MINUTES_FIELDS | {"summary"}):
                        offenders.append(f"{rel}:{node.lineno} [{t.slice.value!r}] = ...")
                if (isinstance(node, ast.Call)
                        and isinstance(node.func, ast.Name)
                        and node.func.id == "setattr"
                        and len(node.args) >= 2
                        and isinstance(node.args[1], ast.Constant)
                        and node.args[1].value in _MINUTES_FIELDS | {"summary"}):
                    offenders.append(f"{rel}:{node.lineno} setattr(..., {node.args[1].value!r}, ...)")
        assert not offenders, "纪要字段被非所有者写入:\n" + "\n".join(offenders)

    def test_owner_module_still_writes_all_three(self):
        tree = ast.parse((REPO_ROOT / _MINUTES_OWNER).read_text(encoding="utf-8-sig"))
        written = {
            t.attr
            for node in ast.walk(tree) if isinstance(node, ast.Assign)
            for t in node.targets if isinstance(t, ast.Attribute)
        }
        assert {"summary", "key_points", "decisions"} <= written


class TestSummaryContract:
    """2026-12-18：summary 必须是 3-6 句、<=300 字的概述，细节归要点/决议。"""

    def test_short_compliant_summary_unchanged(self):
        text = (
            "本次例会讨论了气泡实验。"
            "张宏魁汇报了进展。"
            "王天志确定了下一步补做实验。"
        )
        assert contract_summary(text) == text
        assert summary_contract_violation(text) is None

    def test_2000_char_summary_is_compressed(self):
        text = "".join(f"第{i}句讨论了纳米气泡实验的不同细节。" for i in range(45))
        result = contract_summary(text)
        assert len(result) <= SUMMARY_MAX_CHARS
        assert result.startswith(text[:12])
        assert 3 <= len(result.split("。")) - 1 <= 6
        assert summary_contract_violation(result) is None

    def test_long_summary_keeps_conclusion_sentence(self):
        sentences = [
            "本次组会围绕纳米气泡实验展开。",
            *[f"第{i}句补充了实验配置和过程细节。" for i in range(40)],
            "下一步由王天志统一图表表达并整理投稿材料。",
        ]
        result = contract_summary("".join(sentences))
        assert len(result) <= SUMMARY_MAX_CHARS
        assert result.endswith(sentences[-1])
        assert 3 <= len(result.split("。")) - 1 <= 6

    def test_apply_minutes_enforces_contract(self):
        meeting = SimpleNamespace(summary="", key_points=[], decisions=[])
        analysis = {
            "summary": "".join(f"第{i}句讨论了实验细节。" for i in range(45)),
            "key_points": ["【王天志】补做实验"],
            "decisions": ["【全组】下周提交结果"],
        }
        apply_minutes(meeting, analysis)
        assert len(meeting.summary) <= SUMMARY_MAX_CHARS
        assert summary_contract_violation(meeting.summary) is None
        assert meeting.key_points == ["【王天志】补做实验"]
