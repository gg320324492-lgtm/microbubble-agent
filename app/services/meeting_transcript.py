"""会议转录条目的**唯一形状权威**（single owner）。

为什么需要（2026-12-04 事故）
------------------------------
`meetings.transcript` / `meetings.transcript_polished` 是 JSON 列，**没有 schema**，
历史上多个写入方各写各的形状。全库普查（44 场有转录的会议）实测到
**7 种 raw 形状 / 4 种 polished 形状**：

| 字段 | 条目键集合 | 会议数 |
|---|---|---|
| transcript | end,speaker,speaker_label,start,text | 20 |
| transcript | speaker,text,ts | 10 |
| transcript | end,speaker,speaker_label,start,text,text_polished | 5 |
| transcript | end,speaker,speaker_label,start,text,time_precision | 4 |
| transcript | speaker,text | 3 |
| transcript | end,speaker,start,text,ts | 1 |
| transcript | cluster_id,end,speaker,speaker_label,start,text | 1 |
| transcript_polished | speaker,text,ts | 40 |
| transcript_polished | cluster_id,end,speaker,speaker_label,start,text,text_polished | 1 |
| transcript_polished | end,speaker,speaker_label,start,text_polished | 1 |
| transcript_polished | speaker,text | 1 |

后果不是报错而是**静默读到空** —— 读方写死 `seg.get("text", "")`，而会议 85 的
polished 条目只有 `text_polished` 键 ⇒ 111 段全部读成空串 ⇒ 重跑 `analysis` 时
LLM 收到的是「徐佳乐: \\n徐佳乐: \\n…」，于是纪要变成「转录里没有可识别的发言正文」，
并**覆盖掉**了原本完好的纪要（657 字 / 19 要点 / 6 决议 → 202 字 / 3 要点 / 0 决议）。
前端同样中招：会议 85 详情页的转录正文全是空行。

规则
----
1. **读**：任何读转录条目的代码都走本模块的 `entry_*` / `normalize_*` / `display_entries`，
   **不得**直接 `seg.get("text")` / `seg["ts"]`。
2. **写**：任何写 `transcript` / `transcript_polished` 的代码都产出**规范形状**
   （`normalize_raw_transcript` / `build_polished_entries`），不得自造键名。
3. **规范形状**（raw 与 polished 相同）::

       {"speaker": str, "text": str, "start": float|None, "end": float|None}

   其余键（`speaker_label` / `cluster_id` / `time_precision` / `removed` …）原样保留。

历史别名（只在本模块内识别；读出后一律落到规范键，**不再写回**）
------------------------------------------------------------------
* `text_polished` —— 润色正文。在 raw 条目里它是「润色副本」（实测 5 场会议的 raw
  同时带 `text` 与 `text_polished`，两者在 29–636 段上不同）；在 polished 条目里
  它可能是**唯一**正文（会议 85）。**因此取正文时 raw 与 polished 的优先级相反**，
  这正是必须显式区分 `normalize_raw_*` 与 `normalize_polished_*` 的原因。
* `ts` —— 段起点（秒），等价于 `start`。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

UNKNOWN_SPEAKER = "未知"

# 取正文的优先级：raw 里 text 是原始转写，polished 里 text_polished 才是润色结果
_RAW_TEXT_KEYS = ("text", "text_polished")
_POLISHED_TEXT_KEYS = ("text_polished", "text")
# 归一后不再保留的历史别名
_LEGACY_KEYS = ("text_polished", "ts")


def _to_seconds(value: Any) -> Optional[float]:
    """把任意值转成秒；转不了就 None（不抛异常 —— 时间戳缺失是常态，不是错误）。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    if seconds != seconds or seconds in (float("inf"), float("-inf")):
        return None
    return seconds


def _first_text(seg: Dict[str, Any], keys: Sequence[str]) -> str:
    """按 keys 顺序取第一个非空白字符串；全都空白时返回第一个字符串值。"""
    for key in keys:
        value = seg.get(key)
        if isinstance(value, str) and value.strip():
            return value
    for key in keys:
        value = seg.get(key)
        if isinstance(value, str):
            return value
    return ""


def entry_text(seg: Any) -> str:
    """条目正文，**raw 语义**（`text` 优先，回退 `text_polished`）。

    对已归一的条目（规范形状只有 `text`）与 raw 条目都正确；
    **未归一的 polished 条目**请用 `polished_entry_text` 或先 `normalize_polished_transcript`。
    """
    if not isinstance(seg, dict):
        return ""
    return _first_text(seg, _RAW_TEXT_KEYS)


def polished_entry_text(seg: Any) -> str:
    """条目正文，**polished 语义**（`text_polished` 优先，回退 `text`）。"""
    if not isinstance(seg, dict):
        return ""
    return _first_text(seg, _POLISHED_TEXT_KEYS)


def entry_speaker(seg: Any) -> str:
    """发言人显示名；缺失/空白统一为 `未知`（不返回 None / 空串，避免下游再兜底）。"""
    if not isinstance(seg, dict):
        return UNKNOWN_SPEAKER
    value = seg.get("speaker")
    if isinstance(value, str) and value.strip():
        return value.strip()
    return UNKNOWN_SPEAKER


