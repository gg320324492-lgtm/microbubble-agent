"""会议质量评估器

2026-08-04 Batch B-4:
- 对每次持久化运行 (meeting_processing_run) 计算确定性指标
- 输出 pass / warn / fail / not_evaluable
- 首批硬门禁: 音频不可解码 / ASR 全空 / 时间戳逆序 / 全部分析失败 / 落库失败 -> fail
- 控制 token 泄漏 / unknown speaker 超阈值 / 最长 gap 超阈值 / 润色实际修改率异常
  / 纪要字段缺失 -> warn 或 fail (阈值用真实历史会议分布校准)

设计:
- 计算阶段全部纯函数 + DB read, 无外部 IO
- 输出 meeting_quality 字典, 与 processing_run.metrics 兼容
- 不擅自放宽阈值: 任何 fail 都要求人工介入 (管理面板 Batch D-3)
"""
from __future__ import annotations

import re
import statistics
from typing import Any, Dict, List, Optional

# 2026-12-04: 转录条目形状的唯一权威（历史形状里正文可能在 text_polished、起点可能在 ts）
from app.services.meeting_transcript import (
    normalize_polished_transcript,
    normalize_raw_transcript,
)


# 2026-08-04 Batch B-5: 统一的 SenseVoice 控制 token 清洗
# 正则粗略: 任意 <...大写字母/数字/下划线/管道/竖线/连字符...> 都视作控制 token, 一并清空
# 避免对边缘形式 (<|Speech|>a <|EMO_UNKNOWN|>b) 漏抓.
SENSEVOICE_TAG_RE = re.compile(r"<[^<>]*[A-Z][^<>]*>")


def sanitize_text(text: str) -> str:
    """清洗 SenseVoice 控制 token; 任何下游统计/落库/索引都应先调用."""
    if not text:
        return ""
    return SENSEVOICE_TAG_RE.sub("", text)


def _seg_words(text: str) -> int:
    cleaned = sanitize_text(text)
    return sum(1 for c in cleaned if not c.isspace())


