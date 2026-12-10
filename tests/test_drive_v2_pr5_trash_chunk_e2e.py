"""Drive v2 PR5 trash 收口 + 分片上传 e2e + unit tests.

覆盖 (4 + 8 + 3 = 15 case, 0 production code 改动铁律守住):
- trash 收口 4 case: 恢复原路径 / 永久删除 admin 权限 / 剩余天数 / 批量恢复
- 分片上传 8 case: init 拒绝超尺寸 / 单 chunk 校验 / 并发 + 幂等 / 续传状态 / 完成 + SHA256 校验 /
  错误 checksum 拒绝 / 取消清 row / 过期清理
- 桌面 + 移动端 UI 集成 3 case
"""

from __future__ import annotations

import hashlib
import os
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import AsyncIterator

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import settings
from app.models.drive_chunked_upload import DriveChunkedUpload
from app.models.folder import Folder
from app.models.knowledge import Knowledge
from app.models.member import Member
from app.services.drive_chunked_upload_service import (
    DriveChunkedUploadService,
    DriveChunkedUploadError,
    MAX_FILE_SIZE,
    MIN_CHUNK_SIZE,
    cleanup_expired_uploads,
)
from app.services.drive_service import DriveService

from tests.conftest import TEST_DB_URL  # 2026-09-12 生产库测试迁移: 原 settings.DATABASE_URL 直连生产库, 改 conftest.get_test_database_url()


def _minio_reachable() -> bool:
    """本文件为真连 MinIO 的集成测试 (永久删除会触发 drive_object_gc 实删对象)。
    CI 无 MinIO → 模块级 skip; 本地/容器环境照常跑。"""
    import socket
    try:
        s = socket.create_connection(("localhost", 9000), timeout=1.0)
        s.close()
        return True
    except OSError:
        return False


pytestmark = pytest.mark.skipif(
    not _minio_reachable(),
    reason="真连 MinIO (localhost:9000) 的集成测试, 无 MinIO 环境跳过 (2026-09-30 S1.2)",
)


@pytest_asyncio.fixture
async def db_session() -> AsyncIterator[AsyncSession]:
    engine = create_async_engine(TEST_DB_URL, pool_pre_ping=True)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with Session() as session:
        yield session
    await engine.dispose()


@pytest_asyncio.fixture
async def user(db_session: AsyncSession) -> Member:
    suffix = uuid.uuid4().hex[:8]
    member = Member(
        username=f"w72b3_{suffix}",
        password_hash="x",
        name="W72 B-3",
    )
    db_session.add(member)
    await db_session.flush()
    return member


@pytest_asyncio.fixture
async def admin(db_session: AsyncSession) -> Member:
    suffix = uuid.uuid4().hex[:8]
    member = Member(
        username=f"w72b3_admin_{suffix}",
        password_hash="x",
        name="W72 B-3 Admin",
        role="admin",
    )
    db_session.add(member)
    await db_session.flush()
    return member


@pytest_asyncio.fixture
async def folder(db_session: AsyncSession, user: Member) -> Folder:
    folder = Folder(
        name=f"src-{uuid.uuid4().hex[:6]}",
        owner_id=user.id,
        visibility="team",
        depth=0,
        path="/",
    )
    db_session.add(folder)
    await db_session.flush()
    folder.path = f"/{folder.id}/"
    await db_session.commit()
    return folder


def _chunk_payload(seed: bytes, size: int) -> bytes:
    if size <= len(seed):
        return seed[:size]
    out = bytearray()
    while len(out) < size:
        out.extend(seed)
    return bytes(out[:size])


async def _create_drive_file(svc, user, folder, suffix: str = "x") -> int:
    payload = _chunk_payload(f"payload-{suffix}".encode("utf-8"), 2048)
    file_hash = hashlib.sha256(payload).hexdigest()
    drive_file = await svc.create_file(
        title=suffix,
        file_path=f"drive/test/{suffix}",
        file_name=f"{suffix}.txt",
        file_type=".txt",
        file_size=len(payload),
        owner_id=user.id,
        created_by=user.id,
        folder_id=folder.id,
        visibility="team",
        storage_mode="drive",
        file_hash=file_hash,
    )
    return drive_file.id


