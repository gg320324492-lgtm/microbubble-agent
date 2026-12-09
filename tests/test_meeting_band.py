"""会议时间带端点（2026-12-05；2026-12-06 去掉人工确认/改判后收窄）。

分两层：
- **纯函数层**（不连库）：``meeting_band`` 的守恒等式、缺口判定、中点归属、阶段泳道；
- **端点层**（需 DB）：两个端点的行为，以及「只呈现识别结果」这条契约。

**没有任何确认 / 改判 / 改名用例** —— 用户 2026-12-06 要求「识别结果是什么就是什么」，
人工改写入口（裁决端点、改名端点）已整体删除。

跑法（容器内）:
    docker exec -w /app -e PYTHONPATH=/app microbubble-agent-app-1 \\
        python /tmp/run_pytest_env.py tests/test_meeting_band.py -q
"""
from types import SimpleNamespace

import pytest

from app.services.meeting_band import (
    DEFAULT_BINS,
    build_band,
    clamp_bins,
    gap_durations,
    gap_intervals_from_spans,
    resolve_duration,
    segments_in_window,
    stage_lanes,
)


# ---------------------------------------------------------------------------
# 纯函数层
# ---------------------------------------------------------------------------


def _entries(*specs):
    return [{"speaker": sp, "text": t, "start": a, "end": b} for sp, t, a, b in specs]


def test_band_numbers_add_up():
    """守恒：total == binned + unbinnable（缺时间戳的段单独计，不许悄悄丢）。"""
    entries = _entries(
        ("甲", "a", 0.0, 10.0),
        ("甲", "b", 20.0, 30.0),
        ("乙", "c", 100.0, 110.0),
        ("发言人?", "d", 100.0, 105.0),
        ("甲", "无时间戳", None, None),
    )
    band = build_band(entries, duration_seconds=120.0, bins=20)

    assert band["total_segments"] == 5
    assert band["unbinnable_segments"] == 1
    assert band["binned_segments"] == 4
    assert band["total_segments"] == band["binned_segments"] + band["unbinnable_segments"]
    assert sum(band["density"]) == band["binned_segments"]


def test_band_has_no_confirmation_fields():
    """契约：带里**没有**任何人工确认语义字段（识别结果是什么就是什么）。"""
    band = build_band(_entries(("甲", "a", 0.0, 10.0)), duration_seconds=60.0, bins=20)
    for forbidden in (
        "confirmed_segments", "unconfirmed_segments", "conflict_segments",
        "confirmed", "conflict", "adjudicated_speaker",
    ):
        assert forbidden not in band, f"带里不该再有 {forbidden}"
    for lane in band["lanes"]:
        assert "confirmed" not in lane and "conflict" not in lane
        assert "confirmed_bins" not in lane


def test_segments_have_no_confirmation_fields():
    win = segments_in_window(_entries(("甲", "a", 0.0, 10.0)), start=0.0, end=20.0)
    item = win["items"][0]
    assert set(item) == {"index", "start", "end", "speaker", "text"}
    assert item["speaker"] == "甲"


def test_unknown_speaker_lane_sorts_last():
    """「发言人?」是兜底不是人，永远排最后（与段数无关）。"""
    entries = _entries(
        ("发言人?", "a", 0.0, 5.0), ("发言人?", "b", 5.0, 10.0), ("发言人?", "c", 10.0, 15.0),
        ("甲", "d", 20.0, 25.0),
    )
    band = build_band(entries, duration_seconds=60.0, bins=20)
    assert [ln["speaker"] for ln in band["lanes"]] == ["甲", "发言人?"]


def test_gap_bins_only_when_audio_exists():
    """0 段的格子：有音频才算缺口；没音频是「本来就没录」，不是缺口。"""
    entries = _entries(("甲", "a", 0.0, 5.0))
    with_audio = build_band(entries, duration_seconds=100.0, bins=20, has_audio=True)
    without = build_band(entries, duration_seconds=100.0, bins=20, has_audio=False)
    assert with_audio["gap_bins"], "有音频时后面 19 格都该是缺口"
    assert without["gap_bins"] == []
    assert without["density"] == with_audio["density"], "密度不受 has_audio 影响"


