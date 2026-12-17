"""会议纪要（summary / key_points / decisions）的**覆盖守卫**。

为什么需要（2026-12-04 事故）
------------------------------
重跑 `analysis` 阶段会**无条件覆盖**已有纪要。实测重生成 3 场会议时，
12 与 85 的新纪要退化（决议 5→0 / 6→0、要点 7→3 / 19→3），
**旧纪要就此丢失**（只能靠备份表手工恢复）。

⇒ 规则：**任何会覆盖已有纪要的路径，都必须先过 `degraded_reason`**；
判定为退化就**保留旧纪要并失败退出**（fail-loud），不要「先写进去再说」。

判据（按顺序，首个命中即返回）
------------------------------
1. 旧有决议、新决议为 0 → 决议全丢；
2. 旧有要点、新要点为 0 → 要点全丢；
3. 旧摘要非空、新摘要为空 → 摘要全丢；
4. 新纪要总字数 < 旧总字数的 `LOSS_RATIO`（50%）→ 内容腰斩。

前三条是**结构性**判据（整类内容消失），不依赖任何调参；
第四条是粗粒度的兜底线 —— LLM 输出天然有波动，轻微变短不算退化。

守卫故意**偏向保留旧内容**：宁可这次重跑失败让人来看，也不要静默毁掉纪要。
确实需要接受更短的纪要时，调用方必须显式传 `allow_degraded=True`。
"""
from __future__ import annotations

import re
from typing import Any, Callable, Optional, Sequence

LOSS_RATIO = 0.5
SUMMARY_MAX_CHARS = 300
SUMMARY_MIN_SENTENCES = 3
SUMMARY_MAX_SENTENCES = 6


def _split_sentences(text: str) -> list[str]:
    """按中文句末标点切句；没有句号时按逗号/分号兜底，不截断半个句子。"""
    parts = re.split(r"(?<=[。！？!?；;])\s*", text.strip())
    parts = [p.strip() for p in parts if p.strip()]
    if len(parts) > 1:
        return parts
    parts = re.split(r"(?<=[，,])\s*", text.strip())
    return [p.strip() for p in parts if p.strip()] or ([text.strip()] if text.strip() else [])


def _is_complete_sentence(sentence: str) -> bool:
    return sentence.endswith(("。", "！", "？", "!", "?", "；", ";"))


def _is_opening_template(sentence: str) -> bool:
    return sentence.startswith((
        "本次例会围绕", "本次课题组例会围绕", "本次组会围绕", "本次会议围绕",
    ))


def _is_closing_sentence(sentence: str) -> bool:
    return any(marker in sentence for marker in (
        "下一步", "后续", "会议形成", "总体判断", "结论", "要求", "决定",
    ))


def _informative_sentence(sentence: str) -> bool:
    return any(marker in sentence for marker in (
        "汇报", "讨论", "指出", "认为", "判断", "明确", "分析", "确定",
    ))


def contract_summary(text: Any, *, allow_empty: bool = False) -> str:
    """把会议摘要收敛成 3–6 句、<=300 字的**概述**。

    细节属于 key_points / decisions；本函数只做确定性句子级压缩，
    不在句中硬截断，也不重排原文顺序。长摘要按「背景首句 + 汇报/讨论
    中段 + 后续收束句」取句，跳过重复的开头模板和被截断的半句话。
    """
    raw = str(text or "").strip()
    if not raw:
        if allow_empty:
            return ""
        raise MinutesRefused("摘要不能为空")
    raw = re.sub(r"^摘要[:：]\s*", "", raw)
    raw = re.sub(r"```.*?```", "", raw, flags=re.S).strip()
    raw = re.sub(r"[ \t]+", " ", raw)
    sentences = _split_sentences(raw)
    if not sentences:
        raise MinutesRefused("摘要没有可切分的句子")

    total_chars = sum(len(s) for s in sentences)
    if len(sentences) <= SUMMARY_MAX_SENTENCES and total_chars <= SUMMARY_MAX_CHARS:
        return "".join(sentences).strip()

    budget = SUMMARY_MAX_CHARS - 1
    first = sentences[0]
    if len(first) > budget:
        raise MinutesRefused("摘要首句过长，无法压到 300 字以内")

    selected = [first]
    selected_chars = len(first)

    # 收束句：优先取靠后的「下一步 / 总体判断 / 要求」完整句，
    # 而不是盲目取最后一段——旧 2000 字回退的末句常常是被截断的半句话。
    closing_index = None
    for i in range(len(sentences) - 1, 0, -1):
        sentence = sentences[i]
        if not _is_complete_sentence(sentence):
            continue
        if (_is_closing_sentence(sentence)
                and selected_chars + len(sentence) <= budget):
            closing_index = i
            break
    if closing_index is None:
        for i in range(len(sentences) - 1, 0, -1):
            sentence = sentences[i]
            if (_is_complete_sentence(sentence)
                    and selected_chars + len(sentence) <= budget):
                closing_index = i
                break
    if closing_index is not None:
        selected.append(sentences[closing_index])
        selected_chars += len(sentences[closing_index])

    # 中间按等距位置补汇报/讨论句；重复开头模板和被截断句降权。
    for slot in range(1, SUMMARY_MAX_SENTENCES - len(selected) + 1):
        ideal = slot * (len(sentences) - 1) / SUMMARY_MAX_SENTENCES
        candidates = sorted(
            (
                i for i in range(1, len(sentences) - 1)
                if i != closing_index
                and sentences[i] not in selected
                and _is_complete_sentence(sentences[i])
                and selected_chars + len(sentences[i]) <= budget
            ),
            key=lambda i: (
                _is_opening_template(sentences[i]),
                0 if _informative_sentence(sentences[i]) else 1,
                abs(i - ideal),
                len(sentences[i]),
                i,
            ),
        )
        if not candidates:
            break
        chosen = candidates[0]
        selected.append(sentences[chosen])
        selected_chars += len(sentences[chosen])

    selected.sort(key=lambda sentence: sentences.index(sentence))
    result = "".join(selected).strip().rstrip("；;")
    if result and result[-1] not in "。！？!?":
        result += "。"
    if len(result) > SUMMARY_MAX_CHARS:
        raise MinutesRefused(
            f"摘要无法压到 {SUMMARY_MAX_CHARS} 字以内（当前 {len(result)} 字）"
        )
    return result


