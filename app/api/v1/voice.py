"""语音相关API"""

from fastapi import APIRouter, UploadFile, File, HTTPException, WebSocket, WebSocketDisconnect, Depends
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from pydantic import BaseModel
import asyncio
import io
import json
import logging
import numpy as np

from app.voice.asr import asr_service
from app.voice.tts import tts_service
from app.voice.recorder import recorder_manager
from app.agent.micro_bubble_agent import agent
from app.core.database import get_db, async_session
from app.core.security import get_current_user, decode_token
from app.models.member import Member
from app.models.meeting import Meeting
from app.services.meeting_service import MeetingService
# 2026-12-04: 转录条目形状的唯一权威（写入前归一）
from app.services.meeting_transcript import normalize_raw_transcript

logger = logging.getLogger("microbubble.voice")

router = APIRouter()


class TTSRequest(BaseModel):
    """语音合成请求"""
    text: str
    voice: str = "xiaoxiao"
    rate: str = "+0%"
    volume: str = "+0%"


class ASRResponse(BaseModel):
    """语音识别响应"""
    text: str
    language: str
    language_probability: float
    duration: float


@router.post("/voice/asr", response_model=ASRResponse)
async def speech_to_text(
    audio: UploadFile = File(...),
    language: str = "zh",
    current_user: Member = Depends(get_current_user)
):
    """语音识别（ASR）"""
    if not audio.content_type.startswith("audio/"):
        raise HTTPException(status_code=400, detail="请上传音频文件")

    audio_data = await audio.read()

    if len(audio_data) == 0:
        raise HTTPException(status_code=400, detail="音频文件为空")

    # 2026-06-18 修复：录音 < 1KB 通常是 MediaRecorder 录了几毫秒（swipe cancel / 按住太短），
    # webm header 损坏，whisper 容器 ffmpeg 转 webm 必失败（EBML header parsing failed）
    # 提前 400 拒绝避免下游 ffmpeg 报错 + 避免误导用户的"识别失败"提示
    MIN_AUDIO_SIZE = 1024  # 1KB
    if len(audio_data) < MIN_AUDIO_SIZE:
        raise HTTPException(
            status_code=400,
            detail=f"录音太短（{len(audio_data)} 字节），请长按说话至少 1 秒"
        )

    try:
        result = await asr_service.transcribe(
            audio_data=audio_data,
            language=language
        )

        return ASRResponse(
            text=result["text"],
            language=result["language"],
            language_probability=result["language_probability"],
            duration=result["duration"]
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"语音识别失败: {str(e)}")


@router.post("/voice/tts")
async def text_to_speech(
    request: TTSRequest,
    current_user: Member = Depends(get_current_user)
):
    """语音合成（TTS）— 真 streaming"""
    async def audio_generator():
        async for chunk in tts_service.synthesize_stream(
            text=request.text,
            voice=request.voice,
            rate=request.rate,
            volume=request.volume,
        ):
            yield chunk

    return StreamingResponse(
        audio_generator(),
        media_type="audio/mpeg",
        headers={"Content-Disposition": "attachment; filename=speech.mp3"}
    )


@router.post("/voice/chat")
async def voice_chat(
    audio: UploadFile = File(...),
    session_id: str = "default",
    current_user: Member = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """语音对话（端到端）"""
    audio_data = await audio.read()

    if len(audio_data) == 0:
        raise HTTPException(status_code=400, detail="音频文件为空")

    try:
        asr_result = await asr_service.transcribe(audio_data)
        user_text = asr_result["text"]

        if not user_text.strip():
            return {
                "input_text": "",
                "response_text": "我没有听清，请再说一遍。",
                "audio_url": None
            }

        agent_result = await agent.chat(
            message=user_text,
            session_id=session_id,
            db=db
        )
        response_text = agent_result["content"]

        audio_response = await tts_service.synthesize(text=response_text)

        return StreamingResponse(
            io.BytesIO(audio_response),
            media_type="audio/mpeg",
            headers={
                "X-User-Text": user_text,
                "X-Response-Text": response_text,
                "Content-Disposition": "attachment; filename=response.mp3"
            }
        )

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"语音对话失败: {str(e)}")


@router.get("/voice/voices")
async def get_voices(
    current_user: Member = Depends(get_current_user)
):
    """获取可用语音列表"""
    return {
        "voices": tts_service.get_voice_options()
    }