def test_unknown_duration_means_no_bins_and_no_gaps():
    """时长未知 ⇒ 不分箱、不判缺口（不许把「不知道」画成「缺口」）。"""
    entries = _entries(("甲", "a", 0.0, 5.0))
    band = build_band(entries, duration_seconds=0.0, bins=20, has_audio=True)
    assert band["bin_seconds"] == 0.0
    assert band["gap_bins"] == [] and band["gaps"] == []
    assert band["unbinnable_segments"] == 1


def test_chunks_missing_is_total_minus_received():
    entries = _entries(("甲", "a", 0.0, 5.0))
    band = build_band(
        entries, duration_seconds=10.0, bins=20,
        total_chunks=21, last_chunk_index=19, upload_status="partial",
    )
    assert band["chunks"] == {"total": 21, "received": 20, "missing": 1, "upload_status": "partial"}


def test_duration_priority_media_then_transcript_then_wallclock():
    entries = _entries(("甲", "a", 0.0, 50.0))
    assert resolve_duration(entries, media_duration_seconds=80, audio_duration=999) == 80.0
    assert resolve_duration(entries, media_duration_seconds=None, audio_duration=999) == 50.0
    assert resolve_duration([], media_duration_seconds=None, audio_duration=999) == 999.0
    assert resolve_duration([], media_duration_seconds=None, audio_duration=None) == 0.0


def test_clamp_bins_keeps_out_of_range_values_in_bounds():
    assert clamp_bins(5) == 20
    assert clamp_bins(9999) == 400
    assert clamp_bins("abc") == DEFAULT_BINS
    assert clamp_bins(None) == DEFAULT_BINS


def test_gap_intervals_between_segments_matches_legacy_rule():
    """相邻段之间的空窗：与质量门禁原来的内联实现逐值相同。"""
    spans = [(0.0, 10.0), (20.0, 30.0), (30.0, 40.0)]
    assert gap_intervals_from_spans(spans) == [(10.0, 20.0)]
    assert gap_durations(spans) == [10.0]
    assert gap_intervals_from_spans([(0.0, 10.0), (10.0, 20.0)]) == []
    # 缺时间戳的项（门禁传进来是 None）被跳过
    assert gap_intervals_from_spans([(0.0, 10.0), None, (20.0, 30.0)]) == [(10.0, 20.0)]


def test_gap_intervals_edges_only_when_requested():
    spans = [(5.0, 10.0), (20.0, 30.0)]
    assert gap_intervals_from_spans(spans) == [(10.0, 20.0)]
    with_edges = gap_intervals_from_spans(spans, duration_seconds=40.0, include_edges=True)
    assert with_edges == [(0.0, 5.0), (10.0, 20.0), (30.0, 40.0)]


def test_gap_intervals_min_threshold_is_strictly_greater():
    spans = [(0.0, 10.0), (13.0, 20.0)]
    assert gap_intervals_from_spans(spans, min_gap_seconds=3.0) == []
    assert gap_intervals_from_spans(spans, min_gap_seconds=2.9) == [(10.0, 13.0)]


def test_band_reports_real_gap_intervals_not_only_bins():
    """缺口泳道按真实区间给；3.5 秒那种正常说话停顿**不该**算缺口。

    （2026-12-05 实测：阈值 3s 时会议 307 的 69 次正常停顿被画成 69 个洞。）
    """
    entries = _entries(
        ("甲", "a", 0.0, 10.0),
        ("甲", "b", 13.5, 20.0),     # 3.5s 停顿 ⇒ 不算
        ("甲", "c", 33.5, 40.0),     # 13.5s 缺口 ⇒ 算
    )
    band = build_band(entries, duration_seconds=100.0, bins=20, has_audio=True)
    assert {"start": 10.0, "end": 13.5, "seconds": 3.5} not in band["gaps"]
    assert {"start": 20.0, "end": 33.5, "seconds": 13.5} in band["gaps"]
    assert {"start": 40.0, "end": 100.0, "seconds": 60.0} in band["gaps"]