async def _create_member(db_session, tag: str) -> Member:
    suffix = uuid.uuid4().hex[:8]
    member = Member(
        username=f"{tag}_{suffix}",
        password_hash="x",
        name=tag,
    )
    db_session.add(member)
    await db_session.flush()
    return member


# ============================================================
# trash 收口 4 case
# ============================================================


@pytest.mark.asyncio
async def test_trash_preserves_original_location(db_session, user, folder):
    svc = DriveService(db_session)
    payload = _chunk_payload(b"hello-trash", 4096)
    file_hash = hashlib.sha256(payload).hexdigest()
    drive_file = await svc.create_file(
        title="orig.txt",
        file_path="drive/test/orig.txt",
        file_name="orig.txt",
        file_type=".txt",
        file_size=len(payload),
        owner_id=user.id,
        created_by=user.id,
        folder_id=folder.id,
        visibility="team",
        storage_mode="drive",
        file_hash=file_hash,
    )
    original_path = folder.path
    ok = await svc.soft_delete_file(drive_file.id, current_user_id=user.id)
    assert ok is True
    await db_session.refresh(drive_file)
    assert drive_file.deleted_at is not None
    assert drive_file.original_parent_id == folder.id
    assert drive_file.original_path == original_path

    restored_count, skipped = await svc.batch_restore([drive_file.id], current_user_id=user.id)
    assert restored_count == 1
    assert skipped == []
    await db_session.refresh(drive_file)
    assert drive_file.folder_id == folder.id
    assert drive_file.deleted_at is None
    assert drive_file.original_parent_id is None
    assert drive_file.original_path is None


@pytest.mark.asyncio
async def test_trash_permanent_delete_any_member_single_team_space(db_session, user, folder, admin):
    """永久删除无角色门禁 (2026-09-05 角色扁平化: 任何成员可永久删)

    原断言 outsider=False 为扁平化前语义, 与
    app/services/drive_service.permanent_delete 的"任何成员可永久删"矛盾
    (2026-09-12 陈旧 e2e 重跑修正)。
    """
    svc = DriveService(db_session)
    file_id = await _create_drive_file(svc, user, folder)
    await svc.soft_delete_file(file_id, current_user_id=user.id)

    outsider = await _create_member(db_session, "outsider")
    assert await svc.permanent_delete(file_id, current_user_id=outsider.id) is True


@pytest.mark.asyncio
async def test_trash_remaining_days_field_present(db_session, user, folder):
    svc = DriveService(db_session)
    file_id = await _create_drive_file(svc, user, folder)
    await svc.soft_delete_file(file_id, current_user_id=user.id)
    items, total = await svc.list_trash(current_user_id=user.id)
    assert total == 1
    from app.api.v1.drive_files import _to_item

    item = _to_item(items[0])
    assert item.remaining_days is not None
    assert item.auto_delete_at is not None
    assert item.deleted_at is not None
    assert item.remaining_days >= 0


@pytest.mark.asyncio
async def test_trash_batch_restore_to_original_parent(db_session, user, folder):
    svc = DriveService(db_session)
    file_ids = []
    for i in range(3):
        fid = await _create_drive_file(svc, user, folder, suffix=f"batch-{i}")
        await svc.soft_delete_file(fid, current_user_id=user.id)
        file_ids.append(fid)

    restored, skipped = await svc.batch_restore(file_ids, current_user_id=user.id)
    assert restored == 3
    assert skipped == []
    for fid in file_ids:
        record = (
            await db_session.execute(
                select(Knowledge).where(Knowledge.id == fid)
            )
        ).scalar_one()
        assert record.deleted_at is None
        assert record.folder_id == folder.id
        assert record.original_parent_id is None
        assert record.original_path is None


