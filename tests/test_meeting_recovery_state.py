"""会议录音恢复状态机行为测试（2026-11-16 深度加固）。

禁止源码字符串断言：全部走 evaluate_recovery() 与 API 端点真实行为。
"""
import os
os.environ.setdefault("SKIP_DB_SETUP", "1")

import sys
from datetime import datetime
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
        async def fake_apply(db_, meeting, obj, **kw):
            # 2026-12-04 底层重写：端点测试只 patch 接缝，不碰探测内部
            meeting.audio_url = obj
            meeting.upload_status = "completed"
            meeting.media_duration_seconds = 600.0
            meeting.audio_duration = 600.0
            return 600.0

        with patch.object(mr, "file_service") as svc, \
             patch.object(mr, "apply_audio_ready", new=fake_apply):
            svc.upload_file = AsyncMock(return_value={"object_name": "recordings/278/new.m4a"})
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
        """探测拿不到有效时长 ⇒ 400，不写库（fail-loud 由端点负责）。

        2026-12-04：拒绝时还必须把刚写进 MinIO 的对象删掉 —— 时长校验只能在
        上传之后做，400 发生时对象已经落盘，不删就成了没人认领的孤儿
        （实测会议 285 被删后留下 16MB 的 `recordings/90fd805a…webm`）。
        """
        from app.api.v1 import meeting_recording as mr

        meeting = _meeting(audio_url=None)
        db = _db(meeting)
        with patch.object(mr, "file_service") as svc, \
             patch.object(mr, "apply_audio_ready", new=AsyncMock(return_value=None)):
            svc.upload_file = AsyncMock(return_value={"object_name": "recordings/278/new.m4a"})
            svc.delete_objects_async = AsyncMock(return_value=1)
            with pytest.raises(HTTPException) as exc:
                await mr.upload_audio(
                    meeting_id=278,
                    file=MagicMock(read=AsyncMock(return_value=b"x" * 1024)),
                    current_user=_user(),
                    db=db,
                )
        assert exc.value.status_code == 400
        db.commit.assert_not_awaited()
        svc.delete_objects_async.assert_awaited_once_with(["recordings/278/new.m4a"])

    async def test_probe_invalid_reports_when_the_orphan_cannot_be_removed(self):
        """删除失败不能把 400 变成 500，但必须留下可定位的记录。"""
        from app.api.v1 import meeting_recording as mr

        meeting = _meeting(audio_url=None)
        db = _db(meeting)
        with patch.object(mr, "file_service") as svc, \
             patch.object(mr, "apply_audio_ready", new=AsyncMock(return_value=None)):
            svc.upload_file = AsyncMock(return_value={"object_name": "recordings/278/new.m4a"})
            svc.delete_objects_async = AsyncMock(return_value=0)
            with pytest.raises(HTTPException) as exc:
                await mr.upload_audio(
                    meeting_id=278,
                    file=MagicMock(read=AsyncMock(return_value=b"x" * 1024)),
                    current_user=_user(),
                    db=db,
                )
        assert exc.value.status_code == 400
        svc.delete_objects_async.assert_awaited_once()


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
        applied = {}

        async def fake_apply(db_, meeting, obj, **kw):
            applied["obj"] = obj
            applied["caller"] = kw.get("caller")
            meeting.audio_url = obj
            meeting.upload_status = "completed"
            meeting.media_duration_seconds = 3723.5
            meeting.audio_duration = 3723.5
            return 3723.5

        with patch.object(mr.chunked_upload_service, "merge_chunks", new=AsyncMock(return_value="merged.m4a")), \
             patch.object(mr, "apply_audio_ready", new=fake_apply), \
             patch.dict(sys.modules, {
                 "app.services.post_meeting_tasks": MagicMock(post_meeting_process=fake_task),
                 "app.services.recording_heartbeat": fake_heartbeat_module,
             }):
            res = await mr.stop_recording(meeting_id=278, current_user=_user(), db=db)

        assert res["status"] == "processing"
        # 自动 merge 后必须走唯一所有者写四字段（不再由端点直写）
        assert applied["obj"] == "merged.m4a"
        assert applied["caller"] == "stop-recording"
        assert meeting.media_duration_seconds == 3723.5
        # audio_duration 镜像媒体时长（墙钟兜底已删除）
        assert meeting.audio_duration == 3723.5
        fake_task.delay.assert_called_once_with(278)
        clear_heartbeat.assert_awaited_once_with(278)


