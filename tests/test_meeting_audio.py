"""meeting_audio 模块测试（2026-12-04 底层重写）。

这个模块是会议音频四字段（audio_url / upload_status /
media_duration_seconds / audio_duration）的**单一所有者**，
因此它的行为就是整个录音收尾链路的契约：

* 探测顺序必须 remux → 下载 → ffprobe（颠倒会拿到 None ⇒ 合法录音被 400 拒绝）
* 四字段必须一次性写全（历史上三个端点各写子集，导致字段漂移）
* audio_duration 镜像 media_duration_seconds，**墙钟兜底已删除**
* 清空必须四字段同时清（历史上清了 audio_url 却留着时长）

全部纯 mock，不连 DB / MinIO ⇒ CI 可跑。
"""
import os

os.environ.setdefault("SKIP_DB_SETUP", "1")

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from app.services import meeting_audio as ma


def _meeting(**kw):
    d = dict(
        id=999, status="error", audio_url=None, upload_status="pending",
        media_duration_seconds=None, audio_duration=0, created_by=58,
    )
    d.update(kw)
    return SimpleNamespace(**d)


class TestProbeOrder:
    async def test_remux_before_download_before_probe(self):
        """顺序不可颠倒：原始 webm 无 duration metadata，直接探测必 None。"""
        events = []

        async def fake_faststart(obj):
            events.append("faststart")
            return {"remuxed": True, "size": 2, "error": None}

        async def fake_download(obj):
            events.append("download")
            return b"remuxed-bytes"

        async def fake_probe(data):
            events.append(f"probe:{data[:7].decode()}")
            return 846

        with patch.object(ma, "run_faststart", new=fake_faststart), \
             patch.object(ma.file_service, "download_file", new=fake_download), \
             patch.object(ma, "ffprobe_duration_async", new=fake_probe):
            dur = await ma.probe_duration_after_remux("r.webm", caller="t")

        assert events == ["faststart", "download", "probe:remuxed"], events
        assert dur == 846

    async def test_probe_reads_remuxed_object_not_raw(self):
        """探测的必须是 remux 后的对象，不能是调用方给的原始字节。"""
        seen = []

        async def fake_probe(data):
            seen.append(data)
            return 100

        with patch.object(ma, "run_faststart", new=AsyncMock(return_value={"remuxed": True, "size": 2, "error": None})), \
             patch.object(ma.file_service, "download_file", new=AsyncMock(return_value=b"REMUXED")), \
             patch.object(ma, "ffprobe_duration_async", new=fake_probe):
            await ma.probe_duration_after_remux("r.webm", fallback_bytes=b"RAW", caller="t")

        assert seen == [b"REMUXED"], seen

    async def test_faststart_failure_falls_back_to_local_bytes(self):
        async def fake_probe(data):
            return 120 if data == b"RAW" else None

        with patch.object(ma, "run_faststart", new=AsyncMock(return_value={"remuxed": False, "size": 0, "error": "boom"})), \
             patch.object(ma, "ffprobe_duration_async", new=fake_probe):
            dur = await ma.probe_duration_after_remux("r.webm", fallback_bytes=b"RAW", caller="t")

        assert dur == 120

    async def test_empty_download_falls_back_to_local_bytes(self):
        with patch.object(ma, "run_faststart", new=AsyncMock(return_value={"remuxed": True, "size": 2, "error": None})), \
             patch.object(ma.file_service, "download_file", new=AsyncMock(return_value=b"")), \
             patch.object(ma, "ffprobe_duration_async", new=AsyncMock(return_value=77)):
            dur = await ma.probe_duration_after_remux("r.webm", fallback_bytes=b"RAW", caller="t")

        assert dur == 77

    async def test_probe_never_raises(self):
        """探测失败不得阻断业务：返回 None，不抛。"""
        with patch.object(ma, "run_faststart", new=AsyncMock(side_effect=RuntimeError("boom"))):
            dur = await ma.probe_duration_after_remux("r.webm", caller="t")
        assert dur is None

    async def test_invalid_duration_returns_none(self):
        """0 / 负值视为无效（静音/空产物），不能让它们写进字段。"""
        with patch.object(ma, "run_faststart", new=AsyncMock(return_value={"remuxed": True, "size": 2, "error": None})), \
             patch.object(ma.file_service, "download_file", new=AsyncMock(return_value=b"x")), \
             patch.object(ma, "ffprobe_duration_async", new=AsyncMock(return_value=0)):
            dur = await ma.probe_duration_after_remux("r.webm", caller="t")
        assert dur is None


class TestApplyAudioReady:
    async def test_writes_all_four_fields_together(self):
        """四字段一次性写全 —— 这是"单一所有者"的核心契约。"""
        m = _meeting()
        db = MagicMock()

        with patch.object(ma, "probe_duration_after_remux", new=AsyncMock(return_value=6874)):
            dur = await ma.apply_audio_ready(db, m, "recordings/1/merged.webm", caller="t")

        assert m.audio_url == "recordings/1/merged.webm"
        assert m.upload_status == "completed"
        assert m.media_duration_seconds == 6874
        assert m.audio_duration == 6874
        assert dur == 6874

    async def test_audio_duration_mirrors_media_no_wallclock(self):
        """audio_duration 只能是媒体时长的镜像，不存在墙钟差兜底。"""
        m = _meeting(audio_duration=9999)  # 预置一个"旧墙钟值"

        with patch.object(ma, "probe_duration_after_remux", new=AsyncMock(return_value=None)):
            await ma.apply_audio_ready(MagicMock(), m, "r.webm", caller="t")

        assert m.media_duration_seconds is None
        assert m.audio_duration is None, "探测失败时不得残留旧值"

    async def test_does_not_commit(self):
        """提交权留给调用方（保证与该端点其它状态迁移原子生效）。"""
        db = MagicMock()
        db.commit = AsyncMock()
        m = _meeting()

        with patch.object(ma, "probe_duration_after_remux", new=AsyncMock(return_value=10)):
            await ma.apply_audio_ready(db, m, "r.webm", caller="t")

        db.commit.assert_not_awaited()


class TestClearAudioState:
    def test_clears_all_four_fields(self):
        m = _meeting(audio_url="r.webm", upload_status="completed",
                     media_duration_seconds=6874, audio_duration=6874)
        ma.clear_audio_state(m)

        assert m.audio_url is None
        assert m.upload_status == "pending"
        assert m.media_duration_seconds is None
        assert m.audio_duration is None

    def test_is_idempotent(self):
        m = _meeting()
        ma.clear_audio_state(m)
        ma.clear_audio_state(m)
        assert m.audio_url is None
        assert m.media_duration_seconds is None
