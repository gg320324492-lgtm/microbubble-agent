"""Drive v2 PR10 — 协同编辑 API 端点 (2026-07-24, W68 第 7 批 B-1)

1 类端点:
WS   /api/v1/drive/files/{file_id}/collab?token=<jwt>
   - Yjs 同步协议: init → op 双向 → 广播 (Redis pub/sub 扇出)
鉴权 (CLAUDE.md chat-history 铁律 8 越权防护):
- WS: JWT token 走 query string (WS 协议 Header 复杂), decode → user_id
- 权限: DrivePermissionService.check_file_owner_or_folder_admin (W68 第 4 批复用)
  - 读/写 (WS 连入 / op): check_file_owner_or_folder_admin

跨 event loop 安全 (方案 C 铁律 1):
- redis client 由 WS handler 内 get_redis() 按当前 loop 创建, 不在模块顶部创建全局

Redis pub/sub 房间 (设计 doc §2.1):
- 每个 file_id 一个频道 drive:collab:room:{file_id}
- 客户端 A 发 op → apply_remote_op 落库 → publish_op_to_room 广播
- 客户端 B/C subscribe_to_room 收到 → 转发到各自 WS (跳过自己 origin)

参考:
- app/api/v1/ws_notifications.py (WS 鉴权 + 心跳模式)
- app/services/drive_collab_service.py
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
from typing import Optional

from fastapi import (
    APIRouter,
    Depends,
    Query,
    WebSocket,
    WebSocketDisconnect,
)

from app.core.database import get_db
from app.core.redis import get_redis
from app.core.security import decode_token
from app.services.drive_collab_service import (
    DriveCollabService,
    InvalidOpError,
)
from app.services.drive_permission_service import DrivePermissionService

logger = logging.getLogger("microbubble.drive_collab_api")

router = APIRouter(tags=["网盘协同编辑"])


# ============================================================
# 1. WebSocket 协同编辑端点
# ============================================================
@router.websocket("/drive/files/{file_id}/collab")
async def ws_collab(
    websocket: WebSocket,
    file_id: int,
    token: Optional[str] = Query(None),
):
    """WebSocket /api/v1/drive/files/{file_id}/collab?token=<jwt>

    Yjs 同步协议 (JSON 消息, op 走 base64):
    - client → server:
        {"type": "op", "payload": "<base64>", "client_id": <uint32>}
        {"type": "ping"}
    - server → client:
        {"type": "init", "state": "<base64>", "version": 0}    (连接时首发)
        {"type": "op", "payload": "<base64>", "origin": <client_id>}  (其他客户端 op)
        {"type": "pong"}
        {"type": "error", "code": "...", "message": "..."}

    鉴权 (在 accept 前):
    - 无 token → close 4401
    - token 无效 → close 4401
    - 无文件权限 → close 4403
    """
    # 1) JWT 鉴权 (accept 前)
    if not token:
        await websocket.close(code=4401, reason="missing token")
        return
    try:
        payload = decode_token(token)
        if payload.get("type") != "access":
            await websocket.close(code=4401, reason="invalid token type")
            return
        user_id = int(payload.get("sub"))
    except Exception as e:
        logger.warning("[collab-ws] token 解析失败: %s", e)
        await websocket.close(code=4401, reason="invalid token")
        return

    # 2) 文件权限 (复用 W68 第 4 批 DrivePermissionService)
    #    需要独立 db session (WS 生命周期长, 不能用 Depends(get_db) 的请求级 session)
    from app.core.database import async_session

    async with async_session() as perm_db:
        perm_svc = DrivePermissionService(perm_db)
        allowed = await perm_svc.check_file_owner_or_folder_admin(user_id, file_id)
    if not allowed:
        await websocket.close(code=4403, reason="permission denied")
        return

    # 3) accept + 初始 sync
    await websocket.accept()

    # 按当前 WS loop 创建 redis (方案 C 铁律 1: 不用模块顶部全局 client)
    redis = await get_redis()

    # init: 发送当前全量 snapshot
    try:
        async with async_session() as db:
            snapshot = await DriveCollabService.get_snapshot(db, file_id)
        await websocket.send_text(json.dumps({
            "type": "init",
            "state": base64.b64encode(snapshot).decode("ascii"),
            "version": 0,
        }))
    except Exception as e:
        logger.error("[collab-ws] init 失败 file_id=%d: %s", file_id, e, exc_info=True)
        await websocket.close(code=1011, reason="init failed")
        return

    # 4) 后台订阅 Redis 房间, 把其他客户端的 op 转发给本连接
    my_client_id_holder = {"cid": None}  # 记录本连接的 client_id, 跳过自己的 op 回声

    async def _fanout_task():
        try:
            async for origin_cid, op_bytes in DriveCollabService.subscribe_to_room(redis, file_id):
                if my_client_id_holder["cid"] is not None and origin_cid == my_client_id_holder["cid"]:
                    continue  # 跳过自己发的 op (已在本地 apply)
                try:
                    await websocket.send_text(json.dumps({
                        "type": "op",
                        "payload": base64.b64encode(op_bytes).decode("ascii"),
                        "origin": origin_cid,
                    }))
                except Exception:
                    break
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.debug("[collab-ws] fanout 结束 file_id=%d: %s", file_id, e)

    fanout = asyncio.create_task(_fanout_task())

    # 5) 接收 loop
    try:
        while True:
            msg = await websocket.receive_text()
            try:
                data = json.loads(msg)
            except json.JSONDecodeError:
                continue

            msg_type = data.get("type")
            if msg_type == "ping":
                await websocket.send_text(json.dumps({"type": "pong"}))
                continue

            if msg_type == "op":
                client_id = data.get("client_id")
                payload_b64 = data.get("payload")
                if client_id is None or not payload_b64:
                    await websocket.send_text(json.dumps({
                        "type": "error", "code": "INVALID_OP",
                        "message": "op requires client_id + payload",
                    }))
                    continue
                my_client_id_holder["cid"] = int(client_id)
                try:
                    op_bytes = base64.b64decode(payload_b64)
                except Exception:
                    await websocket.send_text(json.dumps({
                        "type": "error", "code": "INVALID_OP",
                        "message": "payload not valid base64",
                    }))
                    continue

                # apply + persist (独立 session)
                try:
                    async with async_session() as db:
                        await DriveCollabService.apply_remote_op(
                            db, file_id, op_bytes, int(client_id), user_id=user_id,
                        )
                except InvalidOpError as e:
                    await websocket.send_text(json.dumps({
                        "type": "error", "code": "INVALID_OP", "message": str(e),
                    }))
                    continue
                except Exception as e:
                    logger.error("[collab-ws] apply_op 失败 file_id=%d: %s", file_id, e, exc_info=True)
                    await websocket.send_text(json.dumps({
                        "type": "error", "code": "APPLY_FAILED", "message": "internal error",
                    }))
                    continue

                # 广播给房间其他客户端
                await DriveCollabService.publish_op_to_room(
                    redis, file_id, op_bytes, int(client_id),
                )
                continue

            # 未知类型忽略
    except WebSocketDisconnect:
        pass
    except Exception as e:
        logger.warning("[collab-ws] loop 异常 file_id=%d: %s", file_id, e, exc_info=True)
    finally:
        fanout.cancel()
        try:
            await fanout
        except (asyncio.CancelledError, Exception):
            pass
        try:
            await websocket.close()
        except Exception:
            pass
