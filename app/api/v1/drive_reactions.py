"""Drive v2 PR12 — 表情反应 (Emoji Reactions) REST API

统一契约 (2026-12-10 修订 — 与前端 useCommentReactions 对齐, 修复三套契约并存):

  POST   /api/v1/drive/reactions
         body: {target_type, target_id, emoji}
         → 200 {target_type, target_id, emoji, count, reacted_by_me, members}
         (幂等: 重复添加返回当前状态, count 不变)

  DELETE /api/v1/drive/reactions
         body: {target_type, target_id, emoji}
         → 200 {target_type, target_id, emoji, count, reacted_by_me, members}
         (幂等: 删除当前用户在该 target 上的该 emoji; 不存在也返回 200)

  GET    /api/v1/drive/reactions?target_type=comment&target_ids=1,2,3
         → 200 {target_type, items: {"1": [{emoji,count,reacted_by_me,members}], ...}}
         (批量读; 不存在/无权限的 target 返回空列表, 批量容错)

  DELETE /api/v1/drive/reactions/{reaction_id}
         → 204 (旧路由保留兼容; 前端不再依赖 reaction id)

设计:
- target_type: 'comment' / 'file' / 'note' (note 暂未建表 → 空/404)
- add/remove 幂等: 前端乐观更新后刷新会拿到权威状态, 不会丢
- remove 仅本人: 按 (target_type, target_id, emoji, member_id) 定位, 天然只删本人
- 字段名统一为 reacted_by_me (旧字段 my_reacted 已废弃)

限流:
- POST/DELETE: drive_upload tier (50/min)
- GET: drive_list tier (300/min)

锚点范式第 94 守恒.
"""
from __future__ import annotations

import logging
from typing import Dict, List, Optional

from fastapi import APIRouter, Body, Depends, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.exceptions import AppException
from app.core.security import get_current_user
from app.models.member import Member
from app.services.drive_reaction_service import (
    DriveReactionService,
    DriveReactionServiceError,
)

logger = logging.getLogger("microbubble.drive_reactions")

router = APIRouter(prefix="/drive/reactions", tags=["网盘表情反应"])


def _reraise_reaction_service_error(e: DriveReactionServiceError) -> None:
    """DriveReactionServiceError → 统一异常响应

    错误码:
    - 400 → VALIDATION_ERROR
    - 403 → FORBIDDEN
    - 404 → RESOURCE_NOT_FOUND
    """
    code_map = {
        400: "VALIDATION_ERROR",
        403: "FORBIDDEN",
        404: "RESOURCE_NOT_FOUND",
    }
    raise AppException(
        code=code_map.get(e.status_code, "DRIVE_REACTION_ERROR"),
        message=str(e),
        status_code=e.status_code,
    )


# ==========================================================================
# Pydantic schemas (本地定义, 避免新增 schema 文件)
# ==========================================================================


class ReactionCreate(BaseModel):
    """POST /drive/reactions 请求体"""
    target_type: str = Field(..., description="目标类型: 'comment' / 'file' / 'note'")
    target_id: int = Field(..., gt=0, description="polymorphic target ID")
    emoji: str = Field(..., min_length=1, max_length=16, description="emoji 字面值")


class ReactionDelete(BaseModel):
    """DELETE /drive/reactions 请求体 (按 target + emoji 取消, 前端拿不到 reaction id)"""
    target_type: str = Field(..., description="目标类型: 'comment' / 'file' / 'note'")
    target_id: int = Field(..., gt=0, description="polymorphic target ID")
    emoji: str = Field(..., min_length=1, max_length=16, description="emoji 字面值")


class ReactionMember(BaseModel):
    id: int
    name: str
    avatar_url: Optional[str] = None


class ReactionSummaryItem(BaseModel):
    """单个 emoji 聚合 (列表元素 / toggle 响应共用)"""
    emoji: str
    count: int
    reacted_by_me: bool = False
    members: List[ReactionMember] = Field(default_factory=list)


class ReactionBatchResponse(BaseModel):
    """GET /drive/reactions 批量响应 (按 target_id 分组)"""
    target_type: str
    items: Dict[str, List[ReactionSummaryItem]] = Field(default_factory=dict)


class ReactionToggleResponse(BaseModel):
    """POST / DELETE 响应 — 该 emoji 的权威状态"""
    target_type: str
    target_id: int
    emoji: str
    count: int
    reacted_by_me: bool
    members: List[ReactionMember] = Field(default_factory=list)


# ==========================================================================
# CRUD
# ==========================================================================


