from pydantic import BaseModel, ValidationInfo, field_validator
from typing import Optional, List, Dict, Any
from datetime import datetime

# 2026-12-04: 转录条目形状的唯一权威（API 边界归一，前端只见到规范形状）
from app.services.meeting_transcript import (
    normalize_polished_transcript,
    normalize_raw_transcript,
)


class MeetingBase(BaseModel):
    """会议基础信息"""
    title: str
    description: Optional[str] = None
    start_time: datetime
    end_time: Optional[datetime] = None
    location: Optional[str] = None
    agenda: Optional[List[str]] = None  # Wave 3b: 会议议程


class MeetingCreate(MeetingBase):
    """创建会议"""
    meeting_url: Optional[str] = None
    meeting_id: Optional[str] = None
    participants: Optional[List[int]] = None
    presenter_ids: Optional[List[int]] = None


class MeetingUpdate(BaseModel):
    """更新会议"""
    title: Optional[str] = None
    description: Optional[str] = None
    start_time: Optional[datetime] = None
    end_time: Optional[datetime] = None
    location: Optional[str] = None
    agenda: Optional[List[str]] = None  # Wave 3b
    status: Optional[str] = None
    summary: Optional[str] = None
    key_points: Optional[List[str]] = None
    decisions: Optional[List[str]] = None
    participants: Optional[List[int]] = None
    presenter_ids: Optional[List[int]] = None


class ParticipantInfo(BaseModel):
    """参与者简要信息"""
    member_id: int
    name: str = ""
    role: str = "participant"
    avatar: Optional[str] = None

    class Config:
        from_attributes = True


class MeetingResponse(MeetingBase):
    """会议响应"""
    id: int
    meeting_url: Optional[str] = None
    meeting_id: Optional[str] = None
    transcript: Optional[Any] = None
    transcript_polished: Optional[Any] = None
    summary: Optional[str] = None
    key_points: Optional[List[str]] = None
    decisions: Optional[List[str]] = None
    speaker_mapping: Optional[Any] = None
    speaker_stats: Optional[Any] = None
    presenter_ids: Optional[Any] = None
    participants: Optional[List[ParticipantInfo]] = None
    status: str
    created_by: Optional[int] = None
    created_at: datetime
    # 2026-06-27 新增：用于刷新后回填录音状态（计时器 + chunk 续传）
    recording_started_at: Optional[datetime] = None
    audio_url: Optional[str] = None
    audio_duration: Optional[int] = None
    # ffprobe 解码出的真实媒体时长（秒）。
    # ⚠️ 2026-10-31 起 audio_duration 也以真实媒体时长为准（stop-recording 有 media 时用它）,
    #   只有拿不到媒体时长时才回退「录音会话墙钟差」—— 因为导入/补传路径下墙钟差
    #   等于「导入耗时」(实测 1 秒 vs 媒体 77 分钟) ⇒ 会让质量门禁的 audio_drift 假失败。
    # 遗留会议(2026-10-31 之前入库)的 audio_duration 仍是墙钟差, 与本字段可能严重不等。
    # 前端展示时长必须优先读本字段, 回退 audio_duration。
    media_duration_seconds: Optional[int] = None
    upload_status: Optional[str] = None
    last_chunk_index: Optional[int] = None
    total_chunks: Optional[int] = None
    # 2026-08-04 P0: 暴露后端真实失败原因, 不再把"error" 伪装成 "completed"
    error_reason: Optional[str] = None
    # 2026-08-04 P0: 上传模式 (one_shot / chunked), 客户端据此判断 chunk 字段语义
    upload_mode: Optional[str] = None

    @field_validator("transcript", "transcript_polished", mode="before")
    @classmethod
    def _normalize_transcript_entries(cls, value, info: ValidationInfo):
        """转录条目在出 API 之前一律归一成规范形状 `speaker/text/start/end`。

        库里历史形状有 7 种（正文可能在 `text_polished`、起点可能在 `ts`、有的段
        完全没有时间戳）。不在这里归一，前端就得各自兜底 —— 会议 85 的详情页
        因此整屏转录正文为空（它的 polished 条目只有 `text_polished` 键）。
        """
        if not isinstance(value, list):
            return value
        if info.field_name == "transcript_polished":
            return normalize_polished_transcript(value)
        return normalize_raw_transcript(value)

    class Config:
        from_attributes = True


class MeetingList(BaseModel):
    """会议列表"""
    items: List[MeetingResponse]
    total: int


class MeetingMinutes(BaseModel):
    """会议纪要"""
    summary: str
    key_points: List[str]
    decisions: List[str]
    action_items: List[Dict[str, Any]]
    next_meeting: Optional[str] = None


# === 发言者检测与分析 ===

class SpeakerDetectRequest(BaseModel):
    """发言者检测请求"""
    transcript_text: str


class DetectedSpeaker(BaseModel):
    """检测到的发言者"""
    original_label: str
    suggested_name: Optional[str] = None
    turn_count: int
    sample_lines: List[str]


class SpeakerDetectResponse(BaseModel):
    """发言者检测响应"""
    phase: str = "speaker_detection"
    detected_speakers: List[DetectedSpeaker]
    total_turns: int
    confidence: str  # high / medium / low
    format_type: str  # marked / plain / mixed


class TranscriptAnalyzeRequest(BaseModel):
    """转录分析请求"""
    title: Optional[str] = None  # 留空则自动生成
    start_time: datetime
    transcript_text: str
    speaker_mapping: Optional[Dict[str, str]] = None
    participants: Optional[List[int]] = None


class TranscriptAnalyzeResponse(BaseModel):
    """转录分析响应"""
    phase: str = "complete"
    meeting_id: int
    summary: str
    key_points: List[str]
    decisions: List[str]
    tasks_created: List[Dict[str, Any]]
    speaker_stats: Optional[Any] = None


class SpeakerStatsItem(BaseModel):
    """单个发言者统计

    2026-12-04 放宽（止血）：实测 44 场会议里 **13 场过不了强类型校验**
    ⇒ `GET /meetings/{id}/analytics` 返回 500。实测形状分布：
      * 11 场是旧形状 `{char_count, name, turn_count}` —— 缺 3 个必填字段
      * 1 场（203）是第三种形状 `{dist, name, total_segments}`
      * 1 场（273）形状完整但 `avg_turn_length=24.8` 是 float（schema 要 int）
    根因是 `speaker_stats` 有 **7 个写入方**各写各的形状；本类原先把
    `word_count` / `speaking_ratio` / `avg_turn_length` 声明为**必填**，
    于是「数据形状漂移」直接变成「接口 500」。

    改为带默认值 + `avg_turn_length` 接受 float：**先止血**（不碰任何数据），
    存量数据的形状统一另由回填处理。
    """
    name: str
    turn_count: int
    word_count: int = 0
    speaking_ratio: float = 0.0
    avg_turn_length: float = 0.0
    topics: Optional[List[str]] = None


class MeetingAnalyticsResponse(BaseModel):
    """会议分析统计响应"""
    speaker_stats: List[SpeakerStatsItem]
    meeting_stats: Dict[str, Any]


class TranscriptSpeakerRequest(BaseModel):
    """转录发言人更新请求"""
    entry_index: int
    speaker: str


class TranscriptSpeakerUpdateRequest(BaseModel):
    """手动修正单条转录发言人"""
    entry_index: int
    speaker: str