def summary_contract_violation(text: Any, *, allow_empty: bool = True) -> Optional[str]:
    """返回摘要违反硬契约的原因；合规时返回 None。

    3-6 句是**生成目标**，不是数据库硬约束；唯一硬契约是
    「不超过 300 字」。手工编辑允许显式清空摘要。
    """
    raw = str(text or "").strip()
    if not raw:
        return None if allow_empty else "摘要不能为空"
    if len(raw) > SUMMARY_MAX_CHARS:
        return f"摘要 {len(raw)} 字，超过 {SUMMARY_MAX_CHARS} 字上限"
    return None


class MinutesRefused(RuntimeError):
    """拒绝覆盖已有纪要 —— **一个字段都不改**，旧纪要保持原样。

    调用方必须把它当成"这次重跑失败"处理（fail-loud），
    而不是"写空/写一半然后继续"。
    """

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _chars(summary: Any, key_points: Any, decisions: Any) -> int:
    total = len((summary or "").strip()) if isinstance(summary, str) else 0
    for item in list(key_points or []) + list(decisions or []):
        total += len(str(item).strip())
    return total


def degraded_reason(
    old_summary: Any,
    old_key_points: Optional[Sequence[Any]],
    old_decisions: Optional[Sequence[Any]],
    new_summary: Any,
    new_key_points: Optional[Sequence[Any]],
    new_decisions: Optional[Sequence[Any]],
) -> Optional[str]:
    """新纪要相对旧纪要是否**实质性退化**；是则返回原因，否则 None。"""
    old_dec, new_dec = list(old_decisions or []), list(new_decisions or [])
    if old_dec and not new_dec:
        return f"决议从 {len(old_dec)} 条变成 0 条"
    old_kp, new_kp = list(old_key_points or []), list(new_key_points or [])
    if old_kp and not new_kp:
        return f"讨论要点从 {len(old_kp)} 条变成 0 条"
    if (old_summary or "").strip() and not (new_summary or "").strip():
        return "摘要变成空"
    old_summary_chars = len(str(old_summary or "").strip())
    new_summary_chars = len(str(new_summary or "").strip())
    # 旧摘要违反契约、新摘要合规时，摘要缩短是修正而不是退化。
    old_summary_ok = 0 < old_summary_chars <= SUMMARY_MAX_CHARS
    new_summary_ok = 0 < new_summary_chars <= SUMMARY_MAX_CHARS
    if old_summary_ok and not new_summary_ok and old_summary_chars > new_summary_chars * 2:
        return f"摘要字数从 {old_summary_chars} 降到 {new_summary_chars}（低于 50%）"
    old_total = _chars(
        "" if not old_summary_ok else old_summary, old_kp, old_dec
    )
    new_total = _chars(
        "" if not new_summary_ok else new_summary, new_kp, new_dec
    )
    if old_total and new_total < old_total * LOSS_RATIO:
        return f"纪要总字数从 {old_total} 降到 {new_total}（低于 {LOSS_RATIO:.0%}）"
    return None


