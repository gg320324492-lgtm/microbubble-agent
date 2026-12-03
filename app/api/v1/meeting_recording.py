"""录音会议 API — 创建/上传/停止/获取音频

录音机模式：零配置开录 → 上传 MinIO → 触发后处理
阶段 3（2026-06-12）：新增分片上传端点（边录边传）— PUT /audio-chunk,
POST /merge-chunks, GET /upload-status。
"""

from datetime import datetime, timezone
from fastapi import APIRouter, UploadFile, File, Query, Body, HTTPException, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from app.config import settings
from app.core.database import get_db
from app.core.security import get_current_user
from app.models.member import Member
from app.models.meeting import Meeting
from app.services.file_service import file_service
from app.services.faststart import run_faststart

from app.services.chunked_upload_service import chunked_upload_service
from app.services.audio_metadata import ffprobe_duration_async
from app.services.meeting_recovery import (
    evaluate_recovery,
    normalize_media_duration,
    MIN_REPROCESS_AUDIO_SECONDS,
)

router = APIRouter()


@router.post("/meetings/start-recording")
async def start_recording(
    request: Request,
    current_user: Member = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """创建录音会议（零配置，自动生成标题）

    2026-07-16 +060: 加 Request 参数接收 User-Agent header 落库, 便于事后排查
       兼容性失败是哪类设备 (HarmonyOS ArkWeb / iOS Safari / 企业微信 X5 等)。
    """
    # 2026-07-16 +060: 截断 UA 防爆, VARCHAR(500) 上限
    user_agent = (request.headers.get('User-Agent') or '')[:settings.MEETING_USER_AGENT_MAX_LEN]
    now = datetime.now(timezone.utc).replace(tzinfo=None)  # 转为 naive datetime 适配 TIMESTAMP WITHOUT TIME ZONE
    meeting = Meeting(
        title="正在听会",  # 占位，commit 拿到 id 后补全为 "正在听会（ID {id}）"
        start_time=now,
        status="recording",
        recording_started_at=now,
        upload_status="pending",
        last_chunk_index=-1,  # 显式置 -1 便于孤儿扫描判断
        created_by=current_user.id,
        user_agent=user_agent,  # 2026-07-16 +060
    )
    db.add(meeting)
    await db.commit()
    await db.refresh(meeting)
    # 用真实 id 补全占位 title（与前端"正在听会（ID X）"格式对齐 — 旧版"听会 MM-DD HH:MM"
    # 时戳格式用户反馈不直观，"ID X" 明确表示录音中 + 数据库 id 标识）
    meeting.title = f"正在听会（ID {meeting.id}）"
    await db.commit()
    await db.refresh(meeting)
    return {
        "id": meeting.id,
        "title": meeting.title,
        "status": meeting.status,
        "recording_started_at": meeting.recording_started_at.isoformat(),
    }


@router.post("/meetings/{meeting_id}/upload-audio")
async def upload_audio(
    meeting_id: int,
    file: UploadFile = File(...),
    current_user: Member = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """上传录音文件到 MinIO（兼容旧版一次性上传，新代码优先用 PUT /audio-chunk）

    2026-08-04 P0: 加上 created_by 越权守卫, 防止其他登录用户替换不属于自己的会议录音.
    一次性上传成功时同时置 total_chunks=1 / last_chunk_index=0, 避免与 `completed`
    状态字段语义不一致. 注意: 此端点不允许 admin 越权, 与 chunk/merge/stop 行为一致.
    """
    result = await db.execute(select(Meeting).where(Meeting.id == meeting_id))
    meeting = result.scalar_one_or_none()
    if not meeting:
        raise HTTPException(status_code=404, detail="会议不存在")
    # 2026-08-04 P0: 越权守卫 (与其他端点一致)
    if meeting.created_by != current_user.id:
        raise HTTPException(status_code=403, detail="仅创建者可上传录音")
    # 2026-11-16 会议 278 修复：orphan cleanup 误杀后，用户手上有完整录音文件时
    # 必须能直接补传到原会议。audio-chunk 早已接受 error，upload-audio 也要对齐。
    # 恢复状态机判为 reupload 时允许整段覆盖（包括短静音 audio_url 的失败会议）：
    # 这类会议的旧 audio_url 本身就是无效证据，覆盖是有意的补救；
    # 而判为 reprocess 的 error+audio_url 会议仍禁止覆盖。
    # ⚠️ 不能用「audio_url 是否存在」直接决定 —— 否则短音频补传链路永远 400。
    recovery = evaluate_recovery(meeting)
    if meeting.status == "error" and meeting.audio_url and recovery["recommended_action"] != "reupload":
        raise HTTPException(
            status_code=400,
            detail="会议已有录音，请直接重新处理，不要覆盖原录音；"
                   "若需补传请先重置分片",
        )
    if not recovery["can_upload"]:
        raise HTTPException(
            status_code=400,
            detail=f"会议当前状态不允许上传录音 ({meeting.status})：{recovery['reasons'][0]}",
        )

    file_data = await file.read()
    if len(file_data) == 0:
        raise HTTPException(status_code=400, detail="文件为空")

    # 2026-09-15 P0 (听会 09-14 事故): 一次性上传的体积守卫。
    # 事故现场: nginx client_max_body_size=50m 直接 RST 掉 162MB 的请求体,
    # 浏览器 axios 只抛 "Network Error" —— 用户完全不知道发生了什么, 也不知道该怎么自救。
    # 现在后端主动给一个 **带明确文案的 413**，前端拿到 detail 就能提示
    # "录音过大, 正在改用分片上传" 或引导用户重试。
    size_mb = len(file_data) / (1024 * 1024)
    if len(file_data) > settings.MAX_ONESHOT_UPLOAD_BYTES:
        logger.warning(
            f"一次性上传体积超限 (会议 {meeting_id}): {size_mb:.1f}MB > "
            f"{settings.MAX_ONESHOT_UPLOAD_BYTES / (1024 * 1024):.0f}MB, 拒绝并要求走分片"
        )
        raise HTTPException(
            status_code=413,
            detail=(
                f"录音体积 {size_mb:.0f}MB 超过一次性上传上限 "
                f"{settings.MAX_ONESHOT_UPLOAD_BYTES // (1024 * 1024)}MB。"
                "请改用分片上传（前端会自动切换），或缩短单次录音时长。"
            ),
        )

    # 上传到 MinIO
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    # 2026-09-15 P0: 按真实容器定扩展名/MIME。原来硬编码 .webm + audio/webm，
    # 而 iOS Safari 的 MediaRecorder 只会产出 audio/mp4 —— 存成 webm 会让
    # 会议详情页的 <audio> 在 iOS 上无法回放。
    container_ext, container_mime = chunked_upload_service.sniff_audio_container(file_data)
    filename = f"recording_{meeting_id}_{timestamp}.{container_ext}"
    upload_result = await file_service.upload_file(
        file_data=file_data,
        filename=filename,
        content_type=file.content_type or container_mime,
        prefix="recordings"
    )

    # 保存 object_name（而非 presigned URL，后者会过期）
    meeting.audio_url = upload_result.get("object_name")
    meeting.upload_status = "completed"
    # 2026-08-04 P0: 一次性上传视为"整段上传完成 1 块", 避免 completed + last_chunk_index=-1/total_chunks=NULL 的矛盾状态
    meeting.last_chunk_index = 0
    meeting.total_chunks = 1
    # W2-7: 用 ffprobe 探测真实媒体时长，写入 media_duration_seconds
    # audio_duration 由 stop-recording 阶段写入(有真实媒体时长时以它为准, 见该处注释)。
    # 2026-11-16 加固：探测失败/时长无效必须 fail-loud —— 否则 reprocess 守卫
    # 会拿到 None 当成"历史会议"放行，静音片段又被误当有效录音（会议 278 类事故）。
    #
    # 2026-12-04 修复（与 merge-chunks 的 20.257 同族）：探测必须在 faststart remux 之后。
    # 实测 229/242/243/247 四场的原始 webm 报 `duration=N/A`（浏览器流式录制的 webm
    # 无 duration metadata），直接 ffprobe 必返回 None ⇒ **合法录音被误判 400 拒绝**。
    # remux 后四场都能正常解析出时长（846/2025/1384/190 秒）。
    # 顺序：await run_faststart（同步等 remux 完成）→ download remux 后对象 → ffprobe。
    media_dur = None
    try:
        faststart_result = await run_faststart(upload_result.get("object_name"))
        if faststart_result.get("error"):
            logger.warning(
                f"upload-audio faststart 失败, 回退探测原始字节 (会议 {meeting_id}): "
                f"{faststart_result['error']}"
            )
            media_dur = await ffprobe_duration_async(file_data)
        else:
            remuxed = await file_service.download_file(upload_result.get("object_name"))
            media_dur = await ffprobe_duration_async(remuxed or file_data)
    except Exception as e:  # noqa: BLE001 — 转成下面的统一 400
        logger.warning(f"upload-audio ffprobe 探测失败 (会议 {meeting_id}): {e}")
    if media_dur is None or media_dur <= 0:
        raise HTTPException(
            status_code=400,
            detail=f"录音文件无法解析有效时长 (duration={media_dur})，请换完整录音文件重试",
        )
    meeting.media_duration_seconds = media_dur
    await db.commit()

    return {"audio_url": meeting.audio_url, "size": len(file_data)}


@router.put("/meetings/{meeting_id}/audio-chunk")
async def upload_audio_chunk(
    meeting_id: int,
    chunk_index: int = Query(..., ge=0),
    # ⚠️ 用普通默认值而不是 Query(False)：本端点会被测试直接调用（不经过 FastAPI），
    # Query 对象在布尔上下文里是 truthy ⇒ 会误走 staging 分支。
    staging: bool = False,
    file: UploadFile = File(...),
    current_user: Member = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """
    上传单个分片（边录边传，2026-06-12 新增）。

    前端每 5s 调一次此端点，MinIO 上存储路径为
    `recordings/{meeting_id}/chunks/chunk_{idx:05d}.webm`。

    失败模式：
    - 4xx 客户端错（参数错 / 状态错）→ 立即抛错，前端停止后续 chunk
    - 5xx 服务端错 → 前端按指数退避重试
    """
    result = await db.execute(select(Meeting).where(Meeting.id == meeting_id))
    meeting = result.scalar_one_or_none()
    if not meeting:
        raise HTTPException(status_code=404, detail="会议不存在")
    # 2026-07-16 修复 (安全加固): 越权守卫 — 任意登录用户可上传分片, 加 created_by 校验
    if meeting.created_by != current_user.id:
        raise HTTPException(status_code=403, detail="仅创建者可上传分片")
    if meeting.status not in ("recording", "error"):
        # 2026-10-08 P0-4 (会议 255 事故): 允许 status='error' 补传
        # —— 误杀的会议若保留 MinIO 分片 (last_chunk_index>=0),
        # 前端可通过此端点补传 chunks, 然后调 POST /reprocess 重启流水线.
        # 不允许 scheduled/completed/processing (后者代表流水线在跑, 补传会污染)。
        raise HTTPException(
            status_code=400,
            detail=f"会议不在录音状态 (status={meeting.status})",
        )

    blob = await file.read()
    if not blob:
        raise HTTPException(status_code=400, detail="chunk 为空")

    if staging:
        # 2026-11-02 会议 265 事故：整段重传先写 staging，**不碰实时分片**。
        # merge 成功后才由 /merge-chunks?source=staging 清理旧分片。
        await chunked_upload_service.save_staged_chunk(meeting_id, chunk_index, blob)
        return {"chunk_index": chunk_index, "size": len(blob), "staging": True}

    # 写 MinIO
    await chunked_upload_service.save_chunk(meeting_id, chunk_index, blob)

    # 原子更新 last_chunk_index（允许乱序到达，保留最大值）
    if (meeting.last_chunk_index is None) or (chunk_index > meeting.last_chunk_index):
        meeting.last_chunk_index = chunk_index
    meeting.total_chunks = (meeting.total_chunks or 0) + 1
    meeting.upload_status = "uploading"
    await db.commit()

    return {
        "chunk_index": chunk_index,
        "size": len(blob),
        "last_chunk_index": meeting.last_chunk_index,
        "total_chunks": meeting.total_chunks,
    }


@router.post("/meetings/{meeting_id}/chunks/reset")
async def reset_chunks_endpoint(
    meeting_id: int,
    current_user: Member = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """清空某会议已上传的所有 chunk，把分片计数复位。

    2026-09-15 P0 新增 (听会 09-14 事故修复链): iOS Safari 的 MediaRecorder
    不遵守 `start(timeslice)`，停止时只拿到一整段 blob。前端在"停止"阶段若
    判定实时分片流不完整，会改为把整段 blob 按固定字节数切片重传 —— 但此时
    MinIO 上可能残留早先零散上传的实时分片，且它们的 chunk_index 会与新切片
    撞号，导致最终 merge 出来的是两份录音交错拼接的垃圾。

    因此重传前必须先复位：删掉 MinIO 上该会议的全部 chunk，并把
    last_chunk_index / total_chunks / audio_url 归零。
    仅允许会议创建者调用；不改变 meeting.status。
    """
    result = await db.execute(select(Meeting).where(Meeting.id == meeting_id))
    meeting = result.scalar_one_or_none()
    if not meeting:
        raise HTTPException(status_code=404, detail="会议不存在")
    if meeting.created_by != current_user.id:
        raise HTTPException(status_code=403, detail="仅创建者可重置分片")
    # 2026-10-08 P0-4 (主指挥复验修正): 状态守卫放宽到 ('recording', 'error')。
    #
    # 为什么 error 也放行:
    #   `useMeetingAudioUpload.js:109` 的 uploadBlobInSlices() **第一步就是调本端点**
    #   （先 reset 服务端已有分片，避免索引撞号合并出交错垃圾音频）。
    #   而会议 255 类事故（orphan cleanup 误杀）后会议正是 status='error'，
    #   若此处仍硬性要求 'recording'，Phase 3 的"用户补录 m4a"链路第一步就 400 卡死。
    #
    # 为什么 processing/completed 仍然必须挡住（原守卫初衷要保留）:
    #   reset 会把 audio_url/upload_status/last_chunk_index/total_chunks 全部清空。
    #   processing 状态代表 ASR→声纹→摘要流水线正在跑，completed 代表已有最终成果，
    #   此时清空 = 直接毁掉已有录音与派生结果，且用户没有任何补救手段。
    if meeting.status not in ("recording", "error"):
        raise HTTPException(
            status_code=400,
            detail=f"会议不在可重传状态 (status={meeting.status}), 拒绝重置分片",
        )

    # 2026-11-16 加固：reset 意味着放弃当前这次录音，心跳必须同步撤销；
    # 否则残留心跳会长期给孤儿清理器"还在录"的假信号（类 20.220）。
    try:
        from app.services.recording_heartbeat import clear_recording_heartbeat
        await clear_recording_heartbeat(meeting_id)
    except Exception as e:  # noqa: BLE001 — best-effort，与 cancel/stop 一致
        logger.warning(f"reset 时清录音心跳失败 (会议 {meeting_id}): {e}")

    try:
        deleted = await chunked_upload_service.delete_chunks(meeting_id)
        # staging 分片也必须清空：否则上一次整段重传遗留的 staging 片会在下次
        # merge?source=staging 时被拼进来，污染本次补传的录音（残留 chunk_index 撞号）。
        deleted += await chunked_upload_service.delete_staged_chunks(meeting_id)
    except Exception as e:
        logger.error(f"重置分片时删除 MinIO chunk 失败 (会议 {meeting_id}): {e}")
        raise HTTPException(status_code=500, detail=f"清空分片失败: {e}")

    # 同时清掉可能的 merged 产物，避免旧 merged 被误当成本次录音
    try:
        await chunked_upload_service.delete_merged(meeting_id)
    except Exception as e:  # noqa: BLE001 — best-effort
        logger.warning(f"清理旧 merged 失败 (会议 {meeting_id}): {e}")

    meeting.last_chunk_index = -1
    meeting.total_chunks = 0
    meeting.audio_url = None
    meeting.upload_status = "pending"
    # 2026-11-16 加固：恢复元数据一并归零，避免旧失败原因/旧时长误导状态机。
    meeting.media_duration_seconds = None
    # 2026-12-04 补齐：audio_duration 也必须归零 —— 原实现只清 media_duration_seconds，
    # 旧墙钟值残留会被 quality_service 的
    # `media_dur = media_duration_seconds or audio_duration` 回退读到，
    # 让"已无音频"的会议带着一个旧时长参与 drift 计算（时长字段说谎，类 20.220）。
    meeting.audio_duration = None
    meeting.error_reason = None
    await db.commit()

    logger.info(f"会议 {meeting_id} 分片已复位: 删除 {deleted} 个 chunk")
    return {"meeting_id": meeting_id, "deleted_chunks": deleted, "reset": True}


@router.post("/meetings/{meeting_id}/merge-chunks")
async def merge_chunks_endpoint(
    meeting_id: int,
    mode: str = Query(
        "auto",
        pattern="^(auto|ffmpeg|raw)$",
        description="auto=按首片容器嗅探自动选; ffmpeg=concat demuxer (实时 webm 分片); "
                    "raw=字节级拼接 (整段 blob 的字节切片)",
    ),
    # 同样用普通默认值：测试会直接调用本函数，Query 对象会让 source != "staging"
    # 的判断仍然成立，但传参语义不直观；这里手动校验。
    source: str = "live",
    auto_stop: bool = False,
    # 2026-12-01 会议296: 显式允许合并分片缺口（默认 False）。
    # 只在调用方明确接受"丢失几秒音频"时置 True —— 例如测试会议/事故恢复，
    # 不能让自动兜底路径悄悄启用，否则缺片会被静默拼进正式会议。
    allow_gaps: bool = Query(
        False,
        description="显式允许分片编号缺口 (产物会丢失缺失的那几秒音频)，默认关闭",
    ),
    current_user: Member = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """
    合并该会议的所有 chunk 成完整音频文件。

    2026-11-29: 新增 auto_stop。前端点击结束后由服务端在合并成功时直接触发
    stop-recording，避免页面关闭/跳转后 stop 请求没发出、会议卡在 recording。

    调用时机：用户点"结束听会"（在 stop-recording 之前调一次）。
    失败模式：若 MinIO 上无 chunk，返回 400（前端应 fallback 提示）。

    2026-09-15 P0: 新增 `mode` 参数。这是听会 09-14 事故的第二段修复 ——
    - iOS Safari 整段切片: 每片只是同一个 MP4 容器的**原始字节区间**，不是
      独立可解析的媒体文件 → ffmpeg 解析必失败，必须走字节级拼接
    - 桌面 Chrome 实时分片: **只有首片带 EBML header**，后续片是裸 WebM
      cluster —— ffmpeg concat demuxer 会**静默丢弃** (rc=0, 产物只剩首片,
      会议 253 事故)。现在 merge_chunks 内置产物完整性校验, 校验不过自动
      回退 raw; raw 对实时分片本就正确 (分片按序拼接 = 还原原始字节流)。
    `auto` 会下载首片嗅探文件头自动选择，并在 ffmpeg 失败时回退到 raw。

    2026-11-02 会议 265 事故: 新增 `source=staging`。整段重传的分片先写到
    staging 前缀（不碰实时分片），由本端点合并成 merged 文件；**合并成功后**
    才清理实时分片。旧前端先 chunks/reset 再重传 ⇒ 浏览器中途关闭时连已经
    上传好的实时分片一起丢，服务器只剩 24MB。
    合并产物明显短于录音墙钟时（should_preserve_chunks）保留分片不删。
    """
    result = await db.execute(select(Meeting).where(Meeting.id == meeting_id))
    meeting = result.scalar_one_or_none()
    if not meeting:
        raise HTTPException(status_code=404, detail="会议不存在")
    # 2026-07-16 修复 (安全加固): 越权守卫
    if meeting.created_by != current_user.id:
        raise HTTPException(status_code=403, detail="仅创建者可合并分片")

    # 2026-11-16 会议 278 加固：merge 会改写 audio_url 并删分片，
    # 只允许录音中或失败恢复态；processing/completed 再合并会毁掉流水线输入。
    # can_merge 对 error+无 audio 也为 True（补传链路需要），此处显式按状态守卫：
    # processing / completed 一律拒绝，recording / error 放行给后续 chunk 校验。
    if meeting.status not in ("recording", "error"):
        raise HTTPException(
            status_code=400,
            detail=f"会议状态不允许合并分片 (status={meeting.status})",
        )

    if source not in ("live", "staging"):
        raise HTTPException(status_code=422, detail="source 必须是 live 或 staging")

    if source == "staging":
        # staging 上传不更新 last_chunk_index ⇒ 用对象列表判空
        staged_chunks = await chunked_upload_service.list_staged_chunks(meeting_id)
        if not staged_chunks:
            raise HTTPException(
                status_code=400,
                detail="无可合并的暂存分片 (staging 为空)",
            )
    else:
        staged_chunks = []
        if (meeting.last_chunk_index is None) or (meeting.last_chunk_index < 0):
            raise HTTPException(
                status_code=400,
                detail=f"无可合并的 chunk (last_chunk_index={meeting.last_chunk_index})"
            )

    # auto: 嗅探首片决定合并策略（staging 是整段 blob 的字节切片 ⇒ 固定 raw）
    effective_mode = mode
    if source == "staging":
        effective_mode = "raw"
    elif mode == "auto":
        effective_mode = "ffmpeg"
        try:
            chunks = await chunked_upload_service.list_chunks(meeting_id)
            if chunks:
                first = await file_service.download_file(chunks[0]["object_name"])
                ext, _ = chunked_upload_service.sniff_audio_container(first or b"")
                # mp4/m4a = 整段 blob 的字节切片 (iOS Safari) → 必须字节拼接
                effective_mode = "raw" if ext in ("m4a", "mp3", "ogg", "wav") else "ffmpeg"
        except Exception as e:  # noqa: BLE001 — 嗅探失败退回 ffmpeg 老路径
            logger.warning(f"合并模式嗅探失败 (会议 {meeting_id}): {e}, 退回 ffmpeg")

    try:
        if source == "staging":
            merged_object_name = await chunked_upload_service.merge_staged_raw(meeting_id)
        elif effective_mode == "raw":
            merged_object_name = await chunked_upload_service.merge_chunks_raw(
                meeting_id, allow_gaps=allow_gaps,
            )
        else:
            try:
                merged_object_name = await chunked_upload_service.merge_chunks(meeting_id)
            except Exception as ffmpeg_err:
                # 兜底: ffmpeg 解析不了的分片集合，用字节拼接再试一次
                logger.warning(
                    f"ffmpeg 合并失败, 回退字节拼接 (会议 {meeting_id}): {ffmpeg_err}"
                )
                effective_mode = "raw"
                merged_object_name = await chunked_upload_service.merge_chunks_raw(
                    meeting_id, allow_gaps=allow_gaps,
                )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"合并 chunk 失败: {e}")
        meeting.upload_status = "failed"
        meeting.error_reason = f"merge failed: {e}"
        await db.commit()
        raise HTTPException(status_code=500, detail=f"合并失败: {e}")

    # 更新会议字段
    meeting.audio_url = merged_object_name
    meeting.upload_status = "completed"
    # 2026-12-03 会议 305 实证: raw 字节拼接的 webm 没有 duration metadata,
    # 直接 ffprobe 必返回 None; faststart 的 ffmpeg -c copy remux 才会写入 duration。
    # 原实现先 fire-and-forget 起 faststart 再探测 → 两者竞争同一个 MinIO object,
    # 探测可能拿到旧(raw)对象, 也可能拿到重写中的半成品。
    # 修法: **先 await faststart 完成, 再下载 remux 后的对象探测**, 严格串行。
    # 副作用: merge 端点多等 faststart(秒级, 实测 21 片 205KB 会议 <1s),
    # 换来 media_duration_seconds 不再被墙钟差(303 记成 359s / 实际 5.8s)冒充。
    try:
        faststart_result = await run_faststart(merged_object_name)
        if faststart_result.get("error"):
            logger.warning(
                f"merge-chunks faststart 失败, 尝试直接探测原对象 (会议 {meeting_id}): "
                f"{faststart_result['error']}"
            )
        merged_bytes = await file_service.download_file(merged_object_name)
        if merged_bytes:
            media_dur = await ffprobe_duration_async(merged_bytes)
            if media_dur is not None and media_dur > 0:
                meeting.media_duration_seconds = media_dur
            else:
                logger.warning(
                    f"merge-chunks ffprobe 未取得有效时长 (会议 {meeting_id}): "
                    f"duration={media_dur}, bytes={len(merged_bytes)}"
                )
    except Exception as e:  # noqa: BLE001 — best-effort 兜底
        logger.warning(f"merge-chunks ffprobe 探测失败 (会议 {meeting_id}): {e}")
    await db.commit()

    # 2026-11-02 会议 265 事故：合并产物明显短于录音区间 ⇒ 保留分片不删（最后证据）
    expected_sec = None
    if meeting.recording_started_at:
        end = meeting.recording_ended_at or datetime.now(timezone.utc).replace(tzinfo=None)
        expected_sec = (end - meeting.recording_started_at).total_seconds()
    preserve_chunks = chunked_upload_service.should_preserve_chunks(
        meeting.media_duration_seconds, expected_sec
    )

    if preserve_chunks:
        logger.warning(
            f"[merge] 会议 {meeting_id} 合并产物 {meeting.media_duration_seconds}s "
            f"明显短于录音区间 {expected_sec:.0f}s ⇒ 保留分片不删（防 265 类事故）"
        )
    else:
        # 顺手清掉 chunks
        try:
            deleted = await chunked_upload_service.delete_chunks(meeting_id)
            logger.info(f"会议 {meeting_id} 合并后清理 {deleted} 个 chunk")
        except Exception as e:
            logger.warning(f"清理 chunk 失败 (会议 {meeting_id}): {e}")

        # staging 是这次整段重传的中间产物；只有合并成功且产物完整时才清理
        try:
            staged_deleted = await chunked_upload_service.delete_staged_chunks(meeting_id)
            if staged_deleted:
                logger.info(f"会议 {meeting_id} 合并后清理 {staged_deleted} 个暂存分片")
        except Exception as e:
            logger.warning(f"清理暂存分片失败 (会议 {meeting_id}): {e}")

    processing_started = False
    processing_result = None
    if auto_stop and meeting.status == "recording":
        # 复用 stop-recording 的状态迁移/Celery 触发逻辑；此时 audio_url 已就绪，
        # 不会再走自动 merge。
        processing_result = await stop_recording(
            meeting_id=meeting_id, current_user=current_user, db=db
        )
        processing_started = True

    return {
        "audio_url": meeting.audio_url,
        "chunks_merged": len(staged_chunks) if source == "staging" else (meeting.last_chunk_index + 1),
        "merge_mode": effective_mode,
        "source": source,
        "chunks_preserved": preserve_chunks,
        "processing_started": processing_started,
        "processing": processing_result,
    }


@router.get("/meetings/{meeting_id}/recording-heartbeat")
async def get_recording_heartbeat(
    meeting_id: int,
    current_user: Member = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """只读查询录音心跳：恢复会话前判断这条会议是否真的还在录音。

    2026-11-23：旧前端只看 status='recording' 会复活服务端残留的旧会议。
    这里返回 alive=Redis 心跳是否存在；调用方必须同时检查会议状态与 alive。
    """
    result = await db.execute(select(Meeting).where(Meeting.id == meeting_id))
    meeting = result.scalar_one_or_none()
    if not meeting:
        raise HTTPException(status_code=404, detail="会议不存在")
    if meeting.created_by != current_user.id:
        raise HTTPException(status_code=403, detail="仅创建者可查询录音心跳")

    from app.services.recording_heartbeat import read_recording_heartbeat
    heartbeat = await read_recording_heartbeat(meeting_id)
    return {
        "meeting_id": meeting_id,
        "alive": bool(heartbeat),
        "status": meeting.status,
        "session_id": heartbeat.get("session_id") if heartbeat else None,
        "phase": heartbeat.get("phase") if heartbeat else None,
    }


@router.post("/meetings/{meeting_id}/live-transcribe")
async def live_transcribe(
    meeting_id: int,
    request: Request,
    current_user: Member = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """会议中实时字幕（最小版本）：前端每 5s 发 16kHz mono int16 PCM。

    只调用线上 MiniMax asr-1.0，不落库、不参与最终 transcript；
    结束后仍走原有的正式 ASR/声纹/纪要链路。
    """
    result = await db.execute(select(Meeting).where(Meeting.id == meeting_id))
    meeting = result.scalar_one_or_none()
    if not meeting:
        raise HTTPException(status_code=404, detail="会议不存在")
    if meeting.created_by != current_user.id:
        raise HTTPException(status_code=403, detail="仅创建者可实时转写")
    if meeting.status != "recording":
        return {"text": "", "reason": "meeting_not_recording"}

    pcm_bytes = await request.body()
    if len(pcm_bytes) < 3200:  # < 0.1s @16k mono int16
        return {"text": ""}
    # 防止误传超长 body（>15s）；实时字幕只接受短窗
    if len(pcm_bytes) > 2 * 16000 * 15:
        raise HTTPException(status_code=413, detail="实时音频窗口过长")

    from app.services.minimax_asr_service import transcribe_full_audio
    try:
        segments, meta = await transcribe_full_audio(pcm_bytes, sample_rate=16000)
    except Exception as e:  # noqa: BLE001 — 在线 ASR 不可用时前端静默停止字幕
        logger.warning(f"实时字幕 ASR 失败 (会议 {meeting_id}): {e}")
        raise HTTPException(status_code=503, detail="在线 ASR 暂不可用")
    text = "".join((seg.get("text") or "") for seg in segments).strip()
    return {"text": text, "backend": meta.get("backend", "minimax-asr-1.0")}


@router.post("/meetings/{meeting_id}/recording-heartbeat")
async def recording_heartbeat(
    meeting_id: int,
    payload: dict | None = Body(default=None),
    current_user: Member = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """录音存活心跳（2026-09-15 P0 新增）。

    修的问题：会议 250 在 09-14 19:38:34 由杜同贺（iPhone）创建并开始听会，
    20:14:58 被 orphan_meeting_cleanup 判定"录音超过 30min 未 stop"标记为 error
    —— 但用户当时**仍在录音中**（21:18 才点停止）。原因是孤儿清理只看
    `recording_started_at < now - 30min`，完全不关心前端是否还活着，
    于是任何超过 30 分钟的会议都会被误杀。

    这里提供一个低成本存活信号：录音页面每 60s 调一次本端点，写一个
    Redis key（TTL 300s）。cleanup 扫描时若 key 仍存在则跳过该会议。
    这样"长会议"和"真孤儿（刷新/关页面走后无人再发心跳）"可以区分开。

    只做 Redis 写 + 轻量 DB 校验，不 commit，不污染 updated_at。
    """
    result = await db.execute(select(Meeting).where(Meeting.id == meeting_id))
    meeting = result.scalar_one_or_none()
    if not meeting:
        raise HTTPException(status_code=404, detail="会议不存在")
    if meeting.created_by != current_user.id:
        raise HTTPException(status_code=403, detail="仅创建者可上报录音心跳")

    # 2026-11-23：终态会议不可续录。拒绝为 completed/processing 等状态续写心跳，
    # 避免前端拿旧 URL 或 sessionStorage 制造“仍在录音”的假信号。
    if meeting.status not in ("recording", "error"):
        return {
            "meeting_id": meeting_id,
            "alive": False,
            "status": meeting.status,
            "reason": "meeting_not_recordable",
        }

    # 直接单测调用（不经过 FastAPI）时默认值可能是 Body 对象；真实请求则为 dict/None。
    # 非 dict 一律按空 payload 处理，保持老调用兼容。
    if not isinstance(payload, dict):
        payload = {}
    session_id = payload.get("session_id")
    phase = payload.get("phase")
    # 不信任前端自由文本：未知 phase 统一降级为 recording（与前端 normalizePhase 同语义）。
    if phase not in ("recording", "finalizing", "uploading"):
        phase = "recording"

    from app.services.recording_heartbeat import touch_recording_heartbeat
    ok = await touch_recording_heartbeat(meeting_id, session_id=session_id, phase=phase)
    return {"meeting_id": meeting_id, "alive": bool(ok), "status": meeting.status}


@router.post("/meetings/{meeting_id}/recording-presence")
async def recording_presence(
    meeting_id: int,
    current_user: Member = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """录音 presence 信号 (2026-10-08 P0-1 后端配套, P0-3 前端 pagehide 触发)

    用途: 前端 pagehide / sendBeacon 通知后端 "页面离开" —— 这是个软信号,
    与 Redis heartbeat key (强信号: 心跳仍在 = 录音在跑) 互补:

    - Redis key 仍在 → 强信号 → cleanup 跳过
    - Redis key 消失 + presence_at < 30min → 软信号 → cleanup 降级处理 (不立即判死)
    - Redis key 消失 + presence_at > 30min 或从未记录 → 视为真孤儿 → 走原清理逻辑

    sendBeacon body 不能 JSON (iOS 限制), 后端必须 accept application/x-www-form-urlencoded
    或 text/plain. FastAPI 默认解析 form 表单 (Form() 依赖), 这里只读 presence_at 字段做幂等更新.

    不 commit Redis / 状态字段, 仅落库 recording_presence_at (一个 timestamp).
    """
    from datetime import datetime, timezone
    result = await db.execute(select(Meeting).where(Meeting.id == meeting_id))
    meeting = result.scalar_one_or_none()
    if not meeting:
        raise HTTPException(status_code=404, detail="会议不存在")
    if meeting.created_by != current_user.id:
        raise HTTPException(status_code=403, detail="仅创建者可上报录音 presence")

    # 仅在录音态下记录 presence —— 已 stop 的会混淆或终止态不应被覆盖
    if meeting.status != "recording":
        # 幂等返回 —— 不抛错, sendBeacon 已 fire 不能重发
        return {
            "meeting_id": meeting_id,
            "presence_recorded": False,
            "reason": f"meeting not in recording state (status={meeting.status})",
        }

    meeting.recording_presence_at = datetime.now(timezone.utc).replace(tzinfo=None)
    await db.commit()
    return {
        "meeting_id": meeting_id,
        "presence_recorded": True,
        "presence_at": meeting.recording_presence_at.isoformat(),
    }


@router.post("/meetings/{meeting_id}/reprocess")
async def reprocess_meeting(
    meeting_id: int,
    current_user: Member = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """把 status='error' 的会议改回 processing 并触发 Celery 后处理链重新跑 (2026-10-08 P0-4).

    用途: 会议 255 类场景 —— orphan cleanup 把会议误判 error 但其实用户仍在录音 / 音频
    还能补救. 通过此端点让用户能自救: 先 PUT /audio-chunk 补传分片 (audio-chunk 已扩展
    接受 error 状态) → 再 POST /merge-chunks?mode=auto|raw → 再 POST /reprocess 重启流水线.

    守卫:
    - **任意已登录成员**均可调用 (2026-11-09 主指挥: 重跑权限放开给所有人)。
      改前只允许 created_by == current_user.id, 导致「别人录的会议失败了, 我看得见
      但点不动」—— 本项目 2026-09-05 已把角色扁平化 (全员等权), 重跑是**幂等的补救**
      而非越权写他人数据, 且已写审计 (action=meeting_reprocess), 保留归属即可追溯。
      ⚠️ 其余端点 (audio-chunk / merge-chunks / stop-recording) **仍保留** created_by 守卫 ——
      那些是「改写录音数据」, 与「重跑已存在的录音」性质不同, 本次不放宽。
    - status 必须 == 'error'
    - 2026-11-16 加固: 必须 audio_url 非空（仅有 chunks 不够，会议 278 的 4s 静音分片
      曾据此跑完整流水线）; media_duration_seconds 在 (0, 30) 视为短静音产物拒绝重跑;
      None 兼容历史会议。条件 UPDATE error → processing 保证并发只派发一次。
    """
    result = await db.execute(select(Meeting).where(Meeting.id == meeting_id))
    meeting = result.scalar_one_or_none()
    if not meeting:
        raise HTTPException(status_code=404, detail="会议不存在")
    # 2026-11-16 会议 278 加固：所有守卫由纯函数统一判定，避免"看状态猜动作"。
    recovery = evaluate_recovery(meeting)
    if not recovery["can_reprocess"]:
        raise HTTPException(
            status_code=400,
            detail="当前状态不允许 reprocess：" + "；".join(recovery["reasons"]),
        )

    # 显式 hard guard（与纯函数一致，便于静态阅读与未来规则漂移时 fail closed）：
    # 1) 必须 audio_url 非空：仅有 chunks 的 error 会议不能重跑（278 只有 4s 静音）。
    if not meeting.audio_url:
        raise HTTPException(
            status_code=400,
            detail="会议无合并后的音频 (audio_url 为空), 无法重跑. "
                   "请先 PUT /audio-chunk 补传, 再 POST /merge-chunks 合并, 再 POST /reprocess",
        )
    # 2) 0 < media_duration_seconds < 30 视为疑似空/静音产物，拒绝重跑；
    #    None 兼容历史会议（当时还未记录 media_duration_seconds）。
    media_duration = getattr(meeting, "media_duration_seconds", None)
    media_duration_value = normalize_media_duration(media_duration)
    if media_duration_value is not None and media_duration_value < MIN_REPROCESS_AUDIO_SECONDS:
        # 0 秒 / 负值与短静音同样无效，必须拒绝（None 仍兼容历史会议）。
        raise HTTPException(
            status_code=400,
            detail=(
                f"合并音频疑似空/静音（media_duration_seconds={media_duration}s "
                f"< {MIN_REPROCESS_AUDIO_SECONDS}s），请补传完整录音后再重跑"
            ),
        )

    # 并发幂等：条件 UPDATE error → processing，只有抢到的请求才能派发 Celery。
    # 数据库层原子条件更新；mock DB 下 rowcount 未设置时按 >=0 视为抢到（保持既有测试）。
    from sqlalchemy import update as sqlalchemy_update
    claim = await db.execute(
        sqlalchemy_update(Meeting)
        .where(Meeting.id == meeting_id)
        .where(Meeting.status == "error")
        .values(status="processing", error_reason=None)
    )
    claimed = getattr(claim, "rowcount", 1)
    # 只对真实整数 0 判冲突（mock DB 的 rowcount 是 MagicMock，按抢到处理）。
    if isinstance(claimed, int) and claimed == 0:
        raise HTTPException(
            status_code=409,
            detail="会议状态已被其他请求更新，reprocess 已由该请求触发，请勿重复提交",
        )
    meeting.status = "processing"
    meeting.error_reason = None
    # recording_ended_at 已经在 stop-recording 或 cleanup 时填过了, 这里不动
    await db.commit()

    # 触发 Celery 后处理链 (与 stop-recording 同款)
    from app.services.post_meeting_tasks import post_meeting_process
    post_meeting_process.delay(meeting.id)

    # 写审计 (best-effort)
    # 2026-10-08 主指挥复验修正: action 必须是 audit_service.VALID_ACTIONS 白名单里的值,
    # 否则会 fallback 成 'read' 并打 warning = 审计语义丢失。
    # 触发来源放进 metadata（不带 trigger 键是因为 SAFE_META_KEYS 白名单会把它 sanitize 掉,
    # 但传参保持与 admin_meetings.py 的 meeting_reprocess 一致的形状, 便于将来扩白名单时自动生效）。
    try:
        from app.services.audit_service import AuditService
        await AuditService.log(
            db,
            user_id=current_user.id,
            ip_address=None,
            user_agent=None,
            method="POST",
            path=f"/api/v1/meetings/{meeting_id}/reprocess",
            action="meeting_reprocess",
            resource_type="meeting",
            resource_id=meeting_id,
            status_code=200,
            # 2026-11-09: 重跑权限已放开给全体成员 ⇒ 审计里必须留下
            # 「谁触发的 / 会议归属是谁」, 否则无法区分"本人重跑"与"他人代重跑"。
            metadata={
                "trigger": "user_recovery_after_orphan_cleanup",
                "meeting_created_by": meeting.created_by,
                "triggered_by_is_owner": meeting.created_by == current_user.id,
            },
        )
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[Audit] user-reprocess 审计失败: {e}")

    return {
        "meeting_id": meeting.id,
        "status": "processing",
        "message": "会议已重置为 processing, Celery 流水线已触发",
    }


@router.get("/meetings/{meeting_id}/upload-status")
async def get_upload_status(
    meeting_id: int,
    current_user: Member = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """
    查询分片上传状态。供前端刷新页面后恢复上传使用。
    """
    result = await db.execute(select(Meeting).where(Meeting.id == meeting_id))
    meeting = result.scalar_one_or_none()
    if not meeting:
        raise HTTPException(status_code=404, detail="会议不存在")
    # 2026-11-16 复核：reprocess 故意对全体已登录成员开放（主指挥 2026-11-09），
    # 前端先 probe 本端点再渲染恢复 UI。若此处 403，非创建者看不到 recovery 判定，
    # "全体可用"在界面上等于不可用。因此不再拒绝非 owner；
    # 但 audio_url（对象存储路径）仅 owner 可见，其他字段（时长/恢复动作）保持脱敏可读。
    is_owner = meeting.created_by == current_user.id
    return {
        "meeting_id": meeting_id,
        "status": meeting.status,
        "upload_status": meeting.upload_status,
        "last_chunk_index": meeting.last_chunk_index,
        "total_chunks": meeting.total_chunks,
        "audio_url": meeting.audio_url if is_owner else None,
        # 2026-11-16: 恢复链路必须能判断合并产物是不是只有容器头的短静音文件。
        "media_duration_seconds": meeting.media_duration_seconds,
        # 前后端同源恢复判定：前端只读按此矩阵渲染，不再自行猜。
        "recovery": evaluate_recovery(meeting),
    }


@router.post("/meetings/{meeting_id}/stop-recording")
async def stop_recording(
    meeting_id: int,
    current_user: Member = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """
    停止录音，触发后处理。

    阶段 4 新增硬校验（2026-06-12 防御机制）：
    - 必须 last_chunk_index >= 0（至少收到一个 chunk）
    - 必须 audio_url 非空（旧版一次性上传）或 upload_status='completed'（新版 chunked）
    - 否则返回 400，会议保持 'recording' 状态（不触发 Celery）

    2026-07-16 安全加固: 加 created_by 越权守卫, 防止其他用户停止他人会议。
    """
    result = await db.execute(select(Meeting).where(Meeting.id == meeting_id))
    meeting = result.scalar_one_or_none()
    if not meeting:
        raise HTTPException(status_code=404, detail="会议不存在")
    # 2026-07-16 修复 (安全加固): 越权守卫
    if meeting.created_by != current_user.id:
        raise HTTPException(status_code=403, detail="仅创建者可停止录音")
    if meeting.status != "recording":
        raise HTTPException(status_code=400, detail="会议不在录音状态")

    # ★ 校验：必须已上传音频
    last_idx = meeting.last_chunk_index
    has_audio = bool(meeting.audio_url) or (last_idx is not None and last_idx >= 0)
    if not has_audio:
        # 标 upload_status 让前端能区分失败原因
        meeting.upload_status = "never_uploaded"
        meeting.error_reason = "录音结束但未收到任何音频（last_chunk_index={}）".format(last_idx)
        await db.commit()
        raise HTTPException(
            status_code=400,
            detail=(
                "音频上传不完整 (last_chunk_index={}, audio_url={})。"
                " 请刷新页面让前端自动补传，或重新录制。"
            ).format(last_idx, meeting.audio_url)
        )

    # ★ 兜底：如果走 chunked 但还没 merge，尝试自动 merge
    # 2026-09-15 P0 修复: 原实现只调 merge_chunks() 然后 db.refresh()，但 service 层
    # 不回写 Meeting 字段 → refresh 后 audio_url 依然是 None，会议"有音频但库里没记录"。
    # 现在显式接收 service 返回的 object_name 并落库；同时对 ffmpeg 解析不了的分片
    # 集合回退到字节级拼接（iOS Safari 整段 blob 切片场景）。
    if meeting.upload_status == "uploading" and not meeting.audio_url:
        try:
            logger.info(f"stop-recording 自动 merge 会议 {meeting_id} 的 chunks")
            try:
                merged_name = await chunked_upload_service.merge_chunks(meeting_id)
            except Exception as ffmpeg_err:
                logger.warning(
                    f"stop-recording ffmpeg 合并失败, 回退字节拼接 (会议 {meeting_id}): {ffmpeg_err}"
                )
                merged_name = await chunked_upload_service.merge_chunks_raw(meeting_id)
            meeting.audio_url = merged_name
            meeting.upload_status = "completed"
            # 2026-11-16 加固：merged_name 为空代表 merge 服务"看似成功但没给产物"，
            # 必须 fail loud。
            if not merged_name:
                raise RuntimeError("自动 merge 未返回 object_name")
            # 2026-12-04 补齐（类 20.260：同族判据必须全路径一起修）：
            # 原注释以「2h+ 会议上百 MB，下载可能 OOM」为由在此**不探测时长**，
            # 后果是 media_duration_seconds 留 NULL ⇒ 下方
            # `int(media_duration_seconds or delta.total_seconds())` 用墙钟差冒充媒体时长
            # （303 记成 359s / 真实 5.8s 同型）。merge-chunks 路径已改为
            # `await run_faststart → download → ffprobe` 并在 307（2h / 110MB）实测通过，
            # 本路径按同一模式补齐，保持三条时长探测路径一致。
            # 探测失败只记 warning，不阻断 stop-recording（时长缺失优于收尾失败）。
            try:
                await run_faststart(merged_name)
                merged_bytes = await file_service.download_file(merged_name)
                if merged_bytes:
                    media_dur = await ffprobe_duration_async(merged_bytes)
                    if media_dur is not None and media_dur > 0:
                        meeting.media_duration_seconds = media_dur
                    else:
                        logger.warning(
                            f"stop-recording 自动 merge 后 ffprobe 未取得有效时长 "
                            f"(会议 {meeting_id}): duration={media_dur}, "
                            f"bytes={len(merged_bytes)}"
                        )
            except Exception as probe_err:  # noqa: BLE001 — best-effort，不阻断收尾
                logger.warning(
                    f"stop-recording 自动 merge 后探测时长失败 (会议 {meeting_id}): {probe_err}"
                )
            await db.commit()
        except Exception as e:
            logger.error(f"自动 merge 失败: {e}")
            meeting.upload_status = "failed"
            meeting.error_reason = f"merge failed: {e}"
            await db.commit()
            raise HTTPException(status_code=500, detail=f"音频合并失败: {e}")

    now = datetime.now(timezone.utc).replace(tzinfo=None)  # 转为 naive datetime 适配 TIMESTAMP WITHOUT TIME ZONE
    meeting.recording_ended_at = now
    meeting.end_time = now
    meeting.status = "processing"

    # 计算录音时长
    # ⚠️ 2026-10-31 修: 原来这里只写**录音会话墙钟差** ⇒ 在「导入/补传/续传」路径下
    #    它等于**导入耗时**(实测 1 秒) 而媒体是 77 分钟 ⇒ 质量门禁的 audio_drift
    #    判据算出 |4631-1|/1 = 4630 ⇒ 463000% ⇒ **假失败**(会议 263 实测)。
    #    同一坑已出现三次(259: audio_duration=39 而真实 8669 秒; 262/263: 导入耗时)。
    #
    # ⚠️ 2026-12-04 主指挥拍板: **拿不到媒体时长时写 NULL，不再回退墙钟差**。
    #    墙钟差包含页面停留/离开/人工补救时间（303 记成 359s 而真实 5.8s，差 62 倍），
    #    用它冒充媒体时长就是**状态字段说谎**（类 20.220）：前端会显示一个假时长，
    #    quality_service 的 `media_dur = media_duration_seconds or audio_duration`
    #    还会拿这个假值算 drift。
    #    写 NULL 的后果是「时长未知」而非「时长是错的」：
    #      * 前端 MeetingDetailView 的 `v-if="effectiveDuration"` 会**隐藏时长标签**，
    #        统计块 formatDuration(0) 返回空串 —— 不再显示假数字；
    #      * quality_service 的 drift 判据因 `media_dur` 为空而**不计算**
    #        （算不出来 ≠ 0%，不冤枉也不掩盖）。
    #    三条探测路径（upload-audio / merge-chunks / stop-recording 自动 merge）
    #    都已改为「先 faststart remux 再 ffprobe」，本分支现在只在**探测真的失败**时进入。
    if meeting.recording_started_at:
        if meeting.media_duration_seconds:
            meeting.audio_duration = int(meeting.media_duration_seconds)
        else:
            meeting.audio_duration = None
            delta = now - meeting.recording_started_at
            logger.warning(
                f"stop-recording 未取得媒体时长, audio_duration 写 NULL 而非墙钟差 "
                f"(会议 {meeting_id}): 墙钟差={int(delta.total_seconds())}s "
                f"(仅供参考, 未写入)"
            )

    await db.commit()

    # 2026-09-15 P0: 录音正常收尾 → 清心跳，避免 key 残留让真孤儿永远不被清理
    try:
        from app.services.recording_heartbeat import clear_recording_heartbeat
        await clear_recording_heartbeat(meeting_id)
    except Exception as e:  # noqa: BLE001 — best-effort
        logger.warning(f"清录音心跳失败 (会议 {meeting_id}): {e}")

    # 触发 Celery 后处理
    from app.services.post_meeting_tasks import post_meeting_process
    post_meeting_process.delay(meeting.id)

    return {
        "id": meeting.id,
        "status": "processing",
        "audio_duration": meeting.audio_duration,
    }


@router.get("/meetings/{meeting_id}/audio")
async def get_audio_url(
    meeting_id: int,
    current_user: Member = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """获取录音文件 URL（回放用）"""
    result = await db.execute(select(Meeting).where(Meeting.id == meeting_id))
    meeting = result.scalar_one_or_none()
    if not meeting:
        raise HTTPException(status_code=404, detail="会议不存在")
    if not meeting.audio_url:
        raise HTTPException(status_code=404, detail="无录音文件")

    # 生成 presigned URL（1 小时有效）
    url = file_service.get_url(meeting.audio_url, expires=3600)
    # 播放时长必须用 ffprobe 的真实媒体时长: 遗留会议的 audio_duration 可能是
    # 录音会话墙钟差(补传/续传时严重不等, 实测 2h24m 的会议 audio_duration=39 而真实 8669 秒),
    # 导入路径下甚至等于「导入耗时」。
    # 回退 audio_duration 兼容历史会议(media_duration_seconds 为 NULL)。
    return {"audio_url": url, "duration": meeting.media_duration_seconds or meeting.audio_duration}


@router.post("/meetings/{meeting_id}/cancel-recording", status_code=200)
async def cancel_recording(
    meeting_id: int,
    current_user: Member = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """录音启动失败时 rollback 会议 (status=recording → status=error)

    2026-07-16 新增 (#207 完整修复链): 前端 AudioRecorder.handleStart catch 块
      在录音启动失败 (getUserMedia timeout / MediaRecorder 不支持 / 权限拒绝)
      时调用此端点, 把已创建的会议从 recording 切到 error, 不留孤儿会议等
      Celery 60min 后自动清理。
    守卫: 仅 created_by=current_user 的 meeting 可取消。
    幂等: 非 recording 状态直接返 cancelled=False (不抛错)。

    2026-07-20 增 (P0): 同时清空 audio_url / last_chunk_index / total_chunks 字段
      防止"会议 status=error 但 DB 还有 audio_url 指向不存在的 MinIO 文件"导致
      MeetingDetailView AudioPlayer 永远 404。修法: 即使 start-recording 时 audio_url
      还没设置(只在首个 chunk 200 OK 后才写), 也防御性清空, 让前端不再有"audio_url
      字段存在但 MinIO 404"的孤儿状态。
    """
    import logging
    log = logging.getLogger("microbubble.meeting_recording")

    result = await db.execute(select(Meeting).where(Meeting.id == meeting_id))
    meeting = result.scalar_one_or_none()
    if not meeting:
        raise HTTPException(status_code=404, detail="会议不存在")
    if meeting.created_by != current_user.id:
        raise HTTPException(status_code=403, detail="仅创建者可取消录音")
    if meeting.status != "recording":
        # 幂等: 已 stop / error / processing 不再处理
        return {"id": meeting.id, "status": meeting.status, "cancelled": False}
    meeting.status = "error"
    meeting.error_reason = "录音启动失败已取消 (前端 catch 块调用 cancel-recording)"
    # 2026-07-20 P0: 防御性清空音频字段, 防 7/11 MinIO wipe 类孤儿
    meeting.audio_url = None
    meeting.last_chunk_index = -1
    meeting.total_chunks = None
    meeting.upload_status = "cancelled"
    # 2026-12-04 补齐：两个时长字段也必须归零 —— audio_url 已清空后仍留着时长，
    # 会让"无音频"的会议带着旧时长参与 quality_service 的
    # `media_dur = media_duration_seconds or audio_duration` 回退计算
    # （时长字段说谎，类 20.220）。与 chunks/reset 保持同一套归零口径。
    meeting.media_duration_seconds = None
    meeting.audio_duration = None
    await db.commit()
    await db.refresh(meeting)

    # 2026-09-15 P0: 取消录音 → 清心跳（否则会一直"装活"挡住孤儿清理）
    try:
        from app.services.recording_heartbeat import clear_recording_heartbeat
        await clear_recording_heartbeat(meeting_id)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"取消录音时清心跳失败 (会议 {meeting_id}): {e}")
    log.info(
        f"Meeting {meeting_id} 取消录音: status recording → error, "
        f"audio_url/last_chunk_index/total_chunks 已清空"
    )
    return {
        "id": meeting.id,
        "status": meeting.status,
        "cancelled": True,
        "audio_url_cleared": True,
    }


import logging
logger = logging.getLogger("microbubble.meeting_recording")