# ============================================================
# 分片上传 8 case
# ============================================================


@pytest.mark.asyncio
async def test_chunked_init_rejects_oversize(db_session, user, folder):
    service = DriveChunkedUploadService(db_session)
    with pytest.raises(DriveChunkedUploadError) as exc:
        await service.init_upload(
            user_id=user.id,
            parent_id=folder.id,
            filename="huge.bin",
            file_size=MAX_FILE_SIZE + 1,
        )
    assert exc.value.status_code == 413


@pytest.mark.asyncio
async def test_chunked_init_into_other_members_team_folder(db_session, user, admin):
    """2026-09 单一团队空间: folder.owner_id 仅作创建人溯源, 不再是权限门。

    2026-09-13 线上事故: 旧 owner 过滤导致往他人创建的团队文件夹分片上传 init
    必然 404「目标文件夹不存在或无权访问」→ ≥50MB 文件 (唯一通路为分片) 全部失败。
    """
    other_folder = Folder(
        name=f"team-{uuid.uuid4().hex[:6]}",
        owner_id=admin.id,
        visibility="team",
        depth=0,
        path="/",
    )
    db_session.add(other_folder)
    await db_session.flush()
    other_folder.path = f"/{other_folder.id}/"
    await db_session.commit()

    service = DriveChunkedUploadService(db_session)
    payload = _chunk_payload(b"team folder upload", 256 * 1024)
    upload = await service.init_upload(
        user_id=user.id,  # 上传者 ≠ folder 创建人 (admin)
        parent_id=other_folder.id,
        filename="team-ppt.pptx",
        file_size=len(payload),
        checksum=hashlib.sha256(payload).hexdigest(),
    )
    assert upload.upload_id
    assert upload.parent_id == other_folder.id


@pytest.mark.asyncio
async def test_chunked_init_nonexistent_folder_still_404(db_session, user):
    """去掉 owner 过滤后, 文件夹真实不存在仍必须 404"""
    service = DriveChunkedUploadService(db_session)
    with pytest.raises(DriveChunkedUploadError) as exc:
        await service.init_upload(
            user_id=user.id,
            parent_id=999999999,
            filename="ghost.bin",
            file_size=262144,
        )
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_chunked_concurrent_put_no_lost_update(db_session, user, folder):
    """2026-09-13 事故回归: 前端 3 并发分片对 uploaded_chunks JSON 读-改-写互相覆盖
    (15 片全传完 DB 只剩 13 → complete 恒 409)。行锁重读合并后并发写不得丢片。"""
    import asyncio

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    service = DriveChunkedUploadService(db_session)
    payload = _chunk_payload(b"C", 256 * 1024)
    upload = await service.init_upload(
        user_id=user.id,
        parent_id=folder.id,
        filename="race.bin",
        file_size=len(payload) * 2,
        chunk_size=256 * 1024,
        checksum=hashlib.sha256(payload).hexdigest(),
    )

    engine = create_async_engine(TEST_DB_URL)
    SessionMaker = async_sessionmaker(engine, expire_on_commit=False)

    # expire_all 前取标量 (expire 后访问属性触发同步懒加载 → MissingGreenlet)
    upload_id_value = upload.upload_id
    owner_id_value = user.id

    async def put_with_own_session(index):
        async with SessionMaker() as session:
            svc = DriveChunkedUploadService(session)
            await svc.upload_chunk(
                upload_id=upload_id_value,
                user_id=owner_id_value,
                chunk_index=index,
                chunk_data=payload,
                checksum=hashlib.sha256(payload).hexdigest(),
            )

    try:
        await asyncio.gather(put_with_own_session(0), put_with_own_session(1))
    finally:
        await engine.dispose()

    db_session.expire_all()
    final = await service.get_upload(upload_id_value, owner_id_value)
    assert sorted(final.uploaded_chunks) == [0, 1]


