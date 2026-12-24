"""会议音频状态字段的**单一所有者**（2026-12-04 底层重写）。

为什么需要这个模块
------------------
`audio_url` / `upload_status` / `media_duration_seconds` / `audio_duration`
这四个字段原本由三个端点各自维护：

* ``upload_audio``        —— 一次性上传路径
* ``merge_chunks_endpoint`` —— 分片合并路径
* ``stop_recording``      —— 自动 merge 兜底路径

每个端点都只写**自己记得的子集**，于是字段必然漂移。2026-12-04 之前实测到的漂移：

* 探测顺序三处不同（有的先 remux 再 ffprobe，有的直接探原始字节）——
  原始 webm 没有 duration metadata，直接探测必返回 None ⇒ **合法录音被误判 400 拒绝**。
* ``reset_chunks`` / ``cancel_recording`` 清了 ``audio_url`` 却留着时长 ——
  quality_service 的 ``media_dur = media_duration_seconds or audio_duration``
  会拿旧值算 drift。
* ``stop_recording`` 在拿不到媒体时长时用**墙钟差**冒充媒体时长
  （303 记成 359s / 真实 5.8s，差 62 倍；246 记成 3356s / 真实 1705s）。

**只要「多个写入者各自写子集」这个结构不变，补丁就会一直漏。**
本模块是这些字段的唯一写入者：端点只调函数，**不直接碰字段**。

``audio_duration`` 语义变更（重要）
-----------------------------------
它原本是「录音会话墙钟差」，与媒体时长是两个不同概念，也因此成为说谎字段。
现在它**镜像** ``media_duration_seconds``：媒体时长未知时两者同为 NULL。
「墙钟差」这个概念在音频时长上被彻底删除——需要它的地方（排查）
改为读 ``recording_started_at`` / ``recording_ended_at`` 自己算。
"""
import logging
from datetime import datetime, timezone
from typing import Optional

from app.config import settings
from app.services.chunked_upload_service import chunked_upload_service

from app.services.audio_metadata import ffprobe_duration_async
from app.services.faststart import run_faststart
from app.services.file_service import file_service

logger = logging.getLogger("microbubble.meeting_audio")


async def probe_duration_after_remux(
    object_name: str,
    *,
    fallback_bytes: Optional[bytes] = None,
    meeting_id: Optional[int] = None,
    caller: str = "",
) -> Optional[int]:
    """探测媒体时长的**唯一入口**：先 faststart remux，再下载 remux 后对象做 ffprobe。

    顺序不可颠倒：浏览器流式录制的 webm（以及 raw 字节拼接产物）**没有 duration
    metadata**，直接 ffprobe 必返回 None（实测 229/242/243/247 四场 ``duration=N/A``）；
    faststart 的 ``ffmpeg -c copy`` remux 才写入 duration。
    且 remux 必须**同步等待完成**——fire-and-forget 会与它的 ``fput_object``
    竞争同一个 MinIO object，探测可能拿到半成品。

    Args:
        object_name: MinIO 对象键。
        fallback_bytes: remux 失败或下载为空时改探这份本地字节
            （upload-audio 传上传的原始 file_data；其余路径不传）。
        meeting_id / caller: 仅用于日志定位。

    Returns:
        媒体时长（秒，int）；拿不到返回 ``None``。
        **失败策略由调用方决定**——本函数只负责"如实报告"，
        不抛异常、不阻断业务流程。
    """
    label = f"{caller} " if caller else ""
    try:
        result = await run_faststart(object_name)
        if result.get("error"):
            logger.warning(
                f"{label}faststart 失败 (会议 {meeting_id}): {result['error']}"
            )
            if fallback_bytes:
                # 有本地字节就不必再下载（保留 upload-audio 的原行为）
                return await ffprobe_duration_async(fallback_bytes)

        remuxed = await file_service.download_file(object_name)
        if remuxed:
            duration = await ffprobe_duration_async(remuxed)
            if duration is not None and duration > 0:
                return duration
            logger.warning(
                f"{label}ffprobe 未取得有效时长 (会议 {meeting_id}): "
                f"duration={duration}, bytes={len(remuxed)}"
            )
        elif fallback_bytes:
            return await ffprobe_duration_async(fallback_bytes)
    except Exception as e:  # noqa: BLE001 — 探测失败不得阻断业务
        logger.warning(f"{label}探测时长失败 (会议 {meeting_id}): {e}")
    return None


