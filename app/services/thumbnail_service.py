"""thumbnail_service — v2 网盘 PR5 缩略图生成（2026-12-05 重写）

## 契约（**改这个文件前先读完**）

`generate_thumbnail()` **不吞异常**：要么返回 object_name，要么抛
`ThumbnailError`（或它背后的原始异常）。调用方 `thumbnail_tasks` 负责落状态并
决定要不要重试 —— 这样「失败」与「不支持」在**类型层面**就分开，不会再混成
一个 `None`（旧实现两处都 `return None`，调用方只能一律标 `failed`）。

| 情况 | 行为 | 调用方落的状态 |
|---|---|---|
| 扩展名不在白名单 | 返回 `None`（**不是**失败） | `skipped`，不重试 |
| 源对象不存在 | 抛 `ThumbnailSourceMissing` | `failed`，**不重试**（重试也不会出现） |
| 下载 / 渲染 / 编码 / 上传失败 | 抛 `ThumbnailError` | `failed`，交给 Celery 重试 |
| 成功 | 返回 `thumbnails/{file_id}.jpg` | `ready` |

**上传后必须回读**：写完 `thumbnails/{id}.jpg` 立刻 `object_exists` 确认，
没读到就抛 —— 类 20.265/20.220：副作用类函数不许「返回了但其实没发生」。

## 2026-12-05 修掉的三个缺陷

1. **异常被吞成 `None`**：`except Exception: return None` 把「MinIO 不可达」
   「Pillow 解析失败」「对象不存在」全部压成同一个 `None`，调用方无从区分
   能不能重试；更糟的是 `except Exception` 连 `asyncio.CancelledError` 之外的一切
   都吃掉，任务记 SUCCESS、重试从未生效。
2. **视频整文件读进内存**：`download_file` 返回 `bytes`，实测待生成队列里有
   3 个 **4–6 GB** 的 mp4 ⇒ 一次抽帧就要 4–6 GB 常驻内存（worker 是
   `--pool=threads --concurrency=4`），足以把容器 OOM 掉。改为让 ffmpeg 直连
   MinIO **内部预签名 URL**（HTTP Range 可 seek，只取 moov + 前 0.5 秒那一帧），
   内存占用与文件大小无关。
3. **内部消费方不能用 `get_url()`**：`get_url` 配了 `MINIO_PUBLIC_URL` 时返回
   **公网**地址，worker 拿它去下载会绕一圈外网（本机容器 → 云端 nginx → 隧道 →
   容器），既慢又会因隧道/证书抖动失败。视频抽帧改用客户端按**内部** endpoint
   签的预签名 URL。

## 内存与大文件

* 图片 / PDF：整文件读入（`download_file`）—— 单文件体积小，可接受。
  **PDF 加了体积上限**（`MAX_INMEMORY_BYTES`，默认 256 MiB）：超过就不生成
  缩略图并抛 `ThumbnailError`（不静默失败）。视频走流式，**不受这个上限约束**。
* 视频：ffmpeg 走 HTTP Range 抽帧，内存占用与文件大小无关。
"""
import asyncio
import io
import logging
import os
import subprocess
import tempfile
from typing import Optional

from app.services.file_service import file_service

logger = logging.getLogger(__name__)

# 支持的类型白名单（唯一来源；thumbnail_tasks 也从这里取 _classify_file）
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}
PDF_EXTENSIONS = {".pdf"}
VIDEO_EXTENSIONS = {".mp4", ".mov", ".avi", ".mkv", ".webm", ".flv"}

# 缩略图规格
THUMB_MAX_DIMENSION = 200  # 长边像素
THUMB_QUALITY = 80  # JPEG 质量
THUMB_BUCKET_PREFIX = "thumbnails"

# 图片 / PDF 走「整文件读入内存」，超过这个体积就不做（视频走流式，不受限）。
MAX_INMEMORY_BYTES = 256 * 1024 * 1024

# ffmpeg 抽帧位置（秒）。避开 0 秒常见的黑场。
VIDEO_SEEK_SECONDS = 0.5
VIDEO_TIMEOUT_SECONDS = 60
# 内部预签名 URL 的有效期（秒）。只需覆盖一次 ffmpeg 抽帧。
VIDEO_URL_TTL_SECONDS = 300