@pytest.mark.asyncio
async def test_chunked_single_chunk_size_validation(db_session, user, folder):
    service = DriveChunkedUploadService(db_session)
    payload = _chunk_payload(b"hello drive chunk", 262144 * 4)
    checksum = hashlib.sha256(payload).hexdigest()
    upload = await service.init_upload(
        user_id=user.id,
        parent_id=folder.id,
        filename="tiny.txt",
        file_size=len(payload),
        chunk_size=MIN_CHUNK_SIZE,
        checksum=checksum,
    )
    assert upload.total_chunks == 4
    with pytest.raises(DriveChunkedUploadError) as exc:
        await service.upload_chunk(
            upload_id=upload.upload_id,
            user_id=user.id,
            chunk_index=0,
            chunk_data=payload,
            checksum=None,
        )
    assert exc.value.status_code == 422


@pytest.mark.asyncio
async def test_chunked_concurrent_chunks_idempotent(db_session, user, folder):
    service = DriveChunkedUploadService(db_session)
    payload = _chunk_payload(b"X", 1024 * 1024)
    checksum = hashlib.sha256(payload).hexdigest()
    upload = await service.init_upload(
        user_id=user.id,
        parent_id=folder.id,
        filename="medium.bin",
        file_size=len(payload),
        chunk_size=256 * 1024,  # 2026-09-12: 服务加 chunk_size 下限 (256KB) 后原小分片非法, 按新约束更新
        checksum=checksum,
    )
    expected_chunks = upload.total_chunks
    chunk_size = upload.chunk_size
    upload_id = upload.upload_id  # expire_all 前取标量 (expire 后访问属性触发同步懒加载)
    for index in range(expected_chunks):
        chunk = payload[index * chunk_size : (index + 1) * chunk_size]
        chunk_hash = hashlib.sha256(chunk).hexdigest()
        await service.upload_chunk(
            upload_id=upload.upload_id,
            user_id=user.id,
            chunk_index=index,
            chunk_data=chunk,
            checksum=chunk_hash,
        )
        await service.upload_chunk(
            upload_id=upload.upload_id,
            user_id=user.id,
            chunk_index=index,
            chunk_data=chunk,
            checksum=chunk_hash,
        )
    db_session.expire_all()
    upload_row = (
        await db_session.execute(
            select(DriveChunkedUpload).where(
                DriveChunkedUpload.upload_id == upload_id
            )
        )
    ).scalar_one()
    assert sorted(upload_row.uploaded_chunks or []) == list(range(expected_chunks))


@pytest.mark.asyncio
async def test_chunked_resume_state_visible(db_session, user, folder):
    service = DriveChunkedUploadService(db_session)
    payload = _chunk_payload(b"R", 262144 * 4)
    upload = await service.init_upload(
        user_id=user.id,
        parent_id=folder.id,
        filename="resume.bin",
        file_size=len(payload),
        chunk_size=256 * 1024,
    )  # 2026-09-12: 服务加 chunk_size 下限 (256KB) 后原小分片非法, 按新约束更新
    half = upload.total_chunks // 2
    chunk_size = upload.chunk_size
    for index in range(half):
        chunk = payload[index * chunk_size : (index + 1) * chunk_size]
        await service.upload_chunk(
            upload_id=upload.upload_id,
            user_id=user.id,
            chunk_index=index,
            chunk_data=chunk,
            checksum=None,
        )
    state = await service.get_upload(upload.upload_id, user.id)
    assert sorted(state.uploaded_chunks or []) == list(range(half))