async def apply_audio_ready(
    db,
    meeting,
    object_name: str,
    *,
    fallback_bytes: Optional[bytes] = None,
    caller: str = "",
) -> Optional[int]:
    """把会议标记为「音频已就绪」——四个字段的**唯一写入者**。

    一次性写全 ``audio_url`` / ``upload_status`` / ``media_duration_seconds``
    / ``audio_duration``，**不存在"只写子集"的入口**，因此不可能再漂移。

    ``audio_duration`` 镜像 ``media_duration_seconds``；媒体时长未知时两者同为 NULL
    （见模块 docstring 的语义变更说明）。

    **不 commit** —— 由调用方在自己的事务边界内提交，
    保证与该端点的其它状态迁移（status / error_reason 等）原子生效。

    Returns:
        探测到的媒体时长；拿不到返回 ``None``（调用方据此决定是否 fail-loud）。
    """
    duration = await probe_duration_after_remux(
        object_name,
        fallback_bytes=fallback_bytes,
        meeting_id=getattr(meeting, "id", None),
        caller=caller,
    )
    meeting.audio_url = object_name
    meeting.upload_status = "completed"
    meeting.media_duration_seconds = duration
    meeting.audio_duration = duration  # 镜像，不再是墙钟差
    return duration


def recording_session_seconds(meeting) -> Optional[int]:
    """录音会话墙钟时长（秒）—— 从时间戳算，**墙钟概念的唯一合法来源**。

    2026-12-04：``audio_duration`` 已镜像 ``media_duration_seconds``，
    **不能再当墙钟用** —— 否则质量门禁的
    ``media_dur = media_duration_seconds or audio_duration`` 与
    ``record_dur = recording_duration_seconds or audio_duration`` 会拿到同一个值，
    drift 恒为 0，``audio_drift_high`` 永远不会触发（门禁形同虚设）。

    **只对实时分片录音有意义**（2026-12-04 dry-run 实测补充）：
    ``total_chunks <= 1`` 是一次性上传（``upload_audio`` 路径写
    ``last_chunk_index=0 / total_chunks=1``），此时
    ``recording_started_at → recording_ended_at`` 记的是**上传窗口**，
    不是录音会话 —— 246/254/269/270/274 全属此类，判 drift 会得到
    37%~61% 的假失败。实时录音每秒一片（307 = 6676/6677），
    「媒体明显短于会话」才真的意味着丢分片（265 类事故）。

    Returns:
        墙钟秒数；**非实时分片录音**、缺时间戳或区间非正时返回 ``None``
        （调用方据此"不判"，不要把它当成 0 —— 类 20.250 ②）。
    """
    total_chunks = getattr(meeting, "total_chunks", None)
    last_idx = getattr(meeting, "last_chunk_index", None)
    # 实时分片录音 = 确实收到过多个分片（每秒一片）。
    # 其余形态的时间戳都不是录音会话：
    #   * 一次性上传（upload_audio 写 0/1）→ 上传窗口
    #   * 从未收到分片（-1/None，如 203）→ 纯噪声（session 跨度 5.5 天）
    is_live_chunked = (
        isinstance(total_chunks, int) and total_chunks >= 2
        and isinstance(last_idx, int) and last_idx >= 0
    )
    if not is_live_chunked:
        return None
    start = getattr(meeting, "recording_started_at", None)
    end = getattr(meeting, "recording_ended_at", None)
    if not start or not end:
        return None
    try:
        delta = (end - start).total_seconds()
    except (TypeError, AttributeError):
        return None
    return int(delta) if delta > 0 else None


def init_audio_state(meeting) -> None:
    """新建会议的初始音频状态（``start_recording``）。

    2026-12-04 收拢：原先在 ``Meeting(...)`` 构造函数里散写
    ``upload_status="pending"`` / ``last_chunk_index=-1``，而 ``total_chunks``
    留 None —— 三字段的初值也必须由本模块统一给出。
    """
    meeting.upload_status = "pending"
    meeting.last_chunk_index = -1
    meeting.total_chunks = 0


