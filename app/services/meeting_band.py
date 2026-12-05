"""会议时间带聚合 —— 把一场会议的转录压成「可目测的带」。

## 为什么单独成模块

首屏要把一场会议压成一条带：谁在什么时候说话、哪里没转录出来、分片有没有丢、
处理阶段走到哪。这些都是**聚合量**，不能把 2000+ 段整包发给前端再让浏览器算
（实测大会 2963 段）。

## 两条纪律

1. **纯函数**：本模块不碰 DB、不 commit。输入已归一的转录条目，输出可直接 JSON
   化的字典 ⇒ 全部逻辑都能脱库单测。
2. **只呈现识别结果，不含任何人工改写语义**（2026-12-06 用户要求）：没有「已确认 /
   待确认 / 冲突」这类字段，也没有裁决入参。识别出来是什么就是什么。

「空窗」的唯一实现在 :func:`gap_intervals_from_spans`，质量门禁与时间带共用。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

from app.services.meeting_transcript import entry_end, entry_speaker, entry_start, entry_text

#: 默认分箱数。120 是「一场 2 小时的会每秒一格」的量级，桌面 1200px 宽时每格 10px。
DEFAULT_BINS = 120
MIN_BINS = 20
MAX_BINS = 400

#: 「没转录出来」的兜底说话人标签。
UNKNOWN_SPEAKER = "发言人?"

#: 带上画缺口的最小秒数（**严格大于**）。
#: 3 秒在会议里就是正常说话停顿 —— 2026-12-05 实测把阈值设 3s 时，会议 307 的
#: 69 次正常停顿被画成 69 个「洞」，合计 401s（占 6%）却在视觉上铺满整条泳道，
#: 严重夸大问题。10s 以上「有音频但没转录」才值得看。
MIN_DRAWN_GAP_SECONDS = 10.0

#: 「疑似漏抓」的阈值 —— 与 ``meeting_quality_service.THRESHOLDS["max_gap_warn_sec"]``
#: 同源（60s）。带只**报数**，不判 fail：门禁归门禁。
GAP_WARN_SECONDS = 60.0


def clamp_bins(bins: Any) -> int:
    """把请求的 bins 夹到合法区间（非法值一律落回默认，不抛）。"""
    try:
        n = int(bins)
    except (TypeError, ValueError):
        return DEFAULT_BINS
    return max(MIN_BINS, min(MAX_BINS, n))


def resolve_duration(
    entries: Sequence[Dict[str, Any]],
    *,
    media_duration_seconds: Optional[float] = None,
    audio_duration: Optional[float] = None,
) -> float:
    """会议时长（秒）。优先级：媒体真实时长 > 转录最后一段的结束 > 墙钟录音时长。

    墙钟时长（``audio_duration``）是兜底且**不可靠** —— 它记的是录音会话墙钟，
    实测与媒体时长差过 222 倍（CLAUDE.md D3 缺陷 1）。所以只在两者都拿不到时用。
    """
    if media_duration_seconds and float(media_duration_seconds) > 0:
        return float(media_duration_seconds)
    ends = [float(e) for e in (entry_end(x) for x in entries) if e is not None]
    if ends:
        return max(ends)
    if audio_duration and float(audio_duration) > 0:
        return float(audio_duration)
    return 0.0


def gap_intervals_from_spans(
    spans: Sequence[Any],
    *,
    duration_seconds: Optional[float] = None,
    include_edges: bool = False,
    min_gap_seconds: float = 0.0,
) -> List[tuple]:
    """相邻段之间的**空窗区间** —— 「哪里有音频但没转录出来」的唯一实现。

    规则与 ``meeting_quality_service`` 的门禁判据同源：**下一段的 start 减去上一段的
    end**。质量服务原先内联实现一遍（只留时长），本函数把它提成唯一纯函数后两边共用，
    避免「门上判 60s、带上画 40s」这种漂移（类 20.264）。

    Args:
        spans: ``(start, end)`` 序列；``None`` 或缺一半时间戳的项被跳过
        duration_seconds: 会议时长（只在 ``include_edges`` 时用）
        include_edges: 是否计入**开头**（0 → 首段 start）与**结尾**（末段 end → 时长）
        min_gap_seconds: 严格大于该值才算空窗（门禁用 0；带上画缺口用 10.0）

    Returns:
        ``[(start, end), ...]``，按时间升序
    """
    usable: List[tuple] = []
    for span in spans:
        # 门禁传进来的 spans 里，缺时间戳的项是 **None**（不是 (None, None)）——
        # 直接 `for s, e in spans` 解包会 TypeError，必须先判 None。
        if span is None:
            continue
        s, e = span
        if s is None or e is None:
            continue
        usable.append((float(s), float(e)))

    out: List[tuple] = []
    if include_edges and usable and usable[0][0] - 0.0 > min_gap_seconds:
        out.append((0.0, usable[0][0]))
    for i in range(1, len(usable)):
        gap = usable[i][0] - usable[i - 1][1]
        if gap > min_gap_seconds:
            out.append((usable[i - 1][1], usable[i][0]))
    if include_edges and usable and duration_seconds:
        tail = float(duration_seconds) - usable[-1][1]
        if tail > min_gap_seconds:
            out.append((usable[-1][1], float(duration_seconds)))
    return out


def gap_durations(spans: Sequence[Any]) -> List[float]:
    """空窗时长列表（门禁用；与旧的内联实现逐值相同）。"""
    return [round(e - s, 6) for s, e in gap_intervals_from_spans(spans)]


#: 处理阶段泳道。库里真实阶段名（实测）归成三组：
#:   转写 transcribing / transcription；声纹 identifying_speakers / speaker_assignment；
#:   纪要 generating_analysis / analysis。
#: 两个名字并存是历史遗留（不同入口写的阶段名不同），不是脏数据。
STAGE_GROUPS = (
    ("transcribe", "转写", ("transcribing", "transcription")),
    ("voiceprint", "声纹", ("identifying_speakers", "speaker_assignment")),
    ("minutes", "纪要", ("generating_analysis", "analysis")),
)

#: 阶段状态词汇表（alembic 160 的 CHECK 约束同源）。
STAGE_TERMINAL_OK = ("success", "warning")
STAGE_FAILED = ("error",)


def stage_lanes(stage_rows: Sequence[Any]) -> List[Dict[str, Any]]:
    """把一次 run 的阶段行压成三条泳道。

    每组取**输入顺序里的最后一行**（行按 id 升序传入）：同组两个阶段名并存时，
    **后写的覆盖先写的** —— 不是按阶段名的元组顺序取，否则「转写」永远输给
    「transcription」这个旧名。没有任何行时 ``status='missing'`` —— 「没跑过」与
    「跑成功」是两种状态，不许都画成空（类 20.220）。
    """
    last_row: Dict[str, Any] = {}
    for row in stage_rows:
        name = getattr(row, "stage", None)
        for key, _label, names in STAGE_GROUPS:
            if name in names:
                last_row[key] = row

    out: List[Dict[str, Any]] = []
    for key, label, _names in STAGE_GROUPS:
        row = last_row.get(key)
        status = getattr(row, "status", None) if row is not None else "missing"
        out.append(
            {
                "key": key,
                "label": label,
                "status": status or "missing",
                "done": status in STAGE_TERMINAL_OK,
                "failed": status in STAGE_FAILED,
                "stage": getattr(row, "stage", None) if row is not None else None,
            }
        )
    return out


def _bin_of(start: Optional[float], duration: float, bins: int) -> Optional[int]:
    """段的起始时间落在哪一格；没有时间戳或时长未知时返回 None（不可分箱）。"""
    if start is None or duration <= 0 or bins <= 0:
        return None
    idx = int(float(start) / duration * bins)
    return max(0, min(bins - 1, idx))


def build_band(
    entries: Sequence[Dict[str, Any]],
    *,
    duration_seconds: float,
    bins: int = DEFAULT_BINS,
    has_audio: bool = True,
    total_chunks: Optional[int] = None,
    last_chunk_index: Optional[int] = None,
    upload_status: Optional[str] = None,
) -> Dict[str, Any]:
    """把一场会议压成一条带。**只呈现识别结果**，不含任何人工确认语义。

    Args:
        entries: 已归一的 raw 转录条目（``normalize_raw_transcript`` 的输出）
        duration_seconds: 会议时长；0 表示未知 ⇒ 不分箱、``gaps`` 为空
        bins: 分箱数（调用方负责夹取；本函数再夹一次防呆）
        has_audio: 该会议是否有音频；False 时 0 段的格子**不算**缺口
        total_chunks / last_chunk_index / upload_status: 分片完整性

    Returns:
        可直接 JSON 化的字典。
    """
    bins = clamp_bins(bins)

    lanes: Dict[str, Dict[str, Any]] = {}
    density = [0] * bins
    binned = 0
    unbinnable = 0

    for seg in entries:
        speaker = entry_speaker(seg) or UNKNOWN_SPEAKER
        lane = lanes.setdefault(
            speaker,
            {"speaker": speaker, "segments": 0, "bins": [0] * bins},
        )
        lane["segments"] += 1

        idx = _bin_of(entry_start(seg), duration_seconds, bins)
        if idx is None:
            unbinnable += 1
            continue
        binned += 1
        density[idx] += 1
        lane["bins"][idx] += 1

    # 泳道顺序：段数多的在前；「发言人?」永远排最后（它是「没人认领」的兜底，
    # 不是某个具体的人）。同段数按名字排序，保证多次请求顺序稳定。
    ordered = sorted(
        lanes.values(),
        key=lambda ln: (ln["speaker"] == UNKNOWN_SPEAKER, -ln["segments"], ln["speaker"]),
    )

    gap_bins: List[int] = []
    gaps: List[Dict[str, float]] = []
    if duration_seconds > 0 and has_audio:
        gap_bins = [i for i, n in enumerate(density) if n == 0]
        # 缺口泳道按**真实区间**给：30 秒一格时 10 秒的缺口只有 0.17px，
        # 按格画等于把洞画没了。区间由唯一实现 gap_intervals_from_spans 给，
        # 与质量门禁同源；带上只画 > MIN_DRAWN_GAP_SECONDS 的（更短的是正常停顿）。
        spans = [(entry_start(x), entry_end(x)) for x in entries]
        for g0, g1 in gap_intervals_from_spans(
            spans,
            duration_seconds=duration_seconds,
            include_edges=True,
            min_gap_seconds=MIN_DRAWN_GAP_SECONDS,
        ):
            gaps.append(
                {"start": round(g0, 3), "end": round(g1, 3), "seconds": round(g1 - g0, 3)}
            )

    received = None if last_chunk_index is None else int(last_chunk_index) + 1
    total = None if total_chunks is None else int(total_chunks)
    missing = 0
    if total is not None and received is not None:
        missing = max(0, total - received)

    return {
        "bins": bins,
        "duration_seconds": round(float(duration_seconds), 3),
        "bin_seconds": round(float(duration_seconds) / bins, 3) if duration_seconds > 0 else 0.0,
        "total_segments": len(entries),
        "binned_segments": binned,
        "unbinnable_segments": unbinnable,
        "lanes": ordered,
        "density": density,
        "gap_bins": gap_bins,
        "gaps": gaps,
        "gaps_warn_count": sum(1 for g in gaps if g["seconds"] >= GAP_WARN_SECONDS),
        "has_audio": bool(has_audio),
        "chunks": {
            "total": total,
            "received": received,
            "missing": missing,
            "upload_status": upload_status,
        },
    }


def segments_in_window(
    entries: Sequence[Dict[str, Any]],
    *,
    start: float,
    end: float,
    limit: int = 50,
    offset: int = 0,
) -> Dict[str, Any]:
    """取时间窗内的转录段（点带上一格 → 看这一格）。

    段的归属按**段中点**落在 ``[start, end)`` 判定。
    返回的 ``speaker`` 就是识别结果，原样给出。
    """
    lo = float(start)
    hi = float(end)
    limit = max(1, min(200, int(limit)))
    offset = max(0, int(offset))

    hits: List[Dict[str, Any]] = []
    for index, seg in enumerate(entries):
        s = entry_start(seg)
        e = entry_end(seg)
        if s is None or e is None:
            continue
        mid = (float(s) + float(e)) / 2.0
        if not (lo <= mid < hi):
            continue
        hits.append(
            {
                "index": index,
                "start": round(float(s), 3),
                "end": round(float(e), 3),
                "speaker": entry_speaker(seg) or UNKNOWN_SPEAKER,
                "text": entry_text(seg),
            }
        )

    return {
        "total": len(hits),
        "offset": offset,
        "limit": limit,
        "items": hits[offset : offset + limit],
    }
