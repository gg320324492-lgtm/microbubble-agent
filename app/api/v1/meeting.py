from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from typing import Any, Dict, Optional
from datetime import datetime, timedelta
import logging

from app.core.database import get_db
from app.core.security import get_current_user
from app.core.exceptions import NotFoundException, ValidationException, ForbiddenException, ConflictException
from app.schemas.pagination import PaginatedResponse
from app.models.meeting import Meeting, MeetingParticipant
from app.models.member import Member
from app.models.task import Task

logger = logging.getLogger("microbubble.meeting_api")
from app.schemas.meeting import (
    MeetingCreate, MeetingUpdate, MeetingResponse, MeetingList, MeetingMinutes,
    MeetingAnalyticsResponse,
)
from app.services.meeting_service import MeetingService
from app.core.member_identity import avatar_public_url
from app.services.meeting_analysis_service import is_placeholder_meeting_title, meeting_analysis
# 2026-12-04: 纪要唯一写入者 + 转录形状唯一权威
from app.services.meeting_minutes import MinutesRefused, apply_minutes
from app.services.meeting_transcript import (
    content_chars,
    entry_end,
    entry_speaker,
    entry_start,
    format_for_prompt,
    normalize_raw_transcript,
)
from app.services.meeting_band import (
    DEFAULT_BINS,
    MAX_BINS,
    MIN_BINS,
    build_band,
    resolve_duration,
    segments_in_window,
    stage_lanes,
)
from app.services.progress_service import init_progress
from app.services.post_meeting_tasks import post_meeting_process

router = APIRouter()