def mark_chunk_received(meeting, chunk_index: int) -> None:
    """分片到达（``upload_audio_chunk``）。允许乱序到达，``last_chunk_index`` 保留最大值。"""
    if (meeting.last_chunk_index is None) or (chunk_index > meeting.last_chunk_index):
        meeting.last_chunk_index = chunk_index
    meeting.total_chunks = (meeting.total_chunks or 0) + 1
    meeting.upload_status = "uploading"


def mark_oneshot_uploaded(meeting) -> None:
    """整段音频视为「上传完成 1 块」。

    两条路径共用（它们的语义相同：库里只有**一个**完整音频对象）：

    * ``upload_audio`` —— 一次性上传；
    * ``merge_chunks_endpoint(source="staging")`` —— 整段重传的分片合并成功、
      实时分片已删除之后（2026-12-04 补：此前 staging 路径从不写计数，
      留下 ``completed + last_chunk_index=-1/total_chunks=NULL``）。

    写 0/1 而不是 ``len(staged_chunks)``：整段重传在客户端只是把一个 blob 切片，
    对会议而言它就是一次上传；且 ``recording_session_seconds`` 只把
    ``total_chunks >= 2`` 当作「实时分片录音会话」，写 0/1 才不会拿重传窗口的
    时间戳去判媒体/墙钟 drift。
    """
    meeting.last_chunk_index = 0
    meeting.total_chunks = 1


def mark_upload_failed(meeting) -> None:
    """合并失败（``merge_chunks`` / ``stop_recording`` 的自动 merge）。"""
    meeting.upload_status = "failed"


def mark_never_uploaded(meeting) -> None:
    """录音结束但从未收到任何音频（``stop_recording``）。

    2026-12-04 补全：原先**只写** ``upload_status``，分片计数与两个时长字段留着
    各自原来的值 —— 这正是本模块要消灭的「一个状态只写子集」的形态。实测会议 252
    就是这样留下的：``never_uploaded`` + ``audio_duration=1120`` + 两个计数器为 NULL
    ⇒ 质量门拿一个不存在的音频时长当分母。

    「从未上传」是一个完整状态：没有音频、没有分片、没有时长。
    """
    clear_audio_state(meeting)
    meeting.upload_status = "never_uploaded"


def mark_cancelled(meeting) -> None:
    """取消录音（``cancel_recording``）：清空音频状态并标记 cancelled。

    2026-12-04 收拢：原先这里写 ``total_chunks = None``，而
    ``reset_chunks`` 写 ``0`` —— 同一个「无分片」语义两种值。
    现在两条路径都走 :func:`clear_audio_state`，统一为 0。
    """
    clear_audio_state(meeting)
    meeting.upload_status = "cancelled"


def mark_orphan_cleaned(meeting) -> None:
    """MinIO 对象已确认不存在（``scripts/cleanup_orphan_meeting_audio.py``）。

    2026-12-04 收拢：脚本原先用裸 ``UPDATE`` 只清 ``audio_url`` 与分片计数器、
    **留着两个时长字段** ⇒ 实测 13 场会议「没有音频却有 ``audio_duration``」
    （质量门禁会拿它当媒体时长算覆盖率）。
    """
    clear_audio_state(meeting)
    meeting.upload_status = "orphan_cleaned"


def mark_audio_ready_as_is(meeting) -> None:
    """音频已就绪但**不重新探测时长**（孤儿清理的 ``auto_finalize`` 路径）。

    该路径的判据是 ``audio_url`` 非空且 ``upload_status == 'completed'``，
    音频早已合并完成，不需要（也不应该）再下载对象做 ffprobe。
    """
    meeting.upload_status = "completed"