class ThumbnailError(RuntimeError):
    """本该能生成却失败了（可重试）。"""


class ThumbnailSourceMissing(ThumbnailError):
    """源对象在 MinIO 里不存在（重试也不会出现 ⇒ 调用方不应重试）。"""


def _classify_file(file_name: str) -> str:
    """返回文件类型: 'image' | 'pdf' | 'video' | 'unsupported'"""
    if not file_name:
        return "unsupported"
    ext = os.path.splitext(file_name)[1].lower()
    if ext in IMAGE_EXTENSIONS:
        return "image"
    if ext in PDF_EXTENSIONS:
        return "pdf"
    if ext in VIDEO_EXTENSIONS:
        return "video"
    return "unsupported"


def thumb_object_name(file_id: int) -> str:
    """缩略图对象键的唯一来源（任务层与回收层都用它，别各拼各的）。"""
    return f"{THUMB_BUCKET_PREFIX}/{file_id}.jpg"


async def generate_thumbnail(
    file_id: int,
    source_object_name: str,
    file_name: str,
) -> Optional[str]:
    """生成缩略图 → 上传到 MinIO → 回读确认 → 返回 object_name

    Returns:
        object_name；**扩展名不支持时返回 None**（这不是失败）。

    Raises:
        ThumbnailSourceMissing: 源对象不存在。
        ThumbnailError: 下载 / 渲染 / 编码 / 上传任一步失败，或上传后回读不到。
    """
    file_type = _classify_file(file_name)
    if file_type == "unsupported":
        logger.info(f"[Thumbnail] 不支持类型: {file_name}")
        return None

    object_name = thumb_object_name(file_id)

    if not await file_service.object_exists(source_object_name):
        raise ThumbnailSourceMissing(f"源对象不存在: {source_object_name}")

    try:
        if file_type == "video":
            thumb_bytes = await asyncio.to_thread(_render_video_frame, source_object_name)
        else:
            data = await file_service.download_file(source_object_name)
            if not data:
                raise ThumbnailError(f"源文件为空: {source_object_name}")
            if len(data) > MAX_INMEMORY_BYTES:
                raise ThumbnailError(
                    f"{file_type} 超过整文件入内存上限 "
                    f"({len(data)} > {MAX_INMEMORY_BYTES} bytes): {file_name}"
                )
            with tempfile.NamedTemporaryFile(delete=False, suffix=os.path.splitext(file_name)[1]) as tmp:
                tmp_path = tmp.name
            try:
                await asyncio.to_thread(_write_file, tmp_path, data)
                pil_image = await asyncio.to_thread(_generate_pil_image, tmp_path, file_type)
                thumb_bytes = (
                    await asyncio.to_thread(_encode_jpeg, pil_image) if pil_image is not None else None
                )
            finally:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
    except ThumbnailError:
        raise
    except Exception as e:
        # 保留原始异常类型（调用方与日志都要能区分 CancelledError / 连接错误等）
        raise ThumbnailError(f"{type(e).__name__}: {e}") from e

    if not thumb_bytes:
        raise ThumbnailError(
            f"渲染失败（库不支持该内容或抽不到帧）: file_id={file_id} name={file_name}"
        )

    await file_service.upload_to_path(object_name, thumb_bytes, content_type="image/jpeg")

    # 副作用必须回读确认（类 20.265）：上传「返回了」不等于对象真的在了
    if not await file_service.object_exists(object_name):
        raise ThumbnailError(f"缩略图上传后回读不到: {object_name}")

    logger.info(f"[Thumbnail] OK: file_id={file_id} → {object_name}")
    return object_name