def apply_minutes(
    meeting: Any,
    analysis: Any,
    *,
    allow_degraded: bool = False,
    transform: Optional[Callable[[str], str]] = None,
) -> None:
    """把一次 LLM 分析结果写进会议的纪要三字段 —— **唯一写入者**。

    2026-12-04 收拢：此前 `summary` / `key_points` / `decisions` 有五个写入方
    （重跑服务 / 会议服务 / 原始流水线 / generate-minutes 端点 / 三个脚本），
    其中三个**没有任何守卫**：`generate-minutes` 与 `reprocess_meeting.regen_summary`
    是 LLM 失败也照写，`post_meeting_tasks` 在失败时**主动清空**已有纪要
    （重跑场景下就是毁数据）。只要"多个写入者各自决定怎么写"这个结构不变，
    下一条路径迟早再毁一次纪要。

    本函数是唯一入口，规则只有三条：

    1. **LLM 失败**（``analysis["failure"]``）⇒ 抛 :class:`MinutesRefused`；
    2. **新纪要实质性退化**（:func:`degraded_reason`）⇒ 抛 :class:`MinutesRefused`，
       除非显式 ``allow_degraded=True``；
    3. 否则三字段**一次性写全**（不存在"只写子集"的路径）。

    ``transform`` 用于在写入前对每条文本做确定性纠错（如谐音清洗），
    它必须是无状态的纯函数 —— 守卫判定用的是**纠错之后**的值。

    ⚠️ 调用方必须自己保证"转录正文非空"（空正文时 LLM 只会产出
    「转录里没有可识别的发言正文」这类废话）。本函数看不到转录，无法代判。
    """
    if not isinstance(analysis, dict):
        raise MinutesRefused("analysis failure: 分析结果不是字典（LLM 调用异常）")
    if analysis.get("failure"):
        first = (analysis.get("errors") or [{}])[0]
        raise MinutesRefused(
            "analysis failure: " + str(first.get("message", ""))[:300]
        )

    new_summary = contract_summary(analysis.get("summary"), allow_empty=True)
    new_key_points = [str(x) for x in (analysis.get("key_points") or [])]
    new_decisions = [str(x) for x in (analysis.get("decisions") or [])]
    if transform is not None:
        new_summary = contract_summary(transform(new_summary), allow_empty=True)
        new_key_points = [transform(x) for x in new_key_points]
        new_decisions = [transform(x) for x in new_decisions]

    summary_reason = summary_contract_violation(new_summary)
    if summary_reason:
        raise MinutesRefused(f"summary_contract: {summary_reason}")

    if not allow_degraded:
        reason = degraded_reason(
            getattr(meeting, "summary", None),
            getattr(meeting, "key_points", None),
            getattr(meeting, "decisions", None),
            new_summary, new_key_points, new_decisions,
        )
        if reason:
            raise MinutesRefused(f"analysis_degraded: {reason}")

    meeting.summary = new_summary
    meeting.key_points = new_key_points
    meeting.decisions = new_decisions


def set_summary(meeting: Any, value: Any, *, allow_empty: bool = True) -> None:
    """手工编辑 summary 的唯一写入入口（不改变 key_points / decisions）。

    只做摘要硬契约校验；手工编辑允许显式清空（allow_empty=True）。
    """
    new_summary = contract_summary(value, allow_empty=allow_empty)
    reason = summary_contract_violation(new_summary, allow_empty=allow_empty)
    if reason:
        raise MinutesRefused(f"summary_contract: {reason}")
    meeting.summary = new_summary


def clear_minutes(meeting: Any) -> None:
    """清空纪要三字段 —— 重置会议准备重跑整条流水线时用（如补录音频后重跑）。

    语义是「这场会议现在没有纪要」，所以写 ``None`` 而不是空串 / 空数组
    （空数组与「有纪要但没有决议」在库里长得一样）。
    """
    meeting.summary = None
    meeting.key_points = None
    meeting.decisions = None


def rename_in_minutes(meeting: Any, old: str, new: str) -> dict:
    """把纪要三字段里的 ``old`` 全部替换成 ``new``（**确定性文本替换，不调 LLM**）。

    用于说话人重标之后让纪要里的署名跟上（只改人名，不改内容 ⇒ 不需要退化守卫）。
    返回每个字段的替换处数。
    """
    if not old or not new:
        raise ValueError("old / new 都不能为空")

    def _sub(text: Any) -> tuple:
        s = text if isinstance(text, str) else ("" if text is None else str(text))
        return s.replace(old, new), s.count(old)

    summary, n_s = _sub(getattr(meeting, "summary", None))
    key_points, counts_k = [], []
    for item in list(getattr(meeting, "key_points", None) or []):
        replaced, n = _sub(item)
        key_points.append(replaced)
        counts_k.append(n)
    decisions, counts_d = [], []
    for item in list(getattr(meeting, "decisions", None) or []):
        replaced, n = _sub(item)
        decisions.append(replaced)
        counts_d.append(n)

    meeting.summary = summary or None
    meeting.key_points = key_points
    meeting.decisions = decisions
    return {
        "summary": n_s,
        "key_points": sum(counts_k),
        "decisions": sum(counts_d),
    }
