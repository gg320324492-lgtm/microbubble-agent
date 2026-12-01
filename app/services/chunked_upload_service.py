"""分片上传服务 — 边录边传的后端支撑

解决问题：2026-06-12 会议 #84 案例 — 录音丢失。
本服务把前端每 5s 推过来的 chunk 存到 MinIO 子目录，
录音结束时合并成完整文件，触发后处理。
"""
# ==========================================================================
# 分片上传有四个相关文件, 别误判为重复代码:
#   chunked_upload_service           会议录音边录边传 (本地临时文件 + ffmpeg 合并)
#   generic_chunked_upload_service   通用分片上传 (不持久化会话, 无 resume)
#   drive_chunked_upload_service     网盘分片 (PG 表 + sha256 + resume + 过期清理)
#   drive_chunked_upload_tasks       Celery wrapper, 仅调度 cleanup
# 2026-09-30 已核实"合并四件套"的建议不成立 (存储契约不同), 见
# app/services/CHUNKED_UPLOAD.md
# ==========================================================================


import asyncio
import io
import logging
import os
import re
import subprocess
import tempfile
from pathlib import Path

from app.services.file_service import file_service

logger = logging.getLogger("microbubble.chunked_upload")


class ChunkedUploadService:
    """分片上传 + 合并 + 清理"""

    CHUNK_PREFIX_TMPL = "recordings/{meeting_id}/chunks"
    MERGED_OBJECT_TMPL = "recordings/{meeting_id}/merged.webm"
    CHUNK_NAME_TMPL = "chunk_{idx:05d}.webm"  # 5 位数零填充，方便排序

    # 2026-11-02 会议 265 事故（两阶段替换）:
    # 整段重传**先写 staging**，merge 成功后才清理旧分片。
    # 旧实现先 chunks/reset 再重传 ⇒ 浏览器中途关闭时，已经上传好的实时分片
    # 也一起没了，服务器只剩几片切片。staging 与实时分片完全隔离。
    STAGING_PREFIX_TMPL = "recordings/{meeting_id}/staging"
    STAGED_CHUNK_NAME_TMPL = "chunk_{idx:05d}.bin"

    @property
    def chunk_prefix(self) -> str:
        return self.CHUNK_PREFIX_TMPL

    def _chunk_object_name(self, meeting_id: int, idx: int) -> str:
        return f"{self.chunk_prefix.format(meeting_id=meeting_id)}/{self.CHUNK_NAME_TMPL.format(idx=idx)}"

    def _merged_object_name(self, meeting_id: int) -> str:
        return self.MERGED_OBJECT_TMPL.format(meeting_id=meeting_id)

    async def save_chunk(self, meeting_id: int, idx: int, blob: bytes) -> str:
        """
        保存单个 chunk 到 MinIO。
        返回 MinIO object_name。
        """
        object_name = self._chunk_object_name(meeting_id, idx)
        # 2026-09-15 P0: 嗅探真实容器 (iOS Safari 出 audio/mp4, 桌面 Chrome 出 webm),
        # 不再硬编码 audio/webm — 否则 iOS 录音的回放 MIME 类型是错的。
        _, content_type = self.sniff_audio_container(blob)
        await file_service.upload_to_path(
            object_name=object_name,
            file_data=blob,
            content_type=content_type,
        )
        return object_name

    async def list_chunks(self, meeting_id: int) -> list:
        """
        列出某会议的所有 chunk，按 idx 升序。
        返回 [{'object_name', 'size', 'chunk_index'}]
        """
        prefix = self.chunk_prefix.format(meeting_id=meeting_id) + "/"
        all_objs = await file_service.list_objects(prefix=prefix)
        result = []
        pattern = re.compile(r"chunk_(\d+)\.webm$")
        for obj in all_objs:
            m = pattern.search(obj["object_name"])
            if m:
                result.append({
                    **obj,
                    "chunk_index": int(m.group(1)),
                })
        result.sort(key=lambda x: x["chunk_index"])
        return result

    # ---------- staging 暂存分片（2026-11-02 会议 265 事故：两阶段替换） ----------

    def _staging_prefix(self, meeting_id: int) -> str:
        return self.STAGING_PREFIX_TMPL.format(meeting_id=meeting_id)

    def _staged_chunk_object_name(self, meeting_id: int, idx: int) -> str:
        return (
            f"{self._staging_prefix(meeting_id)}/"
            f"{self.STAGED_CHUNK_NAME_TMPL.format(idx=idx)}"
        )

    async def save_staged_chunk(self, meeting_id: int, idx: int, blob: bytes) -> str:
        """保存整段重传的暂存分片。

        与 `save_chunk` 的区别：
        - 对象写到 `recordings/{id}/staging/`，与实时分片 `recordings/{id}/chunks/` 隔离；
        - **不更新** last_chunk_index / total_chunks —— 在 merge 成功之前，
          实时分片仍是权威数据源。

        2026-11-02 会议 265 事故的根因就是「先删后传」：reset 删掉 5041 个实时分片后，
        浏览器只传了 6 片就关闭 ⇒ 服务器上只剩 24MB。两阶段替换杜绝这一类丢失。
        """
        object_name = self._staged_chunk_object_name(meeting_id, idx)
        _, content_type = self.sniff_audio_container(blob)
        await file_service.upload_to_path(
            object_name=object_name,
            file_data=blob,
            content_type=content_type,
        )
        return object_name

    async def list_staged_chunks(self, meeting_id: int) -> list:
        """列出 staging 分片，按 idx 升序。返回 [{'object_name', 'size', 'chunk_index'}]"""
        prefix = self._staging_prefix(meeting_id) + "/"
        all_objs = await file_service.list_objects(prefix=prefix)
        result = []
        pattern = re.compile(r"chunk_(\d+)\.bin$")
        for obj in all_objs:
            m = pattern.search(obj["object_name"])
            if m:
                result.append({
                    **obj,
                    "chunk_index": int(m.group(1)),
                })
        result.sort(key=lambda x: x["chunk_index"])
        return result

    async def delete_staged_chunks(self, meeting_id: int) -> int:
        """删除 staging 分片。返回删除的对象数。"""
        prefix = self._staging_prefix(meeting_id) + "/"
        all_objs = await file_service.list_objects(prefix=prefix)
        deleted = 0
        for obj in all_objs:
            try:
                file_service.delete_file(obj["object_name"])
                deleted += 1
            except Exception as e:  # noqa: BLE001 — 单个清理失败不阻断
                logger.warning(f"删除暂存分片失败 {obj['object_name']}: {e}")
        return deleted

    @staticmethod
    def validate_chunk_indices(chunks: list) -> tuple[bool, dict]:
        """合并前校验分片下标：必须从 0 连续、无重复、无缺失。

        2026-11-16 会议 253/265 事故共性：中途丢片或先删后传导致分片不连续，
        而现有 concat 仍把"手上有的片"拼成看似成功的产物。必须在拼接前失败，
        且失败时不得上传任何产物。返回 (ok, details)，details 便于端点/日志定位。
        """
        details = {
            "count": 0,
            "unique_count": 0,
            "indices": [],
            "duplicates": [],
            "missing": [],
            "unexpected": [],
            "invalid": [],
            "zero_size": [],
        }
        if not chunks:
            details["error"] = "empty"
            return False, details

        indices: list[int] = []
        for chunk in chunks:
            # size 可能来自 MinIO list_objects（int）或 JSON/DB（字符串 "0"）。
            # 两种形态都必须识别，否则 0 字节片会被拼进产物造成"看似成功"的静音音频。
            size = chunk.get("size") if isinstance(chunk, dict) else None
            is_zero = str(size).strip() == "0"
            if not is_zero and size not in (None, ""):
                try:
                    is_zero = int(size) == 0
                except (TypeError, ValueError):
                    is_zero = False
            if is_zero:
                details.setdefault("zero_size", []).append(chunk)
                continue
            idx = chunk.get("chunk_index") if isinstance(chunk, dict) else None
            if idx is None:
                idx = chunk.get("idx") if isinstance(chunk, dict) else None
            try:
                idx = int(idx)
            except (TypeError, ValueError):
                details.setdefault("invalid", []).append(chunk)
                continue
            indices.append(idx)

        details["count"] = len(chunks)
        details["indices"] = sorted(indices)
        if details["invalid"]:
            details["error"] = "invalid_index"
            return False, details
        if details["zero_size"]:
            details["error"] = "zero_size"
            return False, details

        counts: dict[int, int] = {}
        for i in indices:
            counts[i] = counts.get(i, 0) + 1
        details["unique_count"] = len(counts)
        duplicates = sorted(i for i, n in counts.items() if n > 1)
        # 2026-12-01 会议296修正：期望区间必须是 0..max(index)，不是 0..len(counts)-1。
        # 原实现用 count 当上限，遇到「真实最大号 809、中途缺 5 片」的情况
        # 会把 805..809 当成 unexpected（其实是合法的后段分片），
        # 错误信息只报 unexpected 不报 missing，误导排查方向。
        # 正确语义：分片从 0 开始、到 max_index 结束必须连续，允许缺号但必须列为 missing。
        max_index = max(counts)
        expected = set(range(max_index + 1))
        missing = sorted(expected.difference(counts))
        unexpected = sorted(i for i in counts if i < 0)  # 负号索引一律非法
        details["duplicates"] = duplicates
        details["missing"] = missing
        details["unexpected"] = unexpected
        details["max_index"] = max_index
        details["expected_count"] = max_index + 1

        if duplicates:
            details["error"] = "duplicate"
            return False, details
        if missing or unexpected:
            details["error"] = "missing_or_unexpected"
            return False, details
        return True, details

    @staticmethod
    def should_preserve_chunks(
        media_duration,
        expected_seconds,
        ratio: float = 0.9,
        min_expected: float = 60.0,
    ) -> bool:
        """合并产物明显短于录音区间时，**保留分片不删**。

        2026-11-02 会议 265 事故：merge 后无条件 delete_chunks，而当时的合并产物
        只有 24MB（前端先 reset 再重传、浏览器中途关闭）⇒ 最后的证据也被删掉。
        现在只有「媒体时长 < 录音墙钟 90% 且区间 > 60s」才保留，其余照旧清理。

        ⚠️ 录音可以暂停，暂停时墙钟 > 媒体时长 ⇒ 会保留分片。这是**故意的**：
        多留一些 MinIO 对象无副作用，误删分片则不可恢复。
        """
        if not media_duration or media_duration <= 0:
            return False
        if not expected_seconds or expected_seconds < min_expected:
            return False
        return media_duration < expected_seconds * ratio

    @staticmethod
    def assert_merged_integrity(merged_size: int, total_in_bytes: int) -> None:
        """ffmpeg concat 产物完整性校验 (2026-09-18 会议 253 事故)。

        copy 模式下产物字节应接近全部分片之和。低于一半说明绝大多数分片
        被 ffmpeg 静默丢弃 (无 header 的 webm cluster 续片 demux 失败但
        rc=0) —— 必须抛错触发调用方的 raw 字节拼接兜底。
        """
        if total_in_bytes <= 0:
            return
        if merged_size < total_in_bytes * 0.5:
            raise RuntimeError(
                f"ffmpeg concat 产物不完整: {merged_size}B << 输入 {total_in_bytes}B "
                f"(webm cluster 续片被 ffmpeg 静默丢弃), 需回退 raw 字节拼接"
            )

    async def merge_chunks(self, meeting_id: int) -> str:
        """
        合并某会议的所有 chunk 成完整 webm 文件。
        使用 ffmpeg concat demuxer（保编码，0 质量损失）。
        返回合并后的 MinIO object_name。
        """
        chunks = await self.list_chunks(meeting_id)
        ok, details = self.validate_chunk_indices(chunks)
        if not ok:
            raise ValueError(f"会议 {meeting_id} 分片下标不完整，拒绝合并: {details}")

        logger.info(f"开始合并会议 {meeting_id} 的 {len(chunks)} 个 chunk")

        with tempfile.TemporaryDirectory(prefix=f"merge_{meeting_id}_") as tmpdir:
            tmp_path = Path(tmpdir)
            chunks_dir = tmp_path / "chunks"
            chunks_dir.mkdir()
            chunks_txt = tmp_path / "chunks.txt"
            merged_path = tmp_path / "merged.webm"

            # 1. 下载所有 chunk 到本地 + 写 concat 列表
            total_in_bytes = 0
            with chunks_txt.open("w", encoding="utf-8") as f:
                for chunk in chunks:
                    local = chunks_dir / f"chunk_{chunk['chunk_index']:05d}.webm"
                    data = await file_service.download_file(chunk["object_name"])
                    total_in_bytes += len(data)
                    local.write_bytes(data)
                    f.write(f"file '{local.absolute().as_posix()}'\n")

            # 2. ffmpeg concat
            cmd = [
                "ffmpeg", "-y", "-f", "concat", "-safe", "0",
                "-i", str(chunks_txt),
                "-c", "copy",
                str(merged_path),
            ]
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await proc.communicate()
            if proc.returncode != 0:
                logger.error(f"ffmpeg 合并失败: {stderr.decode()[:500]}")
                raise RuntimeError(
                    f"ffmpeg concat 失败 (rc={proc.returncode}): {stderr.decode()[:200]}"
                )

            if not merged_path.exists() or merged_path.stat().st_size == 0:
                raise RuntimeError("ffmpeg 合并输出为空")

            # 2.5 完整性校验 (2026-09-18 会议 253 事故): 实时 webm 分片只有首片带
            # EBML header, 后续片是裸 cluster —— ffmpeg concat demuxer 解析不了时
            # **静默跳过且 rc=0**, 307 片 (~5MB) 只产出首片 ~1s (15KB), 兜底逻辑
            # 完全没触发。copy 模式下产物字节应接近全部分片之和; 低于一半说明
            # 绝大多数分片被丢弃 → 抛错让调用方 (merge-chunks 端点) 回退 raw 拼接。
            merged_size = merged_path.stat().st_size
            self.assert_merged_integrity(merged_size, total_in_bytes)
            if merged_size < total_in_bytes:
                logger.warning(
                    f"ffmpeg 产物小于输入 (会议 {meeting_id}): "
                    f"{merged_size}B / {total_in_bytes}B"
                )

            # 3. 上传合并后的文件
            merged_data = merged_path.read_bytes()
            merged_object_name = self._merged_object_name(meeting_id)
            await file_service.upload_to_path(
                object_name=merged_object_name,
                file_data=merged_data,
                content_type="audio/webm",
            )
            logger.info(
                f"会议 {meeting_id} 合并完成: {merged_object_name} "
                f"({len(merged_data)} bytes from {len(chunks)} chunks)"
            )
            return merged_object_name

    @staticmethod
    def sniff_audio_container(first_bytes: bytes) -> tuple:
        """从首个分片的文件头嗅探真实容器格式。

        2026-09-15 P0 新增 (听会 09-14 事故): 原实现把所有录音硬编码成
        `audio/webm`。但 iOS Safari 的 MediaRecorder 只支持 audio/mp4 (AAC),
        落库/落 MinIO 的 content_type 写成 webm 会让 <audio> 在 iOS 上无法回放。
        返回 (扩展名, content_type)。
        """
        head = (first_bytes or b"")[:16]
        if head[:4] == b"\x1a\x45\xdf\xa3":
            return "webm", "audio/webm"
        if len(head) >= 12 and head[4:8] == b"ftyp":
            return "m4a", "audio/mp4"
        if head[:4] == b"OggS":
            return "ogg", "audio/ogg"
        if head[:4] == b"RIFF":
            return "wav", "audio/wav"
        if head[:3] == b"ID3" or head[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2", b"\xff\xfa"):
            return "mp3", "audio/mpeg"
        return "webm", "audio/webm"

    async def merge_chunks_raw(self, meeting_id: int, allow_gaps: bool = False) -> str:
        """字节级按序拼接所有 chunk（不做任何容器解析）。

        2026-09-15 P0 新增 (听会 09-14 事故): iOS Safari 不遵守
        `MediaRecorder.start(timeslice)`，ondataavailable 只在 stop 触发一次，
        于是前端在停止时把整段 blob 按固定字节数切片上传。这些切片是同一个
        MP4/WebM 容器的**原始字节区间**，不是独立可解码的媒体文件 —— 用
        ffmpeg concat demuxer 解析每一片会失败。此方法直接按 chunk_index 升序
        做字节拼接，对完整 blob 的字节区间是**无损且精确**的还原。

        ⚠️ 2026-12-01: allow_gaps 默认 False —— 缺片照旧 fail-loud，防止把
        「看起来合并成功但少了 5 秒」的产物静默送进转写流水线。只有调用方
        **明确声明接受数据损失**（事故恢复 / 测试会议）才置 True；此时缺失
        索引只记 warning，产物里那几秒音频不可恢复。

        返回合并后的 MinIO object_name（扩展名按嗅探结果决定）。
        """
        return await self._concat_raw(
            meeting_id, await self.list_chunks(meeting_id), allow_gaps=allow_gaps,
        )

    async def merge_staged_raw(self, meeting_id: int) -> str:
        """拼接 staging 里的整段重传分片（2026-11-02 两阶段替换的合并步骤）。

        与 merge_chunks_raw 的唯一区别：输入来自 staging 前缀。
        产物仍写到同一个 MERGED_OBJECT_TMPL；merge 成功后调用方才清理旧分片。
        """
        return await self._concat_raw(meeting_id, await self.list_staged_chunks(meeting_id))

    async def _concat_raw(self, meeting_id: int, chunks: list, allow_gaps: bool = False) -> str:
        ok, details = self.validate_chunk_indices(chunks)
        if not ok:
            # allow_gaps 只豁免 missing —— duplicate / 0 字节 / 非法下标仍然是硬错。
            # 否则会把重传覆盖产生的重复片拼进产物，造成比缺片更糟的错位。
            hard_error = (
                not allow_gaps
                or details.get("error") != "missing_or_unexpected"
                or details.get("duplicates")
                or details.get("zero_size")
                or details.get("invalid")
                or details.get("unexpected")
            )
            if hard_error:
                raise ValueError(f"会议 {meeting_id} 分片下标不完整，拒绝 raw 合并: {details}")
            logger.warning(
                f"会议 {meeting_id} 启用 allow_gaps: 缺失 {len(details['missing'])} 个分片 "
                f"({details['missing'][:20]}{'...' if len(details['missing']) > 20 else ''})，"
                f"产物将丢失这几秒音频"
            )

        logger.info(f"开始原始字节拼接会议 {meeting_id} 的 {len(chunks)} 个 chunk")

        parts = []
        for chunk in chunks:
            data = await file_service.download_file(chunk["object_name"])
            if not data:
                raise RuntimeError(f"chunk {chunk['object_name']} 下载为空")
            parts.append(data)

        merged_data = b"".join(parts)
        if not merged_data:
            raise RuntimeError("原始拼接结果为空")

        ext, content_type = self.sniff_audio_container(merged_data)
        object_name = self.MERGED_OBJECT_TMPL.format(meeting_id=meeting_id).rsplit(".", 1)[0] + f".{ext}"
        await file_service.upload_to_path(
            object_name=object_name,
            file_data=merged_data,
            content_type=content_type,
        )
        logger.info(
            f"会议 {meeting_id} 原始拼接完成: {object_name} "
            f"({len(merged_data)} bytes [{content_type}] from {len(chunks)} chunks)"
        )
        return object_name

    async def delete_chunks(self, meeting_id: int) -> int:
        """
        仅删除某会议的 chunk 文件（不删 merged.webm）。
        返回删除的对象数。
        """
        prefix = self.chunk_prefix.format(meeting_id=meeting_id) + "/"
        all_objs = await file_service.list_objects(prefix=prefix)
        deleted = 0
        for obj in all_objs:
            try:
                file_service.delete_file(obj["object_name"])
                deleted += 1
            except Exception as e:
                logger.warning(f"删除 chunk 失败 {obj['object_name']}: {e}")
        return deleted

    async def delete_merged(self, meeting_id: int) -> bool:
        """仅删除 merge 后的最终文件。

        2026-09-15 P0 修正: 原实现只删 `merged.webm`。但字节级拼接
        (`merge_chunks_raw`) 会按嗅探结果写成 `merged.m4a / .mp3 / .ogg / .wav`，
        只删 .webm 会留下孤儿文件。现在按扩展名逐个尝试。
        """
        deleted_any = False
        base = self.MERGED_OBJECT_TMPL.format(meeting_id=meeting_id).rsplit(".", 1)[0]
        for ext in ("webm", "m4a", "mp3", "ogg", "wav", "aac"):
            try:
                file_service.delete_file(f"{base}.{ext}")
                deleted_any = True
            except Exception:  # noqa: BLE001 — 文件不存在即视为已清理
                continue
        return deleted_any

    async def delete_all(self, meeting_id: int) -> int:
        """
        删除某会议的所有相关文件（chunks + merged）。
        用于 DELETE /meetings/{id} 兜底清理。
        """
        deleted = await self.delete_chunks(meeting_id)
        deleted += await self.delete_staged_chunks(meeting_id)
        if await self.delete_merged(meeting_id):
            deleted += 1
        return deleted


# 全局实例
chunked_upload_service = ChunkedUploadService()