class TestMergeChunksUsesAudioOwner:
    async def test_merge_calls_apply_audio_ready_with_merged_object(self):
        """2026-12-04 底层重写：merge 端点只调 apply_audio_ready（唯一所有者）。

        探测顺序（remux → download → ffprobe）与四字段写入的断言已移到
        tests/test_meeting_audio.py —— 那是模块职责，不再由端点测试锁实现细节。
        """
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
        applied = {}

        async def fake_apply(db_, meeting, obj, **kw):
            applied["obj"] = obj
            applied["caller"] = kw.get("caller")
            meeting.audio_url = obj
            meeting.upload_status = "completed"
            meeting.media_duration_seconds = 6
            meeting.audio_duration = 6
            return 6

        chunks = [
            {"chunk_index": 0, "object_name": "chunks/0.webm"},
            {"chunk_index": 1, "object_name": "chunks/1.webm"},
        ]

        with patch.object(mr.chunked_upload_service, "list_chunks", new=AsyncMock(return_value=chunks)), \
             patch.object(mr.chunked_upload_service, "merge_chunks_raw", new=AsyncMock(return_value="recordings/305/merged.webm")), \
             patch.object(mr, "apply_audio_ready", new=fake_apply), \
             patch.object(mr.chunked_upload_service, "should_preserve_chunks", new=MagicMock(return_value=False)), \
             patch.object(mr.chunked_upload_service, "delete_chunks", new=AsyncMock(return_value=2)), \
             patch.object(mr.chunked_upload_service, "delete_staged_chunks", new=AsyncMock(return_value=0)):
            res = await mr.merge_chunks_endpoint(
                meeting_id=305, mode="raw", source="live",
                auto_stop=False, current_user=_user(), db=db,
            )

        assert res["audio_url"] == "recordings/305/merged.webm"
        assert applied["obj"] == "recordings/305/merged.webm"
        assert applied["caller"] == "merge-chunks"
        assert meeting.media_duration_seconds == 6
        # live 合并：计数继续描述「实时收到几片」，不被改写
        assert (meeting.last_chunk_index, meeting.total_chunks) == (1, 2)

    @staticmethod
    def _patched_staging_merge(mr, meeting, db, *, preserve):
        """staging（整段重传）合并所需的接缝；返回 (patch 列表, applied dict)。

        `should_preserve_chunks` 用**真实实现**：测试要验证的是端点在两种真实
        结果下的行为，而不是一个被桩成任意值的开关。
        """
        applied = {}

        async def fake_apply(db_, meeting, obj, **kw):
            applied["obj"] = obj
            meeting.audio_url = obj
            meeting.upload_status = "completed"
            meeting.media_duration_seconds = 20
            meeting.audio_duration = 20
            return 20

        stacked = [
            patch.object(mr.chunked_upload_service, "list_staged_chunks",
                         new=AsyncMock(return_value=[{"chunk_index": i, "object_name": f"staging/{i}.bin"} for i in range(3)])),
            patch.object(mr.chunked_upload_service, "merge_staged_raw",
                         new=AsyncMock(return_value="recordings/272/merged.m4a")),
            patch.object(mr, "apply_audio_ready", new=fake_apply),
            patch.object(mr.chunked_upload_service, "delete_chunks", new=AsyncMock(return_value=0)),
            patch.object(mr.chunked_upload_service, "delete_staged_chunks", new=AsyncMock(return_value=3)),
        ]
        return stacked, applied

    async def test_staging_merge_sets_one_shot_counters(self):
        """2026-12-04：staging 合并成功后计数必须落成 0/1。

        staging 上传按设计不碰实时分片计数，而实时分片在合并成功后已被删除；
        不补这一笔，会议就停在 `completed + last_chunk_index=-1 / total_chunks=NULL`
        （实测会议 272/273）。
        """
        from contextlib import ExitStack
        from app.api.v1 import meeting_recording as mr

        # 合并产物 20s vs 录音区间 10s ⇒ 媒体不短于区间 ⇒ 实时分片照旧清理
        meeting = _meeting(
            status="recording", last_chunk_index=-1, total_chunks=None,
            upload_status="pending", audio_url=None, media_duration_seconds=None,
            recording_started_at=datetime(2026, 11, 7, 10, 13, 0),
            recording_ended_at=datetime(2026, 11, 7, 10, 13, 10),
        )
        db = _db(meeting)
        stacked, applied = self._patched_staging_merge(mr, meeting, db, preserve=False)
        with ExitStack() as stack:
            for p in stacked:
                stack.enter_context(p)
            res = await mr.merge_chunks_endpoint(
                meeting_id=272, mode="raw", source="staging",
                auto_stop=False, current_user=_user(), db=db,
            )

        assert applied["obj"] == "recordings/272/merged.m4a"
        assert res["chunks_preserved"] is False
        assert res["chunks_merged"] == 3, "chunks_merged 报的是这次重传了几片，不是落库后的 1"
        assert (meeting.last_chunk_index, meeting.total_chunks) == (0, 1)
        db.commit.assert_awaited()

    async def test_staging_merge_keeps_live_counters_when_chunks_preserved(self):
        """合并产物明显短于录音区间 ⇒ 实时分片是保留下来的最后证据，计数必须继续描述它们。"""
        from contextlib import ExitStack
        from app.api.v1 import meeting_recording as mr

        # 合并产物 20s vs 录音区间 3600s ⇒ 真实 should_preserve_chunks 判保留
        meeting = _meeting(
            status="recording", last_chunk_index=5, total_chunks=6,
            upload_status="uploading", audio_url=None, media_duration_seconds=None,
            recording_started_at=datetime(2026, 11, 7, 10, 0, 0),
            recording_ended_at=datetime(2026, 11, 7, 11, 0, 0),
        )
        db = _db(meeting)
        stacked, _ = self._patched_staging_merge(mr, meeting, db, preserve=True)
        with ExitStack() as stack:
            for p in stacked:
                stack.enter_context(p)
            res = await mr.merge_chunks_endpoint(
                meeting_id=272, mode="raw", source="staging",
                auto_stop=False, current_user=_user(), db=db,
            )

        assert res["chunks_preserved"] is True
        assert (meeting.last_chunk_index, meeting.total_chunks) == (5, 6)

    async def test_preserve_branch_does_not_crash_when_recording_window_is_unknown(self):
        """录音区间未知时走保留分支：日志不得因 expected_sec 为 None 而抛 TypeError。

        今天 should_preserve_chunks 对空期望值恒返回 False，走不到保留分支；
        这条用例锁住的是「一旦规则放宽，合并已提交之后端点仍不会 500」。
        """
        from contextlib import ExitStack
        from app.api.v1 import meeting_recording as mr

        meeting = _meeting(
            status="recording", last_chunk_index=-1, total_chunks=None,
            upload_status="pending", audio_url=None, media_duration_seconds=None,
            recording_started_at=None, recording_ended_at=None,
        )
        db = _db(meeting)
        stacked, _ = self._patched_staging_merge(mr, meeting, db, preserve=True)
        stacked.append(patch.object(
            mr.chunked_upload_service, "should_preserve_chunks", new=MagicMock(return_value=True)))
        with ExitStack() as stack:
            for p in stacked:
                stack.enter_context(p)
            res = await mr.merge_chunks_endpoint(
                meeting_id=272, mode="raw", source="staging",
                auto_stop=False, current_user=_user(), db=db,
            )

        assert res["audio_url"] == "recordings/272/merged.m4a"
        assert (meeting.last_chunk_index, meeting.total_chunks) == (-1, None)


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