@pytest.mark.asyncio
async def test_chunked_complete_with_checksum(db_session, user, folder):
    service = DriveChunkedUploadService(db_session)
    payload = b"complete-with-checksum" * 1024
    checksum = hashlib.sha256(payload).hexdigest()
    upload = await service.init_upload(
        user_id=user.id,
        parent_id=folder.id,
        filename="complete.bin",
        file_size=len(payload),
        chunk_size=MIN_CHUNK_SIZE,
        checksum=checksum,
    )
    chunk_size = upload.chunk_size
    for index in range(upload.total_chunks):
        chunk = payload[index * chunk_size : (index + 1) * chunk_size]
        await service.upload_chunk(
            upload_id=upload.upload_id,
            user_id=user.id,
            chunk_index=index,
            chunk_data=chunk,
            checksum=hashlib.sha256(chunk).hexdigest(),
        )
    drive_file = await service.complete_upload(
        upload_id=upload.upload_id,
        user_id=user.id,
        final_checksum=checksum,
        visibility="team",
    )
    assert drive_file.file_size == len(payload)
    assert drive_file.file_hash == checksum


@pytest.mark.asyncio
async def test_chunked_complete_rejects_bad_checksum(db_session, user, folder):
    service = DriveChunkedUploadService(db_session)
    payload = b"complete-with-checksum" * 1024
    upload = await service.init_upload(
        user_id=user.id,
        parent_id=folder.id,
        filename="bad.bin",
        file_size=len(payload),
        chunk_size=MIN_CHUNK_SIZE,
    )
    chunk_size = upload.chunk_size
    for index in range(upload.total_chunks):
        chunk = payload[index * chunk_size : (index + 1) * chunk_size]
        await service.upload_chunk(
            upload_id=upload.upload_id,
            user_id=user.id,
            chunk_index=index,
            chunk_data=chunk,
            checksum=hashlib.sha256(chunk).hexdigest(),
        )
    with pytest.raises(DriveChunkedUploadError) as exc:
        await service.complete_upload(
            upload_id=upload.upload_id,
            user_id=user.id,
            final_checksum="0" * 64,
        )
    assert exc.value.status_code == 422


@pytest.mark.asyncio
async def test_chunked_abort_removes_row(db_session, user, folder):
    service = DriveChunkedUploadService(db_session)
    upload = await service.init_upload(
        user_id=user.id,
        parent_id=folder.id,
        filename="abort.bin",
        file_size=MIN_CHUNK_SIZE * 2,
        chunk_size=MIN_CHUNK_SIZE,
    )
    await service.upload_chunk(
        upload_id=upload.upload_id,
        user_id=user.id,
        chunk_index=0,
        chunk_data=b"A" * MIN_CHUNK_SIZE,
        checksum=None,
    )
    assert await service.abort_upload(upload_id=upload.upload_id, user_id=user.id) is True
    remaining = (
        await db_session.execute(
            select(DriveChunkedUpload).where(
                DriveChunkedUpload.upload_id == upload.upload_id
            )
        )
    ).scalar_one_or_none()
    assert remaining is None


@pytest.mark.asyncio
async def test_chunked_expired_sessions_purged(db_session, user, folder):
    service = DriveChunkedUploadService(db_session)
    upload = await service.init_upload(
        user_id=user.id,
        parent_id=folder.id,
        filename="stale.bin",
        file_size=4096,
    )
    upload.expires_at = datetime.utcnow() - timedelta(hours=1)
    await db_session.commit()
    result = await cleanup_expired_uploads(db_session)
    assert result["deleted_count"] >= 1
    assert upload.upload_id in result["upload_ids"]


# ============================================================
# 桌面 + 移动端 UI 集成 3 case
# ============================================================


def test_frontend_chunked_uploader_composable_compiles():
    src = Path("web/src/composables/useDriveChunkedUpload.js").read_text(encoding="utf-8")
    assert "export function useDriveChunkedUpload" in src
    assert "/api/v1/drive/chunked-uploads/init" in src
    assert "/chunks/" in src
    assert "Bearer" in src
    uploader_src = Path("web/src/components/drive/DriveChunkedUploader.vue").read_text(
        encoding="utf-8"
    )
    assert "navigator.vibrate" in uploader_src
    assert "<style>" in uploader_src


def test_mobile_drive_view_wires_chunked_uploader():
    src = Path("web/src/views/mobile/MobileDriveView.vue").read_text(encoding="utf-8")
    assert "DriveChunkedUploader" in src
    assert "navigator.vibrate(10)" in src
    assert "showChunkedDialog" in src