class MeetingQualityEvaluator:
    """单次会议质量指标 + 门禁判定.

    使用:
        result = MeetingQualityEvaluator(meeting_dict).evaluate()
        result.status in ("pass", "warn", "fail", "not_evaluable")
        result.metrics 持久化到 meeting_processing_runs.metrics
    """

    # 首批硬门禁 (基于会议 242 实测分布)
    THRESHOLDS = {
        # unknown speaker 比例 > 0.40 warn, > 0.60 fail
        "unknown_speaker_warn": 0.40,
        "unknown_speaker_fail": 0.60,
        # 最长无转录间隔 (gap) > 60s warn, > 180s fail
        "max_gap_warn_sec": 60.0,
        "max_gap_fail_sec": 180.0,
        # 控制 token 泄漏 > 0% 即 fail (P0 已要求落库前 0 泄漏)
        "control_token_warn_ratio": 0.0,
        # 润色实际修改率 < 1% 且会议 > 5min -> warn (改写几乎无效, 形同未润色)
        "polish_real_change_warn_ratio": 0.01,
        # 会议媒体时长 vs 墙钟时长差异率
        "duration_drift_warn_ratio": 0.05,  # 5%
        "duration_drift_fail_ratio": 0.20,  # 20%
    }

    def __init__(self, meeting: Dict[str, Any]):
        self.m = meeting

    def evaluate(self) -> Dict[str, Any]:
        metrics: Dict[str, Any] = {}
        issues: List[Dict[str, Any]] = []

        # ---- 音频 ----
        media_dur = self.m.get("media_duration_seconds") or self.m.get("audio_duration")
        # 2026-12-04: 墙钟**不得**再回退 audio_duration —— 它已镜像媒体时长，
        # 回退会让 media_dur 与 record_dur 恒等 ⇒ drift 恒为 0 ⇒ 门禁形同虚设。
        # 墙钟由两个写入方经 meeting_audio.recording_session_seconds() 传入。
        record_dur = self.m.get("recording_duration_seconds")
        # 2026-12-04: 只在「媒体 ≤ 墙钟」时判 drift —— 这是**物理约束**不是阈值：
        # 真实录音不可能在 33 秒的会话里产出 2.5 小时音频。实测导入会议
        # 283（媒体 9216s / 墙钟 33s）与 280（3023s / 45s）的时间戳记的是
        # **导入窗口**而非录音会话，判 drift 会得到 27827% 的假失败。
        # 门禁的设计目的是抓「媒体明显短于会话」（265 类丢分片事故），
        # 媒体长于会话不在该定义域内。
        session_is_real = bool(record_dur and media_dur and media_dur <= record_dur)
        if media_dur and record_dur and record_dur > 0 and session_is_real:
            drift = abs(media_dur - record_dur) / record_dur
            metrics["audio_drift_ratio"] = round(drift, 4)
            if drift > self.THRESHOLDS["duration_drift_fail_ratio"]:
                issues.append({
                    "code": "audio_drift_high",
                    "level": "fail",
                    "message": f"媒体/墙钟时长差异 {drift*100:.1f}% > 20%",
                })
            elif drift > self.THRESHOLDS["duration_drift_warn_ratio"]:
                issues.append({
                    "code": "audio_drift_high",
                    "level": "warn",
                    "message": f"媒体/墙钟时长差异 {drift*100:.1f}% > 5%",
                })
        else:
            # 类 20.250 ②: 「算不出来」与「等于 0」是两种状态，不许把前者渲染成后者。
            # 不加 issue —— 缺时间戳 / 时间戳不代表录音会话（导入会议）都不是质量缺陷，
            # 贸然加 warn 会翻转存量会议的 quality_status（需用户决定是否重算）。
            metrics["audio_drift_ratio"] = None
            metrics["audio_drift_not_judged"] = (
                "no_recording_session" if not record_dur else "session_not_recording_window"
            )
        metrics["audio_url_present"] = bool(self.m.get("audio_url"))

        # ---- 转录 ----
        # 2026-12-04: 先归一 —— 历史形状有 7 种（正文可能在 text_polished、起点可能在 ts、
        # 有的段完全没有时间戳）。归一后每段都一定有 speaker/text/start/end 四个键，
        # 下面所有读取不再需要各自兜底。
        transcript = normalize_raw_transcript(self.m.get("transcript"))
        segments_count = len(transcript)
        metrics["transcript_segment_count"] = segments_count
        if segments_count == 0:
            issues.append({
                "code": "transcript_empty",
                "level": "fail",
                "message": "转录段数为 0 (ASR 全空或未落库)",
            })
            return self._finalize(metrics, issues, not_evaluable=False)

        # 时间戳：**start 与 end 成对**才算「这一段有时间戳」
        # 2026-12-04: 原实现把缺的键当 0（`(seg.get("start") or 0)`），于是
        # 「有 start 无 end」的段会算出 `start - 0` 的假空档 / 假覆盖率。
        # 类 20.250 ②：算不出来 ≠ 等于 0。⇒ 缺一半就整场判为「时间戳不完整」，不判。
        spans = [
            (seg["start"], seg["end"])
            if seg["start"] is not None and seg["end"] is not None else None
            for seg in transcript
        ]
        has_ts = all(span is not None for span in spans)
        metrics["transcript_has_timestamps"] = has_ts

        # 时间戳单调性（只有时间戳完整时才判）
        if has_ts:
            monotonic = all(
                spans[i][0] <= spans[i][1]
                and (i == 0 or spans[i - 1][1] <= spans[i][0])
                for i in range(segments_count)
            )
            metrics["transcript_monotonic"] = bool(monotonic)
            if not monotonic:
                issues.append({
                    "code": "transcript_non_monotonic",
                    "level": "fail",
                    "message": "转录时间戳非单调, 数据可能错位",
                })
            total_dur = sum(max(0.0, end - start) for start, end in spans)
        else:
            metrics["transcript_monotonic"] = None
            total_dur = 0.0

        # 时间覆盖 + 最长 gap
        # 2026-10-30: 转录**完全没有时间戳**时覆盖率**算不出来**(不是 0%) ——
        # 会议 242 的 591 段只有 text+speaker ⇒ 覆盖率被算成 0% ⇒ 稳定误报
        # transcript_low_coverage fail(假失败)。⇒ 算不出来就**不判覆盖率**,
        # 并把"算不出来"显式记进 metrics + 记一条 warn(可见, 不隐藏, 也不冤枉)。
        # 2026-11-17: MiniMax asr-1.0 按 480s 切片, 时间戳是**片边界**(近似分配),
        # 不是声学边界 ⇒ 覆盖率恒 100%、永远检测不到空档 ⇒ 两个判据都失真。
        # 与「没有时间戳」同构处理: 算不出来就不判, 显式记 warn (类 20.250 ②)。
        clip_precision = any(
            seg.get("time_precision") == "clip" for seg in transcript
        )
        metrics["transcript_time_precision"] = "clip" if clip_precision else "segment"
        if clip_precision:
            metrics["transcript_coverage_ratio"] = None
            metrics["transcript_coverage_uncomputable"] = True
            issues.append({
                "code": "transcript_clip_level_timestamps",
                "level": "warn",
                "message": (
                    "时间戳为 480s 切片边界（云端 ASR 不回传句级时间）⇒ "
                    "覆盖率与长空档判据失真, 已跳过（不是覆盖率 100%）"
                ),
            })
        # 2026-12-04 修嵌套：原先「无时间戳 ⇒ 记一条 warn」被嵌在 `if media_dur` 里面，
        # 于是**没有音频**的会议（media_dur 为 None）即使转录一个时间戳都没有，
        # 也既不记 warn、也不写 `transcript_coverage_ratio`（键直接缺失）——
        # 与本段注释承诺的「算不出来就显式记进 metrics + 记一条 warn（可见，不隐藏）」相反。
        # 实测会议 12 / 137 因此被静默判成 pass。
        # 现在按「为什么算不出来」分三种互斥情形，各自都显式落 metrics：
        if clip_precision:
            pass  # 上面已记 clip 边界 warn
        elif not has_ts:
            metrics["transcript_coverage_ratio"] = None
            metrics["transcript_coverage_uncomputable"] = True
            issues.append({
                "code": "transcript_no_timestamps",
                "level": "warn",
                "message": (
                    "转录缺少完整时间戳（start/end 未成对）⇒ 覆盖率与空窗判据都无法计算, "
                    "已跳过覆盖率门禁(不是覆盖率 0%)"
                ),
            })
        elif media_dur:
            coverage = total_dur / media_dur if media_dur > 0 else 0
            metrics["transcript_coverage_ratio"] = round(coverage, 4)
            if coverage < 0.3:
                issues.append({
                    "code": "transcript_low_coverage",
                    "level": "fail",
                    "message": f"转录覆盖率仅 {coverage*100:.1f}% < 30%",
                })
        else:
            # 有时间戳但**没有媒体时长**（音频已不存在）⇒ 覆盖率没有分母。
            # 与 audio_drift 同处理：这不是质量缺陷，不加 issue，只显式记「算不出来」。
            metrics["transcript_coverage_ratio"] = None
            metrics["transcript_coverage_uncomputable"] = True

        gaps = []
        if has_ts:
            # 「空窗」的唯一实现是 meeting_band.gap_intervals_from_spans（2026-12-05 提取）。
            # 门禁与会议时间带共用同一套定义，避免「门上判 60s、带上画 40s」的漂移。
            from app.services.meeting_band import gap_durations

            gaps = gap_durations(spans)
        if gaps:
            max_gap = max(gaps)
            metrics["transcript_max_gap_sec"] = round(max_gap, 2)
            metrics["transcript_gap_count_gt5s"] = sum(1 for g in gaps if g > 5)
            if max_gap > self.THRESHOLDS["max_gap_fail_sec"]:
                # 2026-09-16: 引入**音频证据**判定"真实静音"还是"漏抓"。
                # 原实现只按秒数硬判 fail，但长会议里出现 3 分钟静音完全正常
                # （会议 250 就有一条 186s 的 fail，长期挂着无法消除）。
                # 证据由 audio_processor 产出：对每个长空窗用低阈值 VAD 复检，
                # 只有"能量高于地板 **且** 复检出语音"才算语音样。
                ev = (self.m.get("audio_gap_evidence") or {}) if isinstance(self.m, dict) else {}
                speech_like = ev.get("speech_like_gap_count")
                metrics["audio_gap_evidence"] = ev or None
                if ev and speech_like == 0:
                    issues.append({
                        "code": "transcript_long_gap_silence",
                        "level": "warn",
                        "message": (
                            f"最长无转录间隔 {max_gap:.0f}s，但音频证据表明该空窗内无语音"
                            f"（低阈值 VAD 复检 0 段；地板 {ev.get('floor_db')}dB；"
                            f"共检查 {ev.get('long_gap_count')} 个长空窗）→ 判为真实静音/非语音噪声，非 ASR 漏抓"
                        ),
                    })
                else:
                    detail = (
                        f"音频证据: 语音样空窗 {speech_like}/{ev.get('long_gap_count')} 个"
                        if ev else "缺少音频证据"
                    )
                    issues.append({
                        "code": "transcript_long_gap",
                        "level": "fail",
                        "message": (
                            f"最长无转录间隔 {max_gap:.0f}s > "
                            f"{self.THRESHOLDS['max_gap_fail_sec']:.0f}s；{detail} → 疑似漏抓，需人工核对"
                        ),
                    })
            elif max_gap > self.THRESHOLDS["max_gap_warn_sec"]:
                issues.append({
                    "code": "transcript_long_gap",
                    "level": "warn",
                    "message": f"最长无转录间隔 {max_gap:.0f}s > 60s",
                })

        # ---- 清洗: 控制 token 泄漏 ----
        control_token_segs = 0
        for seg in transcript:
            text = seg["text"]
            if text and SENSEVOICE_TAG_RE.search(text):
                control_token_segs += 1
        ratio = control_token_segs / segments_count if segments_count else 0
        metrics["control_token_leak_ratio"] = round(ratio, 4)
        metrics["control_token_leak_segments"] = control_token_segs
        if ratio > self.THRESHOLDS["control_token_warn_ratio"]:
            issues.append({
                "code": "control_token_leak",
                "level": "fail",
                "message": f"{control_token_segs}/{segments_count} 段仍泄漏 SenseVoice 控制 token, 持久化前必须 0 泄漏",
            })

        # ---- 润色 ----
        # 2026-10-09: ai_polish 被 MEETING_AI_POLISH_ENABLED 关闭时, transcript_polished
        # 仍是"原文的副本"(见 post_meeting_tasks: seg.get("text_polished", seg["text"])),
        # 所以 diff_count 必然为 0 —— 若照常判定会稳定误报 polish_no_effective_change fail,
        # 把每场 >5min 的会议 quality_status 钉死成 fail。故显式跳过润色项判定。
        if self.m.get("ai_polish_skipped"):
            metrics["ai_polish_skipped"] = True
            metrics["polish_real_change_ratio"] = None
        else:
            polished = normalize_polished_transcript(self.m.get("transcript_polished"))
            if polished:
                diff_count = 0
                valid = min(len(transcript), len(polished))
                for i in range(valid):
                    if transcript[i]["text"] != polished[i]["text"]:
                        diff_count += 1
                polish_ratio = diff_count / valid if valid else 0
                metrics["polish_real_change_ratio"] = round(polish_ratio, 4)
                metrics["polish_real_change_segments"] = diff_count
                # 0 段变化 (会议 242 实测) 与 1-N 段变化率过低, 都属异常;
                # 但要避免把 "polished 字段恰好跟 raw 字段完全相同" 的正常 case 也告警,
                # 因此若 valid==0 跳过.
                if valid > 0 and media_dur and media_dur > 300 and diff_count == 0:
                    issues.append({
                        "code": "polish_no_effective_change",
                        "level": "fail",
                        "message": f"润色实际 0 段变化 (valid={valid}), 形同未润色",
                    })
                elif (
                    valid > 0
                    and media_dur
                    and media_dur > 300
                    and polish_ratio < self.THRESHOLDS["polish_real_change_warn_ratio"]
                    and diff_count > 0
                ):
                    issues.append({
                        "code": "polish_no_effective_change",
                        "level": "warn",
                        "message": f"润色实际仅改 {diff_count}/{valid} 段, 改动率 {polish_ratio*100:.2f}%, 形同未润色",
                    })

        # ---- 声纹 / 说话人 ----
        speakers: List[str] = []
        for seg in transcript:
            sp = seg.get("speaker") or "未知"
            speakers.append(sp)
        unknown_count = sum(1 for sp in speakers if sp.startswith("发言人") or sp == "?")
        total_speakers = len(speakers)
        unknown_ratio = unknown_count / total_speakers if total_speakers else 0
        metrics["unknown_speaker_count"] = unknown_count
        metrics["unknown_speaker_ratio"] = round(unknown_ratio, 4)
        if unknown_ratio > self.THRESHOLDS["unknown_speaker_fail"]:
            issues.append({
                "code": "unknown_speaker_high",
                "level": "fail",
                "message": f"未识别说话人占 {unknown_ratio*100:.1f}% > 60%, 声纹质量门未通过",
            })
        elif unknown_ratio > self.THRESHOLDS["unknown_speaker_warn"]:
            issues.append({
                "code": "unknown_speaker_high",
                "level": "warn",
                "message": f"未识别说话人占 {unknown_ratio*100:.1f}% > 40%",
            })

        # ---- 纪要 ----
        summary = self.m.get("summary")
        key_points = self.m.get("key_points") or []
        decisions = self.m.get("decisions") or []
        metrics["summary_present"] = bool(summary and summary.strip())
        metrics["key_points_count"] = len(key_points)
        metrics["decisions_count"] = len(decisions)
        if not metrics["summary_present"] and not key_points and not decisions:
            issues.append({
                "code": "minutes_empty",
                "level": "fail",
                "message": "摘要/要点/决议全空, 但 status 可能为 completed (会议 242 复盘)",
            })
        elif not metrics["summary_present"] or not key_points:
            issues.append({
                "code": "minutes_partial",
                "level": "warn",
                "message": "纪要字段缺失部分 (摘要/要点/决议)",
            })

        return self._finalize(metrics, issues, not_evaluable=False)

    def _finalize(self, metrics, issues, not_evaluable):
        if not_evaluable:
            return {
                "status": "not_evaluable",
                "metrics": metrics,
                "issues": issues,
            }
        fail_issues = [i for i in issues if i["level"] == "fail"]
        warn_issues = [i for i in issues if i["level"] == "warn"]
        if fail_issues:
            status = "fail"
        elif warn_issues:
            status = "warn"
        else:
            status = "pass"
        return {
            "status": status,
            "metrics": metrics,
            "issues": issues,
            "issue_codes": [i["code"] for i in issues],
        }


def evaluate_meeting(meeting: Dict[str, Any]) -> Dict[str, Any]:
    """函数式便利包装."""
    return MeetingQualityEvaluator(meeting).evaluate()