def entry_start(seg: Any) -> Optional[float]:
    """段起点（秒）：`start` 优先，回退历史别名 `ts`。"""
    if not isinstance(seg, dict):
        return None
    seconds = _to_seconds(seg.get("start"))
    if seconds is not None:
        return seconds
    return _to_seconds(seg.get("ts"))


def entry_end(seg: Any) -> Optional[float]:
    """段终点（秒）；没有就是 None（polished 历史形状里通常没有）。"""
    if not isinstance(seg, dict):
        return None
    return _to_seconds(seg.get("end"))


def _normalize(seg: Any, text_keys: Sequence[str]) -> Dict[str, Any]:
    if not isinstance(seg, dict):
        return {"speaker": UNKNOWN_SPEAKER, "text": "", "start": None, "end": None}
    out: Dict[str, Any] = {
        "speaker": entry_speaker(seg),
        "text": _first_text(seg, text_keys),
        "start": entry_start(seg),
        "end": entry_end(seg),
    }
    for key, value in seg.items():
        if key not in out and key not in _LEGACY_KEYS:
            out[key] = value
    return out


def normalize_raw_entry(seg: Any) -> Dict[str, Any]:
    """把一条 raw 转录条目归一成规范形状。"""
    return _normalize(seg, _RAW_TEXT_KEYS)


def normalize_polished_entry(seg: Any) -> Dict[str, Any]:
    """把一条 polished 转录条目归一成规范形状。"""
    return _normalize(seg, _POLISHED_TEXT_KEYS)


def normalize_raw_transcript(entries: Any) -> List[Dict[str, Any]]:
    """归一整个 raw 转录列表；非 list / 非 dict 条目直接丢弃。"""
    if not isinstance(entries, list):
        return []
    return [normalize_raw_entry(e) for e in entries if isinstance(e, dict)]


def normalize_polished_transcript(entries: Any) -> List[Dict[str, Any]]:
    """归一整个 polished 转录列表；非 list / 非 dict 条目直接丢弃。"""
    if not isinstance(entries, list):
        return []
    return [normalize_polished_entry(e) for e in entries if isinstance(e, dict)]


def _field(obj: Any, name: str) -> Any:
    if isinstance(obj, dict):
        return obj.get(name)
    return getattr(obj, name, None)


def display_entries(meeting: Any) -> List[Dict[str, Any]]:
    """会议「给人看 / 给 LLM 看」的转录：polished 优先，为空回退 raw。

    两条来源**各自按自己的语义**归一（raw 取 `text`、polished 取 `text_polished`），
    所以调用方永远拿到同一种规范形状 —— 无论库里存的是哪一种历史形状。

    `meeting` 可以是 ORM 对象或 dict。
    """
    polished = _field(meeting, "transcript_polished")
    if isinstance(polished, list) and polished:
        return normalize_polished_transcript(polished)
    return normalize_raw_transcript(_field(meeting, "transcript"))


def format_for_prompt(entries: Any, *, limit: Optional[int] = None) -> str:
    """把**已归一**的条目拼成 `说话人: 正文` 的纯文本（LLM / 标题生成用）。

    `limit` 只取前 N 段（标题生成用前 200 段）。
    """
    if not isinstance(entries, list):
        return ""
    selected = entries if limit is None else entries[:limit]
    return "\n".join(
        f"{entry_speaker(e)}: {entry_text(e)}" for e in selected if isinstance(e, dict)
    )


def content_chars(entries: Any) -> int:
    """条目的正文总字数（去空白后）—— 用来判「转录有没有内容」。"""
    if not isinstance(entries, list):
        return 0
    return sum(len(entry_text(e).strip()) for e in entries if isinstance(e, dict))


def build_polished_entries(
    raw_entries: Any,
    polished_texts: Optional[Dict[int, str]] = None,
) -> List[Dict[str, Any]]:
    """由 raw 条目 + 逐段润色文本构造规范 polished 条目（**唯一合法的 polished 写入形状**）。

    `polished_texts` 是 `{raw 下标: 润色后正文}`；缺省段落沿用 raw 正文。
    不再往 raw 条目里塞 `text_polished` —— 润色正文只存在于 `transcript_polished`。
    """
    overrides = polished_texts or {}
    out: List[Dict[str, Any]] = []
    for i, seg in enumerate(raw_entries or []):
        entry = normalize_raw_entry(seg)
        override = overrides.get(i)
        if isinstance(override, str) and override:
            entry["text"] = override
        out.append(entry)
    return out


def to_polish_segments(raw_entries: Any) -> List[Dict[str, Any]]:
    """`meeting_ai_polish.polish_segments_batched` 的入参形状（它内部读 `s["ts"]`）。

    润色服务是**另一个形状契约**（speaker/text/ts），本函数是它的唯一入口。
    """
    return [
        {"speaker": entry_speaker(e), "text": entry_text(e), "ts": entry_start(e) or 0.0}
        for e in (raw_entries or [])
        if isinstance(e, dict)
    ]
