"""asr_filters 的回归测试（2026-12-05）

## 守什么

`app/voice/asr_filters.py` 里两处「去标点」的字符类原先各写一遍，且把全角引号
`“ ” ‘ ’` 写成了 **ASCII** 引号 —— 在 `r"..."` 字符串里 `"` 直接结束字符串，于是整段
被解析成三个字面量拼接、第三个不是 raw。结果**全角引号从未被纳入字符类**：

| 输入 | 修复前 | 修复后 |
|---|---|---|
| `_is_repetitive_text("“哈哈哈哈”")` | `False`（重复文本被放行） | `True` |
| `apply_7_layers("“嗯”")` | 原样返回（短噪音被放行） | `""` |

该缺陷自首个提交 `1ca0240cc`（2026-06-30）起就在，全仓此前**零测试**。
`apply_7_layers` 由 `app/voice/asr.py` 在 ASR 回退路径上逐段调用。

## 结构守卫

三个消费点（`_is_repetitive_text` / `_is_alphanumeric_run` / `apply_7_layers`）
必须共用同一个字符集常量 —— 各写一遍正是当初漂移的成因。
这条守卫在 2026-12-05 首次运行时**当场抓到了第三处**内联字符类
（`_is_alphanumeric_run`，它漏了全角括号 ⇒ `（G6）` 被误判成幻觉串）。
"""
from __future__ import annotations

import ast
from pathlib import Path

from app.voice.asr_filters import (
    _PUNCT_CHARS,
    _is_alphanumeric_run,
    _is_repetitive_text,
    apply_7_layers,
    strip_all_tags,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC = REPO_ROOT / "app" / "voice" / "asr_filters.py"


# ============================================================================
# 行为：全角引号必须被当作标点剥掉
# ============================================================================


class TestFullWidthQuotesArePunctuation:
    def test_repetitive_text_wrapped_in_full_width_quotes(self):
        """`“哈哈哈哈”` 剥掉引号后是 4 个相同字 ⇒ 重复文本。"""
        assert _is_repetitive_text("哈哈哈哈") is True
        assert _is_repetitive_text("“哈哈哈哈”") is True
        assert _is_repetitive_text("‘哈哈哈哈’") is True

    def test_apply_7_layers_drops_quoted_repetition(self):
        """第 5 层：带全角引号的重复文本必须被过滤成空串。"""
        assert apply_7_layers("哈哈哈哈") == ""
        assert apply_7_layers("“哈哈哈哈”") == ""
        assert apply_7_layers("“哈哈哈哈”。") == ""

    def test_apply_7_layers_drops_quoted_short_noise(self):
        """第 4 层：`“嗯”` 剥掉引号后只剩 1 个字 ⇒ 短噪音。"""
        assert apply_7_layers("嗯") == ""
        assert apply_7_layers("“嗯”") == ""
        assert apply_7_layers("‘哦’") == ""

    def test_normal_sentence_with_quotes_survives(self):
        """带引号的正常句子不能被误杀（引号只是标点，不是内容）。"""
        text = "他说这个方案“可行”，我们下周再讨论细节。"
        assert apply_7_layers(text) == text
        assert _is_repetitive_text(text) is False

    def test_all_full_width_quote_chars_in_charset(self):
        for ch in "“”‘’":
            assert ch in _PUNCT_CHARS, f"{ch!r} 必须在去标点字符集里"


# ============================================================================
# 行为：既有 7 层不能被这次修复弄坏
# ============================================================================


class TestExistingLayersStillWork:
    def test_strong_hallucination(self):
        assert apply_7_layers("感谢观看") == ""
        assert apply_7_layers("谢谢收看") == ""

    def test_weak_hallucination_only_on_low_energy(self):
        # 高能量（默认 audio_rms=1.0）不过滤
        assert apply_7_layers("测试") == "测试"
        # 低能量才过滤
        assert apply_7_layers("测试", audio_rms=0.01) == ""

    def test_short_segment_is_noise(self):
        assert apply_7_layers("好的", segment_duration_sec=0.1) == ""

    def test_alphanumeric_run(self):
        assert apply_7_layers("G6G7G10G11") == ""

    def test_alphanumeric_run_does_not_flag_full_width_parentheses(self):
        """`（G6）` 是被全角括号包住的短编号，不是幻觉串。

        旧的内联字符类漏了 `（）` ⇒ 旧实现返回 True（假阳性）。改用共享字符集后
        不再被误杀 —— 这是修 bug，不是回归（2026-12-05 逐样本对比确认）。
        """
        assert _is_alphanumeric_run("（G6）") is False
        assert _is_alphanumeric_run("G6G7G10G11") is True
        assert _is_alphanumeric_run("哈哈哈哈") is False

    def test_tag_stripping(self):
        assert strip_all_tags("<|zh|><|NEUTRAL|>你好<|BGM|>") == "你好"
        assert apply_7_layers("<|zh|><|HAPPY|>今天开会讨论进度") == "今天开会讨论进度"

    def test_empty(self):
        assert apply_7_layers("") == ""
        assert apply_7_layers(None) == ""


# ============================================================================
# 结构守卫：字符类只有一个来源
# ============================================================================


def test_punct_charset_has_single_source():
    """模块里除 `_PUNCT_CHARS` 外，不得再出现内联的中文标点字符类字面量。

    判据用 AST 扫字符串常量（不是 grep —— 注释里谈论它会造成假阳性，类 20.225）。
    """
    tree = ast.parse(SRC.read_text(encoding="utf-8"))
    inline = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
            continue
        v = node.value
        # 形如 `[<中文标点>...]` 的正则字符类字面量
        if v.startswith("[") and "，" in v and "！" in v:
            inline.append((node.lineno, v[:40]))
    assert not inline, (
        f"asr_filters.py:{inline} 出现内联的中文标点字符类 —— "
        "两个消费点必须共用 _PUNCT_CHARS / _PUNCT_RE / _PUNCT_WS_RE"
    )


def test_both_consumers_use_the_shared_patterns():
    """三个消费点都必须调共享的预编译 pattern（第三个是 2026-12-05 守卫抓出来的）。"""
    tree = ast.parse(SRC.read_text(encoding="utf-8"))
    for fn_name, expected in (
        ("_is_repetitive_text", "_PUNCT_RE"),
        ("_is_alphanumeric_run", "_PUNCT_WS_RE"),
        ("apply_7_layers", "_PUNCT_WS_RE"),
    ):
        fn = next(
            n for n in ast.walk(tree)
            if isinstance(n, ast.FunctionDef) and n.name == fn_name
        )
        used = {
            n.value.id
            for n in ast.walk(fn)
            if isinstance(n, ast.Attribute)
            and n.attr == "sub"
            and isinstance(n.value, ast.Name)
        }
        assert expected in used, f"{fn_name} 必须用 {expected}.sub(...)，实际 {used}"
        # 不得再直接调 re.sub
        direct = [
            n.lineno for n in ast.walk(fn)
            if isinstance(n, ast.Attribute) and n.attr == "sub"
            and isinstance(n.value, ast.Name) and n.value.id == "re"
        ]
        assert not direct, f"{fn_name}:{direct} 仍在用 re.sub —— 改用共享的预编译 pattern"