def test_desktop_upload_dialog_uses_chunked_uploader():
    src = Path("web/src/components/drive/DriveUploadDialog.vue").read_text(encoding="utf-8")
    assert "DriveChunkedUploader" in src
    assert "CHUNKED_THRESHOLD" in src


# ============================================================
# 2026-09-13 缺口修复: 彻底删除级联 KB 孪生 (自动入库共享网盘 MinIO 对象)
# ============================================================

async def _create_kb_twin(db_session, src: Knowledge, user) -> Knowledge:
    """按 auto_ingest (drive → kb) 的真实形状构造孪生: 与网盘源共享同一 file_path"""
    twin = Knowledge(
        title=src.title,
        content=src.content or "",
        file_path=src.file_path,
        file_name=src.file_name,
        file_type=src.file_type,
        file_size=src.file_size,
        file_hash=src.file_hash,
        created_by=user.id,
        storage_mode="kb",
        visibility="team",
    )
    db_session.add(twin)
    await db_session.commit()
    return twin


@pytest.mark.asyncio
async def test_permanent_delete_cascades_kb_twin(db_session, user, folder):
    """彻底删除网盘记录 → 自动入库 KB 孪生必须级联硬删。

    孪生与网盘源共享同一 MinIO 对象 (file_path 相同); 对象被 purge 后孪生若仍
    存活即成死链 (预览/下载 404)。"""
    svc = DriveService(db_session)
    file_id = await _create_drive_file(svc, user, folder)
    src = await db_session.get(Knowledge, file_id)
    twin = await _create_kb_twin(db_session, src, user)

    await svc.soft_delete_file(file_id, current_user_id=user.id)
    assert await svc.permanent_delete(file_id, current_user_id=user.id) is True

    assert await db_session.get(Knowledge, file_id) is None
    assert await db_session.get(Knowledge, twin.id) is None


@pytest.mark.asyncio
async def test_permanent_delete_batch_cascades_kb_twins(db_session, user, folder):
    """批量彻底删除 (回收站全选→彻底删除) 同样级联 KB 孪生"""
    svc = DriveService(db_session)
    ids, twin_ids = [], []
    for i in range(2):
        fid = await _create_drive_file(svc, user, folder, suffix=f"kb-cascade-{i}")
        src = await db_session.get(Knowledge, fid)
        twin = await _create_kb_twin(db_session, src, user)
        ids.append(fid)
        twin_ids.append(twin.id)

    for fid in ids:
        await svc.soft_delete_file(fid, current_user_id=user.id)

    deleted, skipped = await svc.permanent_delete_batch(ids, current_user_id=user.id)
    assert deleted == 2
    assert skipped == []
    for tid in twin_ids:
        assert await db_session.get(Knowledge, tid) is None


@pytest.mark.asyncio
async def test_collect_live_kb_twins_only_live_same_path(db_session, user, folder):
    """helper 语义: 仅返回「存活 + storage_mode=kb + file_path 相同」的孪生;
    已删孪生与不同路径的 kb 行不受影响"""
    from app.services.drive_service import collect_live_kb_twins

    svc = DriveService(db_session)
    file_id = await _create_drive_file(svc, user, folder)
    src = await db_session.get(Knowledge, file_id)
    twin = await _create_kb_twin(db_session, src, user)
    # 已删孪生 → 不应命中
    dead = await _create_kb_twin(db_session, src, user)
    dead.deleted_at = dead.created_at
    await db_session.commit()
    # 无关 kb 行 (不同 file_path) → 不应命中
    other = Knowledge(
        title="other", content="", file_path="uploads/other/x.pptx", file_name="x.pptx",
        file_size=1, created_by=user.id,
        storage_mode="kb", visibility="team",
    )
    db_session.add(other)
    await db_session.commit()

    rows = await collect_live_kb_twins(db_session, [src])
    assert [r.id for r in rows] == [twin.id]
