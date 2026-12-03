"""会议录音恢复状态机行为测试（2026-11-16 深度加固）。

禁止源码字符串断言：全部走 evaluate_recovery() 与 API 端点真实行为。
"""
import os
os.environ.setdefault("SKIP_DB_SETUP", "1")

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

sys.path.insert(0, str(Path(__file__).parent.parent.parent))


def _meeting(**overrides):
    values = dict(
        status="error",
        audio_url=None,
        last_chunk_index=-1,
        media_duration_seconds=None,
        audio_duration=0,
        upload_status="completed",
        total_chunks=1,
        created_by=58,
        id=278,
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def _db(meeting):
    result = MagicMock()
    result.scalar_one_or_none.return_value = meeting
    db = MagicMock()
    db.execute = AsyncMock(return_value=result)
    db.commit = AsyncMock()
    return db


def _user(uid=58):
    return SimpleNamespace(id=uid)


class TestEvaluateRecoveryMatrix:
    def test_recording(self):
        from app.services.meeting_recovery import evaluate_recovery

        r = evaluate_recovery(_meeting(status="recording", last_chunk_index=2))
        assert r["state"] == "recording"
        assert r["recommended_action"] == "resume"
        assert r["can_upload"] and r["can_merge"] and not r["can_reprocess"]

    @pytest.mark.parametrize("status", ["processing", "completed", "scheduled", None])
    def test_non_error_non_recording_closed(self, status):
        from app.services.meeting_recovery import evaluate_recovery

        r = evaluate_recovery(_meeting(status=status, audio_url="x.m4a", last_chunk_index=3))
        assert r["recommended_action"] == "none"
        assert not r["can_upload"] and not r["can_merge"] and not r["can_reprocess"]

    def test_error_with_long_audio_reprocess(self):
        from app.services.meeting_recovery import evaluate_recovery

        r = evaluate_recovery(
            _meeting(audio_url="recordings/255/merged.m4a", media_duration_seconds=3600)
        )
        assert r["recommended_action"] == "reprocess"
        assert r["can_reprocess"] and not r["can_upload"] and not r["can_merge"]

    def test_error_with_short_audio_reupload(self):
        from app.services.meeting_recovery import evaluate_recovery

        r = evaluate_recovery(
            _meeting(audio_url="recordings/278/merged.m4a", media_duration_seconds=4)
        )
        assert r["recommended_action"] == "reupload"
        assert not r["can_reprocess"]
        assert r["can_upload"] and r["can_merge"]

    def test_error_with_zero_duration_reupload_not_reprocess(self):
        from app.services.meeting_recovery import evaluate_recovery

        r = evaluate_recovery(
            _meeting(audio_url="recordings/279/merged.m4a", media_duration_seconds=0)
        )
        assert r["recommended_action"] == "reupload"
        assert r["can_upload"] and not r["can_reprocess"]

    def test_error_with_audio_duration_none_allows_reprocess(self):
        from app.services.meeting_recovery import evaluate_recovery

        r = evaluate_recovery(_meeting(audio_url="recordings/old/merged.m4a"))
        assert r["recommended_action"] == "reprocess"

    def test_error_chunks_only_never_reprocess(self):
        from app.services.meeting_recovery import evaluate_recovery

        r = evaluate_recovery(_meeting(last_chunk_index=1))
        assert r["recommended_action"] in ("reupload", "merge_first")
        assert r["can_upload"] and not r["can_reprocess"]

    def test_error_no_audio_no_chunks_reupload(self):
        from app.services.meeting_recovery import evaluate_recovery

        r = evaluate_recovery(_meeting(last_chunk_index=-1))
        assert r["recommended_action"] == "reupload"
        assert r["can_upload"] and not r["can_merge"] and not r["can_reprocess"]


class TestUploadStatusRecovery:
    async def test_returns_recovery_and_duration(self):
        from app.api.v1 import meeting_recording as mr

        meeting = _meeting(status="error", audio_url="x.m4a", media_duration_seconds=4)
        res = await mr.get_upload_status(meeting_id=278, current_user=_user(), db=_db(meeting))
        assert res["media_duration_seconds"] == 4
        assert res["recovery"]["recommended_action"] == "reupload"
        assert res["recovery"]["can_reprocess"] is False

    async def test_cross_user_readable_but_audio_url_masked(self):
        """非 owner 也能读恢复状态（reprocess 全体可用），但 audio_url 脱敏。"""
        from app.api.v1 import meeting_recording as mr

        meeting = _meeting(created_by=58, audio_url="recordings/278/merged.m4a",
                          media_duration_seconds=4)
        res = await mr.get_upload_status(meeting_id=278, current_user=_user(99), db=_db(meeting))
        assert res["audio_url"] is None
        assert res["media_duration_seconds"] == 4
        assert res["recovery"]["recommended_action"] == "reupload"


class TestUploadAudioHardGuard:
    async def test_long_audio_cannot_be_overwritten(self):
        """error + 长 audio_url（建议 reprocess）：不允许整段覆盖。"""
        from app.api.v1 import meeting_recording as mr

        meeting = _meeting(audio_url="recordings/278/merged.m4a", media_duration_seconds=400)
        with patch.object(mr, "file_service") as svc:
            with pytest.raises(HTTPException) as exc:
                await mr.upload_audio(
                    meeting_id=278,
                    file=MagicMock(read=AsyncMock(return_value=b"x" * 1024)),
                    current_user=_user(),
                    db=_db(meeting),
                )
        assert exc.value.status_code == 400
        svc.upload_file.assert_not_called()

    async def test_short_audio_with_existing_audio_url_allows_overwrite(self):
        """error + 短 audio_url（建议 reupload）：允许补传覆盖，写新对象与元数据。"""
        from app.api.v1 import meeting_recording as mr

        meeting = _meeting(audio_url="recordings/278/merged.m4a", media_duration_seconds=4)
        db = _db(meeting)
        with patch.object(mr, "file_service") as svc, \
             patch.object(mr, "ffprobe_duration_async", new=AsyncMock(return_value=600.0)), \
             patch.object(mr, "run_faststart", new=AsyncMock(return_value={"remuxed": True, "size": 1024, "error": None})):
            svc.upload_file = AsyncMock(return_value={"object_name": "recordings/278/new.m4a"})
            # 2026-12-04: upload-audio 探测 remux 后对象，需一并 mock download_file
            svc.download_file = AsyncMock(return_value=b"remuxed")
            res = await mr.upload_audio(
                meeting_id=278,
                file=MagicMock(read=AsyncMock(return_value=b"x" * 1024)),
                current_user=_user(),
                db=db,
            )
        assert res["audio_url"] == "recordings/278/new.m4a"
        assert meeting.audio_url == "recordings/278/new.m4a"
        assert meeting.media_duration_seconds == 600.0
        assert meeting.last_chunk_index == 0
        assert meeting.total_chunks == 1
        assert meeting.upload_status == "completed"
        db.commit.assert_awaited_once()

    async def test_probe_invalid_fails_loud(self):
        """ffprobe 返回 0/None ⇒ 400，不写库。"""
        from app.api.v1 import meeting_recording as mr

        meeting = _meeting(audio_url=None)
        db = _db(meeting)
        with patch.object(mr, "file_service") as svc, \
             patch.object(mr, "ffprobe_duration_async", new=AsyncMock(return_value=0)), \
             patch.object(mr, "run_faststart", new=AsyncMock(return_value={"remuxed": True, "size": 1024, "error": None})):
            svc.upload_file = AsyncMock(return_value={"object_name": "recordings/278/new.m4a"})
            with pytest.raises(HTTPException) as exc:
                await mr.upload_audio(
                    meeting_id=278,
                    file=MagicMock(read=AsyncMock(return_value=b"x" * 1024)),
                    current_user=_user(),
                    db=db,
                )
        assert exc.value.status_code == 400
        db.commit.assert_not_awaited()


class TestMergeStatusGuard:
    @pytest.mark.parametrize("status", ["processing", "completed"])
    async def test_pipeline_statuses_rejected(self, status):
        from app.api.v1 import meeting_recording as mr

        meeting = _meeting(status=status, last_chunk_index=3)
        db = _db(meeting)
        with patch.object(mr, "chunked_upload_service") as svc:
            with pytest.raises(HTTPException) as exc:
                await mr.merge_chunks_endpoint(meeting_id=278, current_user=_user(), db=db)
        assert exc.value.status_code == 400
        svc.merge_chunks.assert_not_called()

    @pytest.mark.parametrize("status", ["recording", "error"])
    async def test_recording_and_error_pass_guard(self, status):
        """只验证守卫放行到后续 chunk 校验，不做真实 merge（无 MinIO）。"""
        from app.api.v1 import meeting_recording as mr

        meeting = _meeting(status=status, last_chunk_index=-1)
        with pytest.raises(HTTPException) as exc:
            await mr.merge_chunks_endpoint(meeting_id=278, current_user=_user(), db=_db(meeting))
        assert exc.value.status_code == 400
        assert "无可合并的 chunk" in str(exc.value.detail)


class TestReprocessHardGuards:
    @pytest.mark.parametrize("duration", [4, 0, -1])
    async def test_short_or_zero_audio_rejected(self, duration):
        from app.api.v1 import meeting_recording as mr

        meeting = _meeting(audio_url="recordings/278/merged.m4a", media_duration_seconds=duration)
        with pytest.raises(HTTPException) as exc:
            await mr.reprocess_meeting(meeting_id=278, current_user=_user(), db=_db(meeting))
        assert exc.value.status_code == 400
        assert "静音" in str(exc.value.detail)

    async def test_concurrent_claim_conflict(self):
        """条件 UPDATE 必须是 UPDATE ... WHERE status='error'；fake db 捕获真实 SQL/参数。"""
        from app.api.v1 import meeting_recording as mr

        meeting = _meeting(audio_url="recordings/278/merged.m4a", media_duration_seconds=3600)
        result = MagicMock()
        result.scalar_one_or_none.return_value = meeting
        claim = MagicMock()
        claim.rowcount = 0
        calls = []

        async def fake_execute(stmt, *args, **kwargs):
            calls.append((str(stmt), args, kwargs))
            return result if len(calls) == 1 else claim

        db = _db(meeting)
        db.execute = AsyncMock(side_effect=fake_execute)
        with pytest.raises(HTTPException) as exc:
            await mr.reprocess_meeting(meeting_id=278, current_user=_user(), db=db)
        assert exc.value.status_code == 409
        db.commit.assert_not_awaited()
        assert len(calls) == 2
        update_sql = calls[1][0].upper()
        assert "UPDATE" in update_sql
        assert "WHERE" in update_sql
        assert "STATUS" in update_sql and "ERROR" in update_sql


class TestStopRecordingAutoMergeDuration:
    async def test_automerge_empty_object_name_fails_loud(self):
        """merge 服务返回空 object_name ⇒ 500 且不触发后处理。"""
        from app.api.v1 import meeting_recording as mr

        meeting = _meeting(
            status="recording",
            last_chunk_index=1,
            upload_status="uploading",
            audio_url=None,
            recording_started_at=None,
        )
        db = _db(meeting)
        fake_task = MagicMock()
        fake_task.delay = MagicMock()

        with patch.object(mr.chunked_upload_service, "merge_chunks", new=AsyncMock(return_value="")), \
             patch.dict(sys.modules, {"app.services.post_meeting_tasks": MagicMock(post_meeting_process=fake_task)}):
            with pytest.raises(HTTPException) as exc:
                await mr.stop_recording(meeting_id=278, current_user=_user(), db=db)
        assert exc.value.status_code == 500
        fake_task.delay.assert_not_called()

    async def test_automerge_success_probes_duration_after_remux(self):
        """2026-12-04 行为变更：自动 merge 后**必须**探测时长。

        旧行为（2026-11-16）以「2h+ 会议下载可能 OOM」为由不探测，
        后果是 media_duration_seconds 留 NULL ⇒ stop-recording 用墙钟差冒充媒体时长
        （303 记成 359s / 真实 5.8s，时长字段说谎，类 20.220）。
        现在三条探测路径统一为「先 faststart remux 再 ffprobe」，
        merge-chunks 路径已在 307（2h / 110MB）实测可承受。
        """
        from app.api.v1 import meeting_recording as mr

        meeting = _meeting(
            status="recording",
            last_chunk_index=1,
            upload_status="uploading",
            audio_url=None,
            recording_started_at=None,
            error_reason="old error",
            audio_duration=0,
        )
        db = _db(meeting)
        fake_task = MagicMock()
        fake_task.delay = MagicMock()
        clear_heartbeat = AsyncMock()
        fake_heartbeat_module = MagicMock(clear_recording_heartbeat=clear_heartbeat)
        download = AsyncMock(return_value=b"bytes")
        probe = AsyncMock(return_value=3723.5)

        with patch.object(mr.chunked_upload_service, "merge_chunks", new=AsyncMock(return_value="merged.m4a")), \
             patch.object(mr.file_service, "download_file", new=download), \
             patch.object(mr, "ffprobe_duration_async", new=probe), \
             patch.object(mr, "run_faststart", new=AsyncMock(return_value={"remuxed": True, "size": 1024, "error": None})), \
             patch.dict(sys.modules, {
                 "app.services.post_meeting_tasks": MagicMock(post_meeting_process=fake_task),
                 "app.services.recording_heartbeat": fake_heartbeat_module,
             }):
            res = await mr.stop_recording(meeting_id=278, current_user=_user(), db=db)

        assert res["status"] == "processing"
        assert meeting.audio_url == "merged.m4a"
        # 新行为：探测后写入真实媒体时长（不再留 NULL 让墙钟差兜底）
        assert meeting.media_duration_seconds == 3723.5
        download.assert_awaited()
        probe.assert_awaited()
        fake_task.delay.assert_called_once_with(278)
        clear_heartbeat.assert_awaited_once_with(278)


class TestMergeChunksDurationProbeOrder:
    async def test_faststart_precedes_probe_and_writes_duration(self):
        """2026-12-03 会议 305 实证: raw 拼接的 webm 无 duration metadata,
        ffprobe 必须先等 faststart remux 完成再探测, 否则拿到 None。
        顺序断言: faststart → download → probe。"""
        from app.api.v1 import meeting_recording as mr

        meeting = _meeting(
            status="recording",
            last_chunk_index=1,
            total_chunks=2,
            upload_status="uploading",
            audio_url=None,
            media_duration_seconds=None,
            recording_started_at=None,
        )
        db = _db(meeting)
        events = []

        async def fake_faststart(name):
            events.append("faststart")
            return {"remuxed": True, "size": 100, "error": None}

        async def fake_download(name):
            events.append("download")
            return b"remuxed-webm-bytes"

        async def fake_probe(data):
            events.append("probe")
            return 6

        chunks = [
            {"chunk_index": 0, "object_name": "chunks/0.webm"},
            {"chunk_index": 1, "object_name": "chunks/1.webm"},
        ]

        with patch.object(mr.chunked_upload_service, "list_chunks", new=AsyncMock(return_value=chunks)),              patch.object(mr.chunked_upload_service, "merge_chunks_raw", new=AsyncMock(return_value="recordings/305/merged.webm")),              patch.object(mr.file_service, "download_file", new=fake_download),              patch.object(mr, "ffprobe_duration_async", new=fake_probe),              patch.object(mr, "run_faststart", new=fake_faststart),              patch.object(mr.chunked_upload_service, "should_preserve_chunks", new=MagicMock(return_value=False)),              patch.object(mr.chunked_upload_service, "delete_chunks", new=AsyncMock(return_value=2)),              patch.object(mr.chunked_upload_service, "delete_staged_chunks", new=AsyncMock(return_value=0)):
            res = await mr.merge_chunks_endpoint(
                meeting_id=305, mode="raw", source="live",
                auto_stop=False, current_user=_user(), db=db,
            )

        assert res["audio_url"] == "recordings/305/merged.webm"
        assert meeting.media_duration_seconds == 6
        assert events == ["faststart", "download", "probe"], events

class TestResetHeartbeatCleanup:
    async def test_reset_clears_heartbeat_and_metadata(self):
        from app.api.v1 import meeting_recording as mr

        meeting = _meeting(status="error", audio_url="old.m4a", media_duration_seconds=4)
        meeting.error_reason = "orphan cleanup"
        db = _db(meeting)
        clear_heartbeat = AsyncMock()

        with patch.object(mr, "chunked_upload_service") as svc, patch.dict(
            sys.modules,
            {"app.services.recording_heartbeat": MagicMock(clear_recording_heartbeat=clear_heartbeat)},
        ):
            svc.delete_chunks = AsyncMock(return_value=1)
            svc.delete_staged_chunks = AsyncMock(return_value=2)
            svc.delete_merged = AsyncMock(return_value=0)
            res = await mr.reset_chunks_endpoint(meeting_id=278, current_user=_user(), db=db)

        assert res["reset"] is True
        assert res["deleted_chunks"] == 3
        svc.delete_staged_chunks.assert_awaited_once_with(278)
        clear_heartbeat.assert_awaited_once_with(278)
        assert meeting.media_duration_seconds is None
        assert meeting.error_reason is None