def test_band_gaps_warn_count_uses_60s_threshold():
    """疑似漏抓数按 60 秒（质量门禁 warn 阈值同源）统计，只报数不判 fail。"""
    entries = _entries(("甲", "a", 0.0, 10.0), ("甲", "b", 90.0, 95.0))
    band = build_band(entries, duration_seconds=100.0, bins=20, has_audio=True)
    assert [g["seconds"] for g in band["gaps"]] == [80.0]
    assert band["gaps_warn_count"] == 1

    short = _entries(("甲", "a", 0.0, 10.0), ("甲", "b", 25.0, 30.0))
    band2 = build_band(short, duration_seconds=40.0, bins=20, has_audio=True)
    assert band2["gaps_warn_count"] == 0


def test_band_has_no_gaps_without_audio():
    entries = _entries(("甲", "a", 0.0, 10.0))
    band = build_band(entries, duration_seconds=100.0, bins=20, has_audio=False)
    assert band["gaps"] == []


def test_stage_lanes_group_real_stage_names():
    rows = [
        SimpleNamespace(stage="transcribing", status="success"),
        SimpleNamespace(stage="identifying_speakers", status="success"),
        SimpleNamespace(stage="generating_analysis", status="error"),
    ]
    lanes = stage_lanes(rows)
    assert [ln["key"] for ln in lanes] == ["transcribe", "voiceprint", "minutes"]
    assert [ln["done"] for ln in lanes] == [True, True, False]
    assert [ln["failed"] for ln in lanes] == [False, False, True]


def test_stage_lanes_missing_is_not_done():
    """没跑过的阶段是 missing，不是「空」也不是「成功」。"""
    lanes = stage_lanes([])
    assert all(ln["status"] == "missing" for ln in lanes)
    assert not any(ln["done"] or ln["failed"] for ln in lanes)


def test_stage_lanes_later_row_wins_within_a_group():
    rows = [
        SimpleNamespace(stage="transcription", status="error"),
        SimpleNamespace(stage="transcribing", status="success"),
    ]
    lanes = stage_lanes(rows)
    assert lanes[0]["status"] == "success"
    assert lanes[0]["stage"] == "transcribing"


def test_window_uses_midpoint():
    entries = _entries(
        ("甲", "a", 0.0, 10.0),      # 中点 5
        ("乙", "b", 8.0, 14.0),      # 中点 11（start 在窗外，中点在窗内）
        ("丙", "c", 30.0, 40.0),     # 窗外
    )
    win = segments_in_window(entries, start=0.0, end=20.0)
    assert win["total"] == 2
    assert [i["index"] for i in win["items"]] == [0, 1]


def test_window_pagination_does_not_change_total():
    entries = _entries(*[("甲", str(i), float(i * 2), float(i * 2 + 1)) for i in range(10)])
    page1 = segments_in_window(entries, start=0.0, end=100.0, limit=3, offset=0)
    page2 = segments_in_window(entries, start=0.0, end=100.0, limit=3, offset=3)
    assert page1["total"] == page2["total"] == 10
    assert len(page1["items"]) == 3 and len(page2["items"]) == 3
    assert [i["index"] for i in page1["items"]] == [0, 1, 2]
    assert [i["index"] for i in page2["items"]] == [3, 4, 5]


# ---------------------------------------------------------------------------
# 端点层（需 DB）
# ---------------------------------------------------------------------------


async def _make_meeting(db, *, transcript, audio_url="recordings/1/merged.m4a",
                        media_duration_seconds=120, total_chunks=21, last_chunk_index=20):
    from datetime import datetime

    from app.models.meeting import Meeting

    m = Meeting(
        title="带测试会议",
        # start_time 是 NOT NULL（实测：缺它直接 NotNullViolationError）
        start_time=datetime(2026, 12, 4, 19, 30),
        status="completed",
        transcript=transcript,
        audio_url=audio_url,
        media_duration_seconds=media_duration_seconds,
        total_chunks=total_chunks,
        last_chunk_index=last_chunk_index,
        upload_status="completed",
    )
    db.add(m)
    await db.commit()
    await db.refresh(m)
    return m