@router.websocket("/ws/voice/{user_id}")
async def voice_websocket(websocket: WebSocket, user_id: str, token: str = ""):
    """实时语音对话WebSocket"""
    # 认证：从query参数获取token
    try:
        payload = decode_token(token)
        if payload.get("type") != "access":
            await websocket.close(code=4001)
            return
    except Exception:
        await websocket.close(code=4001)
        return

    await websocket.accept()
    session_id = f"voice_{user_id}"

    from app.core.database import async_session
    async with async_session() as db:
        try:
            while True:
                data = await websocket.receive_bytes()

                try:
                    asr_result = await asr_service.transcribe(data)
                    user_text = asr_result["text"]

                    await websocket.send_json({
                        "type": "asr",
                        "text": user_text
                    })

                    if not user_text.strip():
                        continue

                    agent_result = await agent.chat(
                        message=user_text,
                        session_id=session_id,
                        db=db
                    )
                    response_text = agent_result["content"]

                    await websocket.send_json({
                        "type": "chat",
                        "text": response_text
                    })

                    try:
                        async for chunk in tts_service.synthesize_stream(text=response_text):
                            await websocket.send_bytes(chunk)
                    except Exception as e:
                        logger.error(f"WebSocket TTS 流式合成失败: {e}", exc_info=True)
                        await websocket.close(code=1011)
                        await agent.clear_session(session_id)
                        return

                except Exception as e:
                    await websocket.send_json({
                        "type": "error",
                        "message": str(e)
                    })

        except WebSocketDisconnect:
            await agent.clear_session(session_id)


@router.websocket("/ws/meeting/{meeting_id}/transcript")
async def meeting_transcript_ws(
    websocket: WebSocket,
    meeting_id: int,
    token: str = ""
):
    """会议实时转写WebSocket — 支持发言者切换"""
    # 认证：从query参数获取token
    try:
        payload = decode_token(token)
        if payload.get("type") != "access":
            await websocket.close(code=4001)
            return
    except Exception:
        await websocket.close(code=4001)
        return

    await websocket.accept()

    recorder = await recorder_manager.start_meeting_recording(meeting_id)
    current_speaker = "参会者"

    try:
        while True:
            data = await websocket.receive()

            if "text" in data:
                # JSON 控制消息（发言者切换等）
                try:
                    msg = json.loads(data["text"])
                    if msg.get("type") == "speaker_change":
                        current_speaker = msg.get("speaker", "参会者")
                except Exception:
                    pass
                continue

            if "bytes" in data:
                # 音频数据
                audio_bytes = data["bytes"]
                recorder.recorder.add_audio_data(audio_bytes)

                async for segment in asr_service.transcribe_stream(audio_bytes):
                    entry = {
                        "text": segment["text"],
                        "start": segment["start"],
                        "end": segment["end"],
                        "speaker": current_speaker,
                    }
                    recorder.add_transcript_entry(entry)

                    await websocket.send_json({
                        "type": "transcript",
                        **entry,
                    })

    except WebSocketDisconnect:
        result = await recorder_manager.stop_meeting_recording()

        # 保存转写结果到会议记录，并自动分析
        analysis_result = None
        if result and result.get("transcript"):
            try:
                async with async_session() as db:
                    meeting_result = await db.execute(
                        select(Meeting).where(Meeting.id == meeting_id)
                    )
                    meeting = meeting_result.scalar_one_or_none()
                    if meeting:
                        # 2026-12-04 收拢：写入前归一成规范形状 —— recorder 会在每条里
                        # 额外塞一个 `timestamp` 键，而这里原先原样写库（形状漂移的来源）。
                        meeting.transcript = normalize_raw_transcript(result["transcript"])
                        await db.commit()

                        # 自动分析转写内容，提取摘要、要点、任务。
                        # 2026-12-04：不再在这里抢先把 status 标成 completed ——
                        # 纪要由 process_meeting_transcript 走唯一写入者，成功才标 completed，
                        # 被拒绝（LLM 失败 / 退化）则标 error 并保留旧纪要。
                        try:
                            meeting_service = MeetingService(db)
                            analysis_result = await meeting_service.process_meeting_transcript(meeting_id)
                            logger.info(f"会议 {meeting_id} 分析完成: {len(analysis_result.get('tasks_created', []))} 个任务已创建")
                        except Exception as e:
                            logger.error(f"会议转写分析失败: {e}", exc_info=True)
                            # 转录已落库但纪要被拒绝（LLM 失败 / 退化）⇒ 状态必须如实标 error，
                            # 不能留在 recording/scheduled 装成"还在进行"。
                            meeting.status = "error"
                            meeting.error_reason = f"转写分析失败: {str(e)[:400]}"
                            await db.commit()
            except Exception as e:
                logger.error(f"保存会议转写失败: {e}")

        try:
            ended_msg = {
                "type": "meeting_ended",
                "meeting_id": meeting_id,
                "duration": result.get("duration", 0) if result else 0
            }
            if analysis_result:
                ended_msg["analysis"] = analysis_result
            await websocket.send_json(ended_msg)
        except Exception:
            pass