@router.post("/meetings", status_code=201)
async def create_meeting(
    meeting_data: MeetingCreate,
    current_user: Member = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """创建会议"""
    meeting = Meeting(
        title=meeting_data.title,
        description=meeting_data.description,
        start_time=meeting_data.start_time or datetime.utcnow(),
        end_time=meeting_data.end_time,
        location=meeting_data.location,
        agenda=meeting_data.agenda,  # Wave 3b
        meeting_url=meeting_data.meeting_url,
        meeting_id=meeting_data.meeting_id,
        # 2026-12-06: 记录创建人 —— upload-audio 的归属守卫要求
        # `created_by == 当前用户`，不写会让「拖入音频 → 上传」直接 403，
        # 全自动链路断在第二步（实测守卫：meeting.created_by != current_user.id → 403）。
        created_by=current_user.id,
        status="scheduled"
    )

    db.add(meeting)
    await db.flush()

    # 添加参与者
    if meeting_data.participants:
        for member_id in meeting_data.participants:
            participant = MeetingParticipant(
                meeting_id=meeting.id,
                member_id=member_id
            )
            db.add(participant)

    await db.commit()
    await db.refresh(meeting)
    return meeting


@router.get("/meetings")
async def list_meetings(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    keyword: Optional[str] = None,
    status: Optional[str] = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    current_user: Member = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """查询会议列表"""
    from sqlalchemy.orm import selectinload
    query = select(Meeting).options(
        selectinload(Meeting.participants).selectinload(MeetingParticipant.member)
    )

    if date_from:
        try:
            df = datetime.strptime(date_from, "%Y-%m-%d")
            query = query.where(Meeting.start_time >= df)
        except ValueError:
            pass
    if date_to:
        try:
            dt = datetime.strptime(date_to, "%Y-%m-%d")
            # +1 天包含当天
            query = query.where(Meeting.start_time < dt + timedelta(days=1))
        except ValueError:
            pass
    if keyword:
        query = query.where(Meeting.title.contains(keyword))
    if status:
        query = query.where(Meeting.status == status)

    query = query.order_by(Meeting.start_time.desc())
    offset = (page - 1) * page_size

    # 2026-08-04 P0: total 必须用 count() 真实总数, 不再用 len(items) 否则永远 = page_size
    from sqlalchemy import func as _func
    count_q = select(_func.count()).select_from(query.subquery())
    total_result = await db.execute(count_q)
    total = int(total_result.scalar() or 0)

    paged_q = query.offset(offset).limit(page_size)
    result = await db.execute(paged_q)
    meetings = list(dict.fromkeys(result.scalars().unique().all()).keys())

    # 手动构建响应字典避免 Pydantic 序列化 ORM 失败
    items = []
    for m in meetings:
        p_list = []
        for p in (m.participants or []):
            p_list.append({
                "member_id": p.member_id,
                "name": p.member.name if p.member else "",
                "role": p.role or "participant",
                # 2026-09-10: 归一裸 object key → minio 反代相对路径 (防头像 404)
                "avatar": avatar_public_url(getattr(p.member, "avatar", None)) if p.member else None,
            })
        # 2026-08-04 P0: 推断 upload_mode, 避免 completed + last_chunk_index=-1/total_chunks=NULL 这种矛盾状态
        upload_mode = None
        if m.upload_status in ("uploading", "completed") and m.audio_url:
            upload_mode = "chunked" if (m.total_chunks and m.total_chunks > 1) else "one_shot"
        items.append({
            "id": m.id,
            "title": m.title,
            "start_time": m.start_time.isoformat() if m.start_time else None,
            "end_time": m.end_time.isoformat() if m.end_time else None,
            "location": m.location,
            "status": m.status,
            "summary": m.summary,
            "audio_url": m.audio_url,
            "audio_duration": m.audio_duration,
            "media_duration_seconds": getattr(m, "media_duration_seconds", None),
            "upload_mode": upload_mode,
            "participants": p_list,
            "presenter_ids": m.presenter_ids,
            "agenda": m.agenda,
            "created_by": m.created_by,
            "created_at": m.created_at.isoformat() if m.created_at else None,
            "error_reason": m.error_reason,
        })

    return {"items": items, "total": total}


# === 粘贴转录 + AI 分析（固定路径必须在参数化路由之前） ===





@router.get("/meetings/{meeting_id}", response_model=MeetingResponse)
async def get_meeting(
    meeting_id: int,
    current_user: Member = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """获取会议详情"""
    from sqlalchemy.orm import selectinload
    result = await db.execute(
        select(Meeting)
        .options(selectinload(Meeting.participants).selectinload(MeetingParticipant.member))
        .where(Meeting.id == meeting_id)
    )
    meeting = result.scalar_one_or_none()

    if not meeting:
        raise NotFoundException("会议")

    # 2026-08-04 P0: 把后端 error_reason / 阶段状态 / upload_mode 注入响应, 避免
    # 调用方再次单独 GET 失败状态端点。
    return meeting


@router.get("/meetings/{meeting_id}/minutes", response_model=MeetingMinutes)
async def get_meeting_minutes(
    meeting_id: int,
    current_user: Member = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """获取会议纪要"""
    result = await db.execute(select(Meeting).where(Meeting.id == meeting_id))
    meeting = result.scalar_one_or_none()

    if not meeting:
        raise NotFoundException("会议")

    if not meeting.summary:
        # 返回空内容而非 404，让前端能正常展示空状态
        return MeetingMinutes(
            summary="",
            key_points=meeting.key_points or [],
            decisions=meeting.decisions or [],
            action_items=[],
            next_meeting=None
        )

    return MeetingMinutes(
        summary=meeting.summary,
        key_points=meeting.key_points or [],
        decisions=meeting.decisions or [],
        action_items=[],
        next_meeting=None
    )


@router.post("/meetings/{meeting_id}/generate-minutes")
async def generate_meeting_minutes(
    meeting_id: int,
    current_user: Member = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """生成会议纪要

    2026-12-04 收拢：原先这里是纪要的**另一个无守卫写入方** ——
    LLM 失败也把 summary/key_points/decisions 写成空并标 completed（静默毁数据）。
    现在走 `meeting_minutes.apply_minutes`（唯一写入者）：
    LLM 失败 / 新纪要实质性退化 ⇒ 409，**一个字段都不改**。
    """
    result = await db.execute(select(Meeting).where(Meeting.id == meeting_id))
    meeting = result.scalar_one_or_none()

    if not meeting:
        raise NotFoundException("会议")

    entries = normalize_raw_transcript(meeting.transcript)
    if content_chars(entries) == 0:
        raise ValidationException("会议转写内容为空")

    transcript_text = format_for_prompt(entries)

    # 直接调用 AI 分析服务，不走 agent.chat()（避免污染会话状态）
    analysis = await meeting_analysis.analyze_transcript(transcript_text)

    try:
        apply_minutes(meeting, analysis)
    except MinutesRefused as e:
        raise ConflictException(f"拒绝覆盖现有纪要：{e.reason}", resource="meeting_minutes")
    meeting.status = "completed"
    await db.commit()

    return {
        "message": "会议纪要生成成功",
        "summary": meeting.summary,
        "key_points": meeting.key_points or [],
        "decisions": meeting.decisions or [],
    }


@router.post("/meetings/{meeting_id}/analyze")
async def analyze_meeting_transcript(
    meeting_id: int,
    current_user: Member = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """分析会议转写内容，自动提取摘要、要点、决定和任务"""
    meeting_service = MeetingService(db)
    meeting = await meeting_service.get_meeting(meeting_id)

    if not meeting:
        raise NotFoundException("会议")

    if not meeting.transcript:
        raise ValidationException("会议转写内容为空，无法分析")

    try:
        result = await meeting_service.process_meeting_transcript(meeting_id)
        return {
            "message": "分析完成",
            "summary": result["summary"],
            "key_points": result["key_points"],
            "decisions": result["decisions"],
            "tasks_created": result["tasks_created"],
        }
    except MinutesRefused as e:
        # LLM 失败 / 新纪要实质性退化 ⇒ 旧纪要原样保留，返回 409（不是 500）
        raise ConflictException(f"拒绝覆盖现有纪要：{e.reason}", resource="meeting_minutes")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"分析失败: {str(e)}")


@router.put("/meetings/{meeting_id}")
async def update_meeting(
    meeting_id: int,
    meeting_data: MeetingUpdate,
    current_user: Member = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """更新会议"""
    result = await db.execute(select(Meeting).where(Meeting.id == meeting_id))
    meeting = result.scalar_one_or_none()

    if not meeting:
        raise NotFoundException("会议")

    update_data = meeting_data.model_dump(exclude_unset=True)
    # participants 是关联表，需特殊处理
    participant_ids = update_data.pop("participants", None)
    summary_update = update_data.pop("summary", None) if "summary" in update_data else None
    has_summary_update = "summary" in update_data or summary_update is not None
    for field, value in update_data.items():
        setattr(meeting, field, value)

    if has_summary_update:
        from app.services.meeting_minutes import MinutesRefused, set_summary

        try:
            set_summary(meeting, summary_update, allow_empty=True)
        except MinutesRefused as e:
            raise ConflictException(f"摘要不符合会议纪要契约：{e.reason}", resource="meeting_summary") from e

    if participant_ids is not None:
        # 清除旧参与者，写入新列表
        from sqlalchemy import delete as sa_delete
        await db.execute(sa_delete(MeetingParticipant).where(MeetingParticipant.meeting_id == meeting_id))
        for mid in participant_ids:
            db.add(MeetingParticipant(meeting_id=meeting_id, member_id=mid, role="participant"))

    await db.commit()
    await db.refresh(meeting)
    return meeting


@router.delete("/meetings/{meeting_id}")
async def delete_meeting(
    meeting_id: int,
    current_user: Member = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """删除会议"""
    result = await db.execute(select(Meeting).where(Meeting.id == meeting_id))
    meeting = result.scalar_one_or_none()

    if not meeting:
        raise NotFoundException("会议")

    # ★ 阶段 4（2026-06-12 防御机制）：先清 MinIO 上的 chunked/merged 文件 + 旧版 audio_url
    # 防止删除会议后 MinIO 残留孤儿文件
    try:
        from app.services.chunked_upload_service import chunked_upload_service
        from app.services.file_service import file_service
        # 1. 清 chunked 模式文件（chunks/ + merged.webm）
        await chunked_upload_service.delete_all(meeting_id)
        # 2. 清旧版一次性上传的 audio_url
        if meeting.audio_url and not meeting.audio_url.startswith("recordings/" + str(meeting_id) + "/"):
            try:
                file_service.delete_file(meeting.audio_url)
            except Exception as e:
                logger.warning(f"清旧版 audio_url 失败: {e}")
    except Exception as e:
        logger.warning(f"清理会议 {meeting_id} MinIO 资源失败（继续删 DB）: {e}")

    # 先清除关联数据（避免外键约束阻止删除）
    from sqlalchemy import delete as sa_delete, update as sa_update
    await db.execute(sa_delete(MeetingParticipant).where(MeetingParticipant.meeting_id == meeting_id))
    await db.execute(sa_update(Task).where(Task.meeting_id == meeting_id).values(meeting_id=None))
    # 2026-10-31 [迁移 149]: 说话人裁决两表 (段级 146 / 簇级 148) 对 meetings 是
    #    **ON DELETE RESTRICT** —— 裁决是人工听辨的不可再生成果, 不允许 DB 级联连带销毁
    #    (误删会议应在这里被显式清掉, 而不是悄悄带走裁决)。
    #    ⇒ 本路径的显式 DELETE 是 RESTRICT 语义下删会议的**必要前置**, 不能删。
    from app.models.meeting_speaker_adjudication import MeetingSpeakerAdjudication
    from app.models.meeting_cluster_adjudication import MeetingClusterAdjudication
    await db.execute(sa_delete(MeetingSpeakerAdjudication).where(
        MeetingSpeakerAdjudication.meeting_id == meeting_id))
    await db.execute(sa_delete(MeetingClusterAdjudication).where(
        MeetingClusterAdjudication.meeting_id == meeting_id))
    # 2026-12-09: 派生数据必须一起删。实测删掉会议 313 后，
    # meeting_processing_runs(1) / stages(7) / meeting_chunks(1) 仍留在库里 ——
    # 这些表的外键在生产的 data-only 恢复里丢过（类 20.256），不能指望 DB 级联；
    # 不显式删就是永远没人认领的孤儿。
    from app.models.meeting_chunk import MeetingChunk
    from app.models.meeting_processing import MeetingProcessingRun, MeetingProcessingStage
    from app.models.reminder import Reminder
    from app.models.voiceprint_history import VoiceprintHistory

    run_ids = select(MeetingProcessingRun.id).where(
        MeetingProcessingRun.meeting_id == meeting_id)
    await db.execute(sa_delete(MeetingProcessingStage).where(
        MeetingProcessingStage.run_id.in_(run_ids)))
    await db.execute(sa_delete(MeetingProcessingRun).where(
        MeetingProcessingRun.meeting_id == meeting_id))
    await db.execute(sa_delete(MeetingChunk).where(
        MeetingChunk.meeting_id == meeting_id))
    await db.execute(sa_delete(VoiceprintHistory).where(
        VoiceprintHistory.meeting_id == meeting_id))
    # 提醒不删，只解除关联（它属于用户，不属于会议）
    await db.execute(sa_update(Reminder).where(
        Reminder.meeting_id == meeting_id).values(meeting_id=None))
    await db.delete(meeting)
    await db.commit()
    return {"message": "会议已删除"}


@router.post("/meetings/{meeting_id}/polish-text")
async def polish_text(
    meeting_id: int,
    body: dict,
    current_user: Member = Depends(get_current_user),
):
    """对指定文本进行 AI 轻量润色（2026-06-11 升级：加标点 + 删孤立幻觉 + 修明显错字）

    升级背景：原版 prompt "只加标点不改内容" 过于保守，导致 ASR 乱码 / 错名 / 字幕组声明
    等噪声全部原样保留。现已对齐 meeting_polish.py 的新规则。
    """
    text = body.get("text", "")
    if not text or len(text.strip()) < 3:
        raise HTTPException(status_code=400, detail="文本太短")

    from app.services.meeting_ai_polish import polish_segments_with_cache

    # 用缓存版 (meeting_id 隔离 Redis key), 同一段文本二次请求直接命中缓存, 0 LLM 调用
    result = await polish_segments_with_cache(
        meeting_id=meeting_id,
        segments=[{"speaker": "未知", "text": text, "ts": 0.0}],
        meeting_context={"title": "", "participants": [], "topic": None, "context": None},
    )
    polished = result["polished"][0]["text"] if result.get("polished") else text
    return {"polished": polished}


@router.post("/meetings/{meeting_id}/polish-text-batch")
async def polish_text_batch(
    meeting_id: int,
    body: dict,
    current_user: Member = Depends(get_current_user),
):
    """批量润色多条文本（v31.3.2: 解决 83 段会议一次性 83 个 polish-text 触发 write tier 30/min 限流）

    输入: {"texts": ["text1", "text2", ...]}
    输出: {"polished": ["polished1", "polished2", ...]}

    实现要点:
      - 内部循环调 polish_segments_with_cache（每条文本独立 cache key, 复用已有 Redis 缓存）
      - 整个批次对外只算 1 个 write tier 请求（rate-limit middleware 在路由外计数）
      - 上限 200 条/批（防恶意 payload + LLM token 超限）
      - 空字符串 / 过短文本直接返回原文（与单文本端点行为一致）

    为什么需要：单文本 polish-text 在前端 autoPolishIfNeeded 并发 3 调用 N 条转录
    → 83 条会议触发 ~83 次 POST → write tier 30/min 在 ~30 条后全 429。
    batch 端点把这 83 次 HTTP 请求压缩到 1 次，从根本上避开限流。
    """
    texts = body.get("texts", [])
    if not isinstance(texts, list):
        raise HTTPException(status_code=400, detail="texts 必须是数组")
    if len(texts) > 200:
        raise HTTPException(status_code=400, detail=f"单批最多 200 条（当前 {len(texts)} 条）")
    if not texts:
        return {"polished": []}

    from app.services.meeting_ai_polish import polish_segments_with_cache

    polished_list = []
    for text in texts:
        if not text or not isinstance(text, str) or len(text.strip()) < 3:
            # 空 / 过短：原样返回（与单文本端点 '文本太短' 异常不同——批量场景下保持对齐友好）
            polished_list.append(text)
            continue
        # 每条文本独立 cache key（hash 仅基于单条 segment）→ 复用已有 Redis 缓存
        result = await polish_segments_with_cache(
            meeting_id=meeting_id,
            segments=[{"speaker": "未知", "text": text, "ts": 0.0}],
            meeting_context={"title": "", "participants": [], "topic": None, "context": None},
        )
        polished = result["polished"][0]["text"] if result.get("polished") and result["polished"] else text
        polished_list.append(polished)

    return {"polished": polished_list}


async def _load_meeting_or_404(db: AsyncSession, meeting_id: int) -> Meeting:
    result = await db.execute(select(Meeting).where(Meeting.id == meeting_id))
    meeting = result.scalar_one_or_none()
    if not meeting:
        raise NotFoundException("会议")
    return meeting


async def _stage_lanes_of(db: AsyncSession, meeting_id: int) -> Dict[str, Any]:
    """最近一次 run 的三条处理阶段泳道（转写 / 声纹 / 纪要）。

    取**最近一次 run**，不是「任何一次成功过」—— 状态要反映当前这次处理，
    否则重跑失败时带上还显示上次成功的绿色（类 20.220）。
    """
    from app.models.meeting_processing import MeetingProcessingRun, MeetingProcessingStage

    run = (
        await db.execute(
            select(MeetingProcessingRun)
            .where(MeetingProcessingRun.meeting_id == meeting_id)
            .order_by(MeetingProcessingRun.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if run is None:
        return {"run_id": None, "run_status": None, "stages": stage_lanes([])}

    rows = list(
        (
            await db.execute(
                select(MeetingProcessingStage)
                .where(MeetingProcessingStage.run_id == run.id)
                .order_by(MeetingProcessingStage.id.asc())
            )
        ).scalars().all()
    )
    return {
        "run_id": run.id,
        "run_status": run.overall_status,
        "stages": stage_lanes(rows),
    }


def _band_of(meeting: Meeting, entries: list, bins: int) -> dict:
    """把「会议 + 已归一条目」交给纯函数聚合成带。"""
    duration = resolve_duration(
        entries,
        media_duration_seconds=meeting.media_duration_seconds,
        audio_duration=meeting.audio_duration,
    )
    return build_band(
        entries,
        duration_seconds=duration,
        bins=bins,
        has_audio=bool(meeting.audio_url),
        total_chunks=meeting.total_chunks,
        last_chunk_index=meeting.last_chunk_index,
        upload_status=meeting.upload_status,
    )


@router.get("/meetings/{meeting_id}/band")
async def get_meeting_band(
    meeting_id: int,
    bins: int = Query(DEFAULT_BINS, ge=MIN_BINS, le=MAX_BINS),
    current_user: Member = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """把一场会议压成一条「时间带」（说话人泳道 / 密度 / 缺口 / 分片 / 处理阶段）。

    2026-12-05 新增。**不返回转录正文** —— 一场大会 2963 段，整包发给前端
    既是浪费也让首屏渲染卡顿；正文按需走 ``/band/segments``。

    只呈现识别结果：**没有任何人工确认/改判语义**（2026-12-06 用户要求）。
    """
    meeting = await _load_meeting_or_404(db, meeting_id)
    entries = normalize_raw_transcript(meeting.transcript)
    band = _band_of(meeting, entries, bins)
    return {
        "meeting_id": meeting.id,
        "title": meeting.title,
        "start_time": meeting.start_time,
        "status": meeting.status,
        **band,
        **(await _stage_lanes_of(db, meeting_id)),
    }


@router.get("/meetings/{meeting_id}/band/segments")
async def get_meeting_band_segments(
    meeting_id: int,
    start: float = Query(0.0, ge=0.0),
    end: float = Query(..., gt=0.0),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    current_user: Member = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """取时间窗内的转录段（点带上一格 → 看这一格）。

    段的归属按**段中点**落在 ``[start, end)`` 判定，避免「带上显示 3 段、
    点进去是 5 段」。返回的 ``speaker`` 就是识别结果，原样给出。
    """
    if end <= start:
        raise ValidationException("end 必须大于 start")
    meeting = await _load_meeting_or_404(db, meeting_id)
    entries = normalize_raw_transcript(meeting.transcript)
    return segments_in_window(
        entries,
        start=start,
        end=end,
        limit=limit,
        offset=offset,
    )




@router.post("/meetings/{meeting_id}/process")
async def process_imported_meeting(
    meeting_id: int,
    current_user: Member = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """启动「导入录音」的处理流水线（2026-12-06）。

    这**不是**恢复动作（那是 ``/reprocess``，只服务 error 会议），所以**不改**
    ``evaluate_recovery`` 的契约 —— scheduled 会议在恢复语义里仍然「不可恢复」
    （既有测试 test_non_error_non_recording_closed 守着这条）。

    守卫：仅创建者可调用；必须已上传录音（``audio_url`` 非空）；
    原子认领 ``scheduled → processing``，抢不到即 409（防并发重复派发）。
    """
    from sqlalchemy import update as sa_update

    from app.services.post_meeting_tasks import post_meeting_process

    meeting = await _load_meeting_or_404(db, meeting_id)
    if meeting.created_by != current_user.id:
        raise ForbiddenException("仅创建者可启动处理")
    if not meeting.audio_url:
        raise ValidationException("会议还没有录音（audio_url 为空），无法启动处理")

    claim = await db.execute(
        sa_update(Meeting)
        .where(Meeting.id == meeting_id, Meeting.status == "scheduled")
        .values(status="processing")
    )
    if getattr(claim, "rowcount", 1) == 0:
        raise ConflictException(
            f"会议当前状态是 {meeting.status}，只有刚导入（scheduled）的会议能启动处理",
            resource="meeting",
        )
    await db.commit()
    post_meeting_process.delay(meeting_id)
    return {"message": "处理已启动", "meeting_id": meeting_id, "status": "processing"}


@router.get("/meetings/{meeting_id}/analytics", response_model=MeetingAnalyticsResponse)
async def get_meeting_analytics(
    meeting_id: int,
    current_user: Member = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """获取会议发言者维度统计"""
    result = await db.execute(select(Meeting).where(Meeting.id == meeting_id))
    meeting = result.scalar_one_or_none()

    if not meeting:
        raise NotFoundException("会议")

    if not meeting.speaker_stats:
        # 如果还没有统计但有转录内容，实时计算
        if meeting.transcript and isinstance(meeting.transcript, list):
            stats = meeting_analysis.compute_speaker_stats(meeting.transcript)
            meeting.speaker_stats = stats
            await db.commit()
        else:
            return MeetingAnalyticsResponse(
                speaker_stats=[],
                meeting_stats={"total_turns": 0, "total_words": 0},
            )

    total_turns = sum(s.get("turn_count", 0) for s in (meeting.speaker_stats or []))
    total_words = sum(s.get("word_count", 0) for s in (meeting.speaker_stats or []))

    return MeetingAnalyticsResponse(
        speaker_stats=meeting.speaker_stats or [],
        meeting_stats={
            "total_turns": total_turns,
            "total_words": total_words,
            "speaker_count": len(meeting.speaker_stats or []),
        },
    )


@router.post("/meetings/{meeting_id}/end-call", status_code=200)
async def end_meeting_call(
    meeting_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: Member = Depends(get_current_user),
):
    """挂断会议：标记完成 + 启动 Celery 任务 + 返回进度 WS URL"""
    import datetime

    result = await db.execute(select(Meeting).where(Meeting.id == meeting_id))
    meeting = result.scalar_one_or_none()
    if not meeting:
        raise NotFoundException("会议")

    # 校验用户是参与者
    part_result = await db.execute(
        select(MeetingParticipant).where(
            MeetingParticipant.meeting_id == meeting_id,
            MeetingParticipant.member_id == current_user.id,
        )
    )
    if not part_result.scalar_one_or_none():
        raise ForbiddenException("非会议参与者")

    # 更新状态
    # 2026-12-04：这里原先标 `completed` —— 流水线**还没跑**就宣称完成，是状态字段在说谎
    # （流水线要跑十几分钟；失败时才会被覆盖成 error）。与 stop-recording 同口径标 processing。
    meeting.status = "processing"
    meeting.end_time = datetime.datetime.utcnow()
    await db.commit()

    # 初始化进度
    await init_progress(meeting_id)

    # 启动 Celery
    post_meeting_process.delay(meeting_id)

    return {
        "status": "ended",
        "meeting_id": meeting_id,
        "progress_ws_url": f"/api/v1/ws/meeting/{meeting_id}/progress",
    }


# 2026-07-12 死代码清理: 删除 DELETE /meetings/{id}/audio handler
# 原因: audio_archive_service.py 已删 (孤儿), model 列已 drop (alembic 059)
# handler 唯一作用 = 软删除 audio_archive_url, 列已不存在, handler 必 500


@router.get("/meetings/{meeting_id}/related")
async def get_related_meetings(
    meeting_id: int,
    top_k: int = 3,
    db: AsyncSession = Depends(get_db),
    current_user: Member = Depends(get_current_user),
):
    """返回与该会议最相似的 top-k 历史会议"""
    from app.services.meeting_service import find_related_meetings
    return await find_related_meetings(db, meeting_id, top_k)


@router.post("/meetings/{meeting_id}/related", status_code=200)
async def set_related_meetings(
    meeting_id: int,
    related_ids: list[int],
    db: AsyncSession = Depends(get_db),
    current_user: Member = Depends(get_current_user),
):
    """手动设置会议关联（人类选抨）"""
    from app.services.meeting_service import link_related_meetings
    await link_related_meetings(db, meeting_id, related_ids)
    return {"status": "linked", "count": len(related_ids)}


# === Wave 3b: 议程端点 ===
@router.patch("/meetings/{meeting_id}/agenda", status_code=200)
async def update_meeting_agenda(
    meeting_id: int,
    agenda: list,
    db: AsyncSession = Depends(get_db),
    current_user: Member = Depends(get_current_user),
):
    """通话中更新议程（手动勾选完成 / 模板应用后写入）"""
    meeting = (await db.execute(
        select(Meeting).where(Meeting.id == meeting_id)
    )).scalar_one_or_none()
    if not meeting:
        raise NotFoundException("会议")
    meeting.agenda = agenda
    await db.commit()
    await db.refresh(meeting)
    return {"status": "updated", "agenda": agenda}