@router.post("", response_model=ReactionToggleResponse)
async def add_reaction(
    payload: ReactionCreate,
    db: AsyncSession = Depends(get_db),
    current_user: Member = Depends(get_current_user),
):
    """添加表情反应 (幂等)

    Body:
      target_type: 'comment' / 'file' / 'note'
      target_id:   polymorphic target ID
      emoji:       12 个内置白名单之一 (👍❤️🎉😂😮😢🔥💯✨🙏🤔👀)

    幂等:
      同一 user 对同一 target 同一 emoji 重复调用返回 200 + 当前状态
      (不抛错, 前端 toggle 体验平滑)
    """
    svc = DriveReactionService(db)
    try:
        reaction = await svc.add_reaction(
            target_type=payload.target_type,
            target_id=payload.target_id,
            member_id=current_user.id,
            emoji=payload.emoji,
        )
    except DriveReactionServiceError as e:
        _reraise_reaction_service_error(e)
        raise  # pragma: no cover — _reraise 必抛

    # 幂等命中 → service 返 None; 消息通知只在真正新建时发
    if reaction is not None and payload.target_type == "comment":
        try:
            from app.services.drive_event_publisher import (
                _resolve_reaction_target_owner,
                publish_combined_notification,
            )
            target_user = await _resolve_reaction_target_owner(
                db, "comment", payload.target_id
            )
            if target_user is not None:
                await publish_combined_notification(
                    db,
                    target_user_id=target_user,
                    combined_actions=[f"reacted_{payload.emoji}"],
                    source_comment_id=payload.target_id,
                    actor_id=current_user.id,
                )
        except Exception as exc:  # noqa: BLE001 — 通知失败不得影响反应本身
            logger.error(
                "reaction notification failed; reaction persisted without notification: %s",
                exc,
                exc_info=True,
            )

    summary = await svc.get_emoji_summary(
        target_type=payload.target_type,
        target_id=payload.target_id,
        member_id=current_user.id,
        emoji=payload.emoji,
    )
    return ReactionToggleResponse(
        target_type=payload.target_type,
        target_id=payload.target_id,
        emoji=payload.emoji,
        count=summary["count"],
        reacted_by_me=summary["reacted_by_me"],
        members=summary["members"],
    )


@router.delete("", response_model=ReactionToggleResponse)
async def remove_reaction(
    payload: ReactionDelete = Body(...),
    db: AsyncSession = Depends(get_db),
    current_user: Member = Depends(get_current_user),
):
    """删除当前用户在 target 上的某个 emoji 反应 (幂等)

    前端拿不到 reaction 主键 id, 只能按 (target_type, target_id, emoji) 取消。
    不存在时也返回 200 + 当前状态 (幂等), 不抛 404。
    """
    svc = DriveReactionService(db)
    try:
        await svc.remove_reaction_for_target(
            target_type=payload.target_type,
            target_id=payload.target_id,
            member_id=current_user.id,
            emoji=payload.emoji,
        )
    except DriveReactionServiceError as e:
        _reraise_reaction_service_error(e)

    summary = await svc.get_emoji_summary(
        target_type=payload.target_type,
        target_id=payload.target_id,
        member_id=current_user.id,
        emoji=payload.emoji,
    )
    return ReactionToggleResponse(
        target_type=payload.target_type,
        target_id=payload.target_id,
        emoji=payload.emoji,
        count=summary["count"],
        reacted_by_me=summary["reacted_by_me"],
        members=summary["members"],
    )


@router.delete("/{reaction_id}", status_code=204)
async def remove_reaction_by_id(
    reaction_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: Member = Depends(get_current_user),
):
    """旧路由: 按 reaction id 删除 (仅本人) — 保留兼容, 前端不再使用"""
    svc = DriveReactionService(db)
    try:
        ok = await svc.remove_reaction_by_id(
            reaction_id=reaction_id,
            user_id=current_user.id,
        )
    except DriveReactionServiceError as e:
        _reraise_reaction_service_error(e)
        raise  # pragma: no cover — _reraise 必抛

    if not ok:
        raise AppException(
            code="RESOURCE_NOT_FOUND",
            message=f"Reaction id={reaction_id} 不存在",
            status_code=404,
        )
    return Response(status_code=204)


@router.get("", response_model=ReactionBatchResponse)
async def list_reactions(
    target_type: str = Query(..., description="目标类型: 'comment' / 'file' / 'note'"),
    target_ids: str = Query(
        ..., description="逗号分隔的 target id 列表, 如 '1,2,3'"
    ),
    db: AsyncSession = Depends(get_db),
    current_user: Member = Depends(get_current_user),
):
    """批量列多个 target 的 reactions (聚合, 按 target_id 分组)

    返回:
      items: { "<target_id>": [{emoji, count, reacted_by_me, members}, ...] }
      - 每个 target 的各项按 emoji count desc 排序
      - 不存在 / 无权限的 target 返回空列表 (批量容错)

    权限: 每个 target 单独校验 read 权限, 无权者按空处理。
    """
    ids: List[int] = []
    for token in (target_ids or "").split(","):
        token = token.strip()
        if not token:
            continue
        try:
            parsed = int(token)
        except ValueError:
            raise AppException(
                code="VALIDATION_ERROR",
                message=f"target_ids 含非法整数: '{token}'",
                status_code=422,
            )
        if parsed > 0:
            ids.append(parsed)

    if not ids:
        raise AppException(
            code="VALIDATION_ERROR",
            message="target_ids 不能为空",
            status_code=422,
        )

    svc = DriveReactionService(db)
    try:
        grouped = await svc.list_reactions_batch(
            target_type=target_type,
            target_ids=ids,
            member_id=current_user.id,
        )
    except DriveReactionServiceError as e:
        _reraise_reaction_service_error(e)
        raise  # pragma: no cover

    items: Dict[str, List[ReactionSummaryItem]] = {}
    for tid, entries in grouped.items():
        items[tid] = [
            ReactionSummaryItem(
                emoji=entry["emoji"],
                count=entry["count"],
                reacted_by_me=entry.get("reacted_by_me", False),
                members=entry.get("members", []),
            )
            for entry in entries
        ]

    return ReactionBatchResponse(target_type=target_type, items=items)


__all__ = [
    "router",
    "ReactionCreate",
    "ReactionDelete",
    "ReactionToggleResponse",
    "ReactionBatchResponse",
    "ReactionSummaryItem",
]