def clear_audio_state(meeting) -> None:
    """清空会议的音频状态——与 :func:`apply_audio_ready` 对称的**唯一清空入口**。

    用于 ``reset_chunks``（重传分片前）与 ``cancel_recording``（录音启动失败回滚）。
    过去这两处各清各的子集，导致「audio_url 已清但时长还在」，被 quality_service
    的 ``media_duration_seconds or audio_duration`` 回退读到旧值；
    且两条路径的 ``total_chunks`` 一个写 0 一个写 None。

    2026-12-04 收拢：**分片计数器也归本函数管** —— 三个上传状态字段
    （``upload_status`` / ``last_chunk_index`` / ``total_chunks``）
    与四个音频字段一起构成「音频状态」，统一由本模块所有。

    **不 commit** —— 由调用方提交。
    """
    meeting.audio_url = None
    meeting.upload_status = "pending"
    meeting.media_duration_seconds = None
    meeting.audio_duration = None
    meeting.last_chunk_index = -1
    meeting.total_chunks = 0


#: 一次性上传被拒（端点负责转成 HTTPException；服务层不抛 HTTP 异常）。
class AudioUploadRejected(Exception):
    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


async def store_oneshot_upload(
    db,
    meeting,
    *,
    file_data: bytes,
    content_type: Optional[str],
    caller: str,
    file_service_dep=None,
    apply_audio_ready_dep=None,
) -> dict:
    """一次性上传的**唯一实现** —— ``upload-audio`` 与 ``import-audio`` 共用。

    为什么抽出来（2026-12-09）：导入录音需要「把音频放进刚创建、还没有录音的会议」，
    而 ``upload-audio`` 的守卫走恢复矩阵（scheduled ⇒ can_upload=False）。正确做法是
    给导入流程一个自己的入口，同时**不复制**上传逻辑 —— 否则会出现第二套
    体积守卫 / 容器嗅探 / 时长探测，迟早漂移（类 20.264）。
    """
    if not file_data:
        raise AudioUploadRejected(400, "文件为空")

    size_mb = len(file_data) / (1024 * 1024)
    if len(file_data) > settings.MAX_ONESHOT_UPLOAD_BYTES:
        logger.warning(
            f"一次性上传体积超限 (会议 {meeting.id}, {caller}): {size_mb:.1f}MB > "
            f"{settings.MAX_ONESHOT_UPLOAD_BYTES / (1024 * 1024):.0f}MB, 拒绝并要求走分片"
        )
        raise AudioUploadRejected(
            413,
            f"录音体积 {size_mb:.0f}MB 超过一次性上传上限 "
            f"{settings.MAX_ONESHOT_UPLOAD_BYTES // (1024 * 1024)}MB。"
            "请改用分片上传（前端会自动切换），或缩短单次录音时长。",
        )

    # 依赖注入：端点把自身模块级 file_service 传入，测试 patch 端点接缝才真正生效
    # （2026-12-24：此前直接用本模块绑定，导致端点 patch 形同虚设、测试打真 MinIO）
    storage = file_service_dep if file_service_dep is not None else file_service
    apply_ready = apply_audio_ready_dep if apply_audio_ready_dep is not None else apply_audio_ready
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    container_ext, container_mime = chunked_upload_service.sniff_audio_container(file_data)
    filename = f"recording_{meeting.id}_{timestamp}.{container_ext}"
    upload_result = await storage.upload_file(
        file_data=file_data,
        filename=filename,
        content_type=content_type or container_mime,
        prefix="recordings",
    )

    mark_oneshot_uploaded(meeting)
    media_dur = await apply_ready(
        db, meeting, upload_result.get("object_name"),
        fallback_bytes=file_data, caller=caller,
    )
    if media_dur is None or media_dur <= 0:
        # 拒绝时必须删掉刚写进 MinIO 的对象，否则成了没人认领的孤儿。
        orphan = upload_result.get("object_name")
        try:
            removed = await storage.delete_objects_async([orphan])
        except Exception as cleanup_err:  # noqa: BLE001 — 清理失败不改变对用户的答复
            removed = 0
            logger.warning(f"一次性上传被拒后清理对象异常 (会议 {meeting.id}): {cleanup_err}")
        if removed != 1:
            logger.warning(
                f"一次性上传被拒但对象未能删除 (会议 {meeting.id}): object={orphan}, "
                f"removed={removed} —— 需要人工清理"
            )
        raise AudioUploadRejected(
            400, f"录音文件无法解析有效时长 (duration={media_dur})，请换完整录音文件重试"
        )

    await db.commit()
    return {"audio_url": meeting.audio_url, "size": len(file_data)}
