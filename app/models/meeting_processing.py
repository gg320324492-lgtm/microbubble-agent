"""SQLAlchemy ORM — 会议处理运行/阶段持久化记录

2026-08-04 Batch B: 持久化阶段状态以替代 1h TTL Redis 丢失,
为后续重跑/质量门/管理面板提供溯源.

2026-12-05：本模块只声明列，**不声明词汇表** —— 词汇表、校验与全部写入方法都在
`app/services/meeting_processing_service.py`（唯一所有者）。数据库侧由
alembic `160_meeting_proc_status_checks` 的 CHECK 约束兜底，两者必须同步改。
"""
from sqlalchemy import (
    Column, BigInteger, Integer, String, DateTime, Text,
    ForeignKey, Boolean, Index,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import relationship

from app.core.database import Base


class MeetingProcessingRun(Base):
    """一次会议处理运行（初次处理或管理员重跑）"""
    __tablename__ = "meeting_processing_runs"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    meeting_id = Column(Integer, ForeignKey("meetings.id", ondelete="CASCADE"), nullable=False)
    task_id = Column(String(64), nullable=True)
    trigger = Column(String(32), nullable=False, default="initial")
    # 词汇表（CHECK 约束同源，见 alembic 160）: running/success/warning/error
    # 不变量: running ⇔ finished_at IS NULL。历史遗留的 completed/cancelled
    # 由 scripts/backfill_meeting_processing_runs.py 归一后再上约束。
    overall_status = Column(String(16), nullable=False, default="running")
    started_at = Column(DateTime, nullable=False)
    finished_at = Column(DateTime, nullable=True)
    requested_stages = Column(JSONB, nullable=True)
    warning_count = Column(Integer, nullable=False, default=0)
    error_summary = Column(Text, nullable=True)
    metrics = Column(JSONB, nullable=True)
    pipeline_version = Column(String(32), nullable=True)

    stages = relationship(
        "MeetingProcessingStage",
        back_populates="run",
        cascade="all, delete-orphan",
        order_by="MeetingProcessingStage.started_at",
    )

    __table_args__ = (
        Index("idx_meeting_proc_runs_meeting_started", "meeting_id", "started_at"),
        Index("idx_meeting_proc_runs_status", "overall_status", "started_at"),
    )


class MeetingProcessingStage(Base):
    """一次运行中的一个阶段/一次尝试"""
    __tablename__ = "meeting_processing_stages"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    run_id = Column(BigInteger, ForeignKey("meeting_processing_runs.id", ondelete="CASCADE"), nullable=False)
    stage = Column(String(32), nullable=False)
    attempt = Column(Integer, nullable=False, default=1)
    # 词汇表（CHECK 约束同源，见 alembic 160）:
    #   started/success/warning/error/retry/skipped
    # `warning` 是库里真实存在的合法值（会议 273 的 generating_analysis），
    # 旧注释漏了它 —— 加约束时必须把它算进去，否则迁移会把合法行判成脏数据。
    # 不变量: started ⇔ finished_at IS NULL
    status = Column(String(16), nullable=False, default="started")
    started_at = Column(DateTime, nullable=False)
    finished_at = Column(DateTime, nullable=True)
    latency_ms = Column(Integer, nullable=True)
    retryable = Column(Boolean, nullable=True)
    error_class = Column(String(64), nullable=True)
    error_code = Column(String(64), nullable=True)
    error_message = Column(Text, nullable=True)
    metrics = Column(JSONB, nullable=True)

    run = relationship("MeetingProcessingRun", back_populates="stages")

    __table_args__ = (
        Index("idx_meeting_proc_stages_run", "run_id", "stage", "attempt"),
    )