def _render_video_frame(source_object_name: str) -> Optional[bytes]:
    """抽视频帧：ffmpeg 直连 MinIO **内部**预签名 URL（可 seek，内存与文件大小无关）

    为什么不用管道喂 ffmpeg：非 faststart 的 mp4 把 moov 索引放在文件**末尾**，
    而管道不可 seek ⇒ ffmpeg 必须把整个文件读完才能建索引。待生成队列里实测有
    3 个 **4–6 GB** 的 mp4 ⇒ 走管道必然超时，且写端/读端用管道还会引入死锁面
    （ffmpeg 的 stderr 缓冲写满时双方互等）。

    为什么不用 `file_service.get_url()`：它配了 `MINIO_PUBLIC_URL` 时返回**公网**
    地址，worker 拿它去下载会绕一圈外网（容器 → 云端 nginx → 隧道 → 容器），
    既慢又会因隧道/证书抖动失败。这里直接用客户端按**内部** endpoint 签 URL，
    ffmpeg 走 HTTP Range 只取 moov + 前几帧。

    stderr 落临时文件而不是 PIPE —— 避免「写 stdin 时 stderr 缓冲写满」的死锁。
    """
    from datetime import timedelta

    url = file_service.client.presigned_get_object(
        file_service.bucket,
        source_object_name,
        expires=timedelta(seconds=VIDEO_URL_TTL_SECONDS),
    )

    out_path = err_path = None
    try:
        fd, out_path = tempfile.mkstemp(suffix="_thumb.jpg")
        os.close(fd)
        fd, err_path = tempfile.mkstemp(suffix="_thumb.err")
        os.close(fd)
        with open(err_path, "wb") as errf:
            rc = subprocess.run(
                [
                    "ffmpeg", "-y", "-loglevel", "error",
                    "-ss", str(VIDEO_SEEK_SECONDS),
                    "-i", url,
                    "-frames:v", "1",
                    "-f", "image2", out_path,
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=errf,
                timeout=VIDEO_TIMEOUT_SECONDS,
            ).returncode
        if rc != 0 or not os.path.exists(out_path) or os.path.getsize(out_path) == 0:
            with open(err_path, "r", encoding="utf-8", errors="replace") as f:
                err = f.read(300)
            logger.warning(f"[Thumbnail] ffmpeg 抽帧失败 rc={rc}: {err}")
            return None
        with open(out_path, "rb") as f:
            raw = f.read()
        from PIL import Image
        with Image.open(io.BytesIO(raw)) as img:
            return _encode_jpeg(img)
    except subprocess.TimeoutExpired:
        raise ThumbnailError(f"ffmpeg 抽帧超时（>{VIDEO_TIMEOUT_SECONDS}s）")
    finally:
        for p in (out_path, err_path):
            if p:
                try:
                    os.unlink(p)
                except OSError:
                    pass


def _generate_pil_image(tmp_path: str, file_type: str):
    """同步生成 PIL Image (PDF/图片)"""
    if file_type == "image":
        from PIL import Image
        return Image.open(tmp_path)

    if file_type == "pdf":
        import fitz  # PyMuPDF
        doc = fitz.open(tmp_path)
        try:
            if len(doc) == 0:
                return None
            page = doc[0]  # 首页
            mat = fitz.Matrix(2.0, 2.0)  # 渲染 2x zoom → 高 DPI
            pix = page.get_pixmap(matrix=mat)
            from PIL import Image
            return Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
        finally:
            doc.close()

    return None


def _encode_jpeg(pil_image) -> bytes:
    """PIL Image → JPEG bytes (≤ 200x200, 质量 80)"""
    from PIL import Image

    img = pil_image
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    img.thumbnail((THUMB_MAX_DIMENSION, THUMB_MAX_DIMENSION), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=THUMB_QUALITY, optimize=True)
    return buf.getvalue()


def _write_file(path: str, data: bytes):
    """sync 写文件 (asyncio.to_thread 包装, 不阻塞 event loop)"""
    with open(path, "wb") as f:
        f.write(data)


async def delete_thumbnail(thumb_object_name: str) -> bool:
    """删除缩略图 (文件物理删除时调用)

    2026-12-05: 旧实现吞异常返回 False，而调用方（`drive_object_gc.purge_minio_keys`）
    自己会逐 key try/except 并统计失败数 ⇒ 这里再吞一层会把失败**变成成功**。
    改为原样抛出；对象本来就不存在时 minio 的 remove_object 是幂等的。
    """
    if not thumb_object_name:
        return True
    await asyncio.to_thread(file_service.delete_file, thumb_object_name)
    return True