@pytest.mark.asyncio
async def test_band_endpoint_returns_lanes_and_counts(client, auth_headers, db):
    m = await _make_meeting(db, transcript=_entries(
        ("甲", "a", 0.0, 10.0), ("乙", "b", 60.0, 70.0),
    ))
    res = await client.get(f"/api/v1/meetings/{m.id}/band", headers=auth_headers)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["meeting_id"] == m.id
    assert body["total_segments"] == 2
    assert {ln["speaker"] for ln in body["lanes"]} == {"甲", "乙"}
    assert body["chunks"]["missing"] == 0
    assert [s["key"] for s in body["stages"]] == ["transcribe", "voiceprint", "minutes"]
    assert "transcript" not in body, "带不能整包返回转录正文"


@pytest.mark.asyncio
async def test_band_endpoint_404_for_unknown_meeting(client, auth_headers):
    res = await client.get("/api/v1/meetings/99999999/band", headers=auth_headers)
    assert res.status_code == 404


@pytest.mark.asyncio
async def test_band_segments_endpoint_returns_window_items(client, auth_headers, db):
    m = await _make_meeting(db, transcript=_entries(
        ("甲", "a", 0.0, 10.0), ("乙", "b", 60.0, 70.0),
    ))
    res = await client.get(
        f"/api/v1/meetings/{m.id}/band/segments",
        params={"start": 0, "end": 30}, headers=auth_headers,
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["total"] == 1
    assert body["items"][0]["speaker"] == "甲"


@pytest.mark.asyncio
async def test_band_segments_rejects_end_not_greater_than_start(client, auth_headers, db):
    m = await _make_meeting(db, transcript=_entries(("甲", "a", 0.0, 10.0)))
    res = await client.get(
        f"/api/v1/meetings/{m.id}/band/segments",
        params={"start": 30, "end": 30}, headers=auth_headers,
    )
    assert res.status_code in (400, 422)


@pytest.mark.asyncio
async def test_band_endpoints_require_auth(client, db):
    m = await _make_meeting(db, transcript=_entries(("甲", "a", 0.0, 10.0)))
    assert (await client.get(f"/api/v1/meetings/{m.id}/band")).status_code in (401, 403)


@pytest.mark.asyncio
async def test_no_write_endpoint_for_speaker_labels_remains(client, auth_headers, db):
    """人工改写入口已整体删除：裁决端点与改名端点都必须不存在（405/404）。"""
    m = await _make_meeting(db, transcript=_entries(("甲", "a", 0.0, 10.0)))
    for method, path in (
        ("post", f"/api/v1/meetings/{m.id}/adjudications"),
        ("patch", f"/api/v1/meetings/{m.id}/transcript-speaker"),
    ):
        res = await getattr(client, method)(path, json={"seg_index": 0, "speaker": "甲"}, headers=auth_headers)
        assert res.status_code in (404, 405), f"{method.upper()} {path} 不该还存在（得到 {res.status_code}）"


@pytest.mark.asyncio
async def test_create_meeting_records_creator(client, auth_headers, db, test_member):
    """建会必须写 ``created_by`` —— 否则「拖入音频 → 上传录音」会被归属守卫 403 拦下。

    守卫（app/api/v1/meeting_recording.py）：``meeting.created_by != current_user.id → 403``。
    2026-12-06 实测建会端点原先不写这个字段 ⇒ 全自动链路断在第二步。
    """
    from sqlalchemy import select

    from app.models.meeting import Meeting

    res = await client.post("/api/v1/meetings", json={"title": "导入测试"}, headers=auth_headers)
    assert res.status_code == 201, res.text
    mid = res.json()["id"]
    row = (await db.execute(select(Meeting).where(Meeting.id == mid))).scalar_one()
    assert row.created_by == test_member.id


@pytest.mark.asyncio
async def test_reprocess_accepts_imported_scheduled_meeting(client, auth_headers, db, monkeypatch):
    """导入的新会议（scheduled + 有音频）必须能启动处理 —— 否则全自动链路断在第三步。

    走**导入流程自己的** ``/process`` 端点；``/reprocess`` 是恢复动作，只服务 error
    会议，契约不变（见 test_reprocess_still_refuses_scheduled）。Celery 派发用 mock 拦掉。
    """
    from sqlalchemy import select

    from app.models.meeting import Meeting
    from app.services import post_meeting_tasks

    dispatched = []
    monkeypatch.setattr(
        post_meeting_tasks.post_meeting_process, "delay", lambda mid: dispatched.append(mid)
    )

    created = await client.post("/api/v1/meetings", json={"title": "导入测试"}, headers=auth_headers)
    assert created.status_code == 201, created.text
    mid = created.json()["id"]

    # 模拟「上传录音」这一步的结果：audio_url 落库
    m = (await db.execute(select(Meeting).where(Meeting.id == mid))).scalar_one()
    assert m.status == "scheduled"
    m.audio_url = "recordings/import/test.m4a"
    await db.commit()

    res = await client.post(f"/api/v1/meetings/{mid}/process", headers=auth_headers)
    assert res.status_code == 200, res.text
    assert dispatched == [mid]

    await db.refresh(m)
    assert m.status == "processing"


def _fake_storage(monkeypatch, *, duration=12.0):
    """拦掉 MinIO 与 ffprobe：导入端点测试只验守卫与接线。"""
    import app.services.meeting_audio as ma

    async def fake_upload(file_data, filename, content_type, prefix):
        return {"object_name": f"recordings/{filename}"}

    async def fake_apply(db, meeting, object_name, *, fallback_bytes=None, caller=""):
        meeting.audio_url = object_name
        meeting.media_duration_seconds = int(duration)
        return duration

    monkeypatch.setattr(ma.file_service, "upload_file", fake_upload)
    monkeypatch.setattr(ma, "apply_audio_ready", fake_apply)


@pytest.mark.asyncio
async def test_import_audio_accepts_fresh_scheduled_meeting(client, auth_headers, db, test_member, monkeypatch):
    """导入录音：刚创建、还没有录音的会议可以上传（这是正常业务路径）。"""
    _fake_storage(monkeypatch)
    created = await client.post("/api/v1/meetings", json={"title": "导入音频测试"}, headers=auth_headers)
    assert created.status_code == 201, created.text
    mid = created.json()["id"]

    res = await client.post(
        f"/api/v1/meetings/{mid}/import-audio",
        files={"file": ("01_basics.wav", b"RIFF....WAVEfmt ", "audio/wav")},
        headers=auth_headers,
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["audio_url"], "apply_audio_ready 应写入 audio_url"
    assert body["size"] == 16

    from sqlalchemy import select

    from app.models.meeting import Meeting
    m = (await db.execute(select(Meeting).where(Meeting.id == mid))).scalar_one()
    assert m.total_chunks == 1 and m.last_chunk_index == 0


@pytest.mark.asyncio
async def test_import_audio_rejects_other_members_meeting(client, auth_headers, db, monkeypatch):
    _fake_storage(monkeypatch)
    m = await _make_meeting(db, transcript=_entries(("甲", "a", 0.0, 10.0)), audio_url=None,
                            total_chunks=None, last_chunk_index=None)
    m.created_by = 999999
    await db.commit()

    res = await client.post(
        f"/api/v1/meetings/{m.id}/import-audio",
        files={"file": ("x.wav", b"RIFF", "audio/wav")},
        headers=auth_headers,
    )
    assert res.status_code == 403, res.text


@pytest.mark.asyncio
async def test_import_audio_rejects_meeting_that_already_has_audio(client, auth_headers, db, monkeypatch):
    _fake_storage(monkeypatch)
    m = await _make_meeting(db, transcript=_entries(("甲", "a", 0.0, 10.0)))
    m.created_by = 1
    await db.commit()

    res = await client.post(
        f"/api/v1/meetings/{m.id}/import-audio",
        files={"file": ("x.wav", b"RIFF", "audio/wav")},
        headers=auth_headers,
    )
    assert res.status_code == 400, res.text


@pytest.mark.asyncio
async def test_upload_audio_still_refuses_scheduled(client, auth_headers, db, monkeypatch):
    """恢复契约不变：``upload-audio`` 仍拒绝 scheduled（导入走 /import-audio）。"""
    _fake_storage(monkeypatch)
    created = await client.post("/api/v1/meetings", json={"title": "上传契约测试"}, headers=auth_headers)
    assert created.status_code == 201, created.text
    mid = created.json()["id"]

    res = await client.post(
        f"/api/v1/meetings/{mid}/upload-audio",
        files={"file": ("x.wav", b"RIFF", "audio/wav")},
        headers=auth_headers,
    )
    assert res.status_code == 400, res.text


@pytest.mark.asyncio
async def test_reprocess_still_refuses_scheduled(client, auth_headers, db):
    """恢复契约不变：``/reprocess`` 只服务 error 会议，scheduled 一律拒绝。

    2026-12-06 曾为了让导入流程跑通而放宽它（认领含 scheduled + evaluate_recovery
    加分支），被既有测试 ``test_non_error_non_recording_closed[scheduled]`` 拦下 ——
    那道守卫是刻意的（「scheduled / cancelled / None 一律不改数据」）。导入流程改走
    ``/process``，恢复语义保持原样。
    """
    from sqlalchemy import select

    from app.models.meeting import Meeting

    created = await client.post("/api/v1/meetings", json={"title": "恢复契约测试"}, headers=auth_headers)
    assert created.status_code == 201, created.text
    mid = created.json()["id"]
    m = (await db.execute(select(Meeting).where(Meeting.id == mid))).scalar_one()
    m.audio_url = "recordings/import/test.m4a"
    await db.commit()

    res = await client.post(f"/api/v1/meetings/{mid}/reprocess", headers=auth_headers)
    assert res.status_code == 400, res.text


@pytest.mark.asyncio
async def test_delete_meeting_also_removes_derived_rows(client, auth_headers, db):
    """删会议必须连带删派生数据（runs / stages / chunks）—— 否则留下永久孤儿。

    2026-12-09 实测：删掉测试会议 313 后，`meeting_processing_runs(1)` /
    `meeting_processing_stages(7)` / `meeting_chunks(1)` 仍留在库里。原因不是端点漏写，
    而是这些表的外键在生产 data-only 恢复里丢过（类 20.256），DB 级联不可指望。
    """
    from datetime import datetime

    from sqlalchemy import select

    from app.models.meeting_chunk import MeetingChunk
    from app.models.meeting_processing import MeetingProcessingRun, MeetingProcessingStage

    m = await _make_meeting(db, transcript=_entries(("甲", "a", 0.0, 10.0)))
    run = MeetingProcessingRun(meeting_id=m.id, trigger="initial", overall_status="success",
                               started_at=datetime(2026, 12, 9, 10, 0))
    db.add(run)
    await db.flush()
    db.add(MeetingProcessingStage(run_id=run.id, stage="transcribing", attempt=1,
                                  status="success", started_at=datetime(2026, 12, 9, 10, 0)))
    db.add(MeetingChunk(meeting_id=m.id, chunk_index=0, content="x"))
    await db.commit()

    res = await client.delete(f"/api/v1/meetings/{m.id}", headers=auth_headers)
    assert res.status_code == 200, res.text

    assert (await db.execute(select(MeetingProcessingRun).where(
        MeetingProcessingRun.meeting_id == m.id))).scalars().all() == []
    assert (await db.execute(select(MeetingProcessingStage).where(
        MeetingProcessingStage.run_id == run.id))).scalars().all() == []
    assert (await db.execute(select(MeetingChunk).where(
        MeetingChunk.meeting_id == m.id))).scalars().all() == []


@pytest.mark.asyncio
async def test_removed_paste_endpoints_are_gone(client, auth_headers):
    """旧粘贴转录流程的两个端点（零调用方）已删除。"""
    for path in ("/api/v1/meetings/detect-speakers", "/api/v1/meetings/analyze-text"):
        res = await client.post(path, json={"transcript_text": "x"}, headers=auth_headers)
        assert res.status_code in (404, 405), f"{path} 不该还存在（得到 {res.status_code}）"
