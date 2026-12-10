import asyncio
import os
import sys
import time
import warnings
from contextlib import asynccontextmanager
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import text

import sentry_sdk
from sentry_sdk.integrations.celery import CeleryIntegration
from sentry_sdk.integrations.fastapi import FastApiIntegration

from app.config import settings

# W87-B-1 / 类 20.27: 默认 off；无 SENTRY_DSN 时不得初始化或静默上报。
if settings.SENTRY_DSN:
    sentry_sdk.init(
        dsn=settings.SENTRY_DSN,
        integrations=[
            FastApiIntegration(),
            CeleryIntegration(),
        ],
        environment=settings.APP_ENV,
        traces_sample_rate=0.1,
        send_default_pii=False,
        release=f"microbubble-agent@{settings.APP_VERSION}",
    )
# W67 第 41 步 (Agent 21): SKIP_DB_SETUP 短路 lifespan 内全部 DB 启动操作
# CI 测试场景 (e.g. qa-bench-ci.yml test DB): scripts/init_db.py 由单独的 docker exec 步执行,
# 避免 lifespan 阻塞 /health 端点超时. 默认 False (生产/本地开发仍是幂等 create_all).
SKIP_DB_SETUP = os.environ.get("SKIP_DB_SETUP", "").lower() in ("1", "true", "yes")
# 2026-06-14 收官：提前 import 触发所有 @tool 装饰器执行，
# 避免 chat 第一次请求时 TOOL_REGISTRY 还是空的（导致模型在 content 里 fake tool_call，
# fake parser 解析后 dispatch_tool 又报 TOOL_NOT_FOUND）
import app.agent.tools  # noqa: F401  ← 关键！触发 tools/__init__.py 链式 import
from app.core.database import engine, Base
from app.core.redis import close_redis
from app.core.exceptions import AppException, app_exception_handler, generic_exception_handler
from app.core.rate_limit import rate_limit_middleware

# 2026-08-17 #Step9: 激活 glitchtip 错误监控 (Plan v1)
# 0 业务代码改动: 仅在 main.py 启动时配置 logging + 尝试 sentry_sdk.init.
# DSN 兜底: SENTRY_DSN env 未设时 sentry_sdk 走 default off (类 20.27 守恒).
# 设了 DSN → 自动捕获所有未捕获异常 → 落 JSON file + (可选) glitchtip 上报.
# 效果: 任意 500 错误会立刻出现在 logs/error.log (含 exc_info + trace), 团队可 tail -f 监控.
from app.core.logging import setup_logging
setup_logging()  # 必须在 sentry_sdk.init 之前调用 (handler + filter 安装)
# RequestLoggingMiddleware 不再独立注册 — 已集成到 rate_limit_middleware 末尾
from app.core.request_context import (
    set_request_id,
    reset_request_id,
    get_request_id,
)


def _import_application_routers():
    """在线程中导入重型业务路由，并返回原注册顺序的 include 参数。"""
    from app.api.v1 import (
        health,  # 类 20.198 /api/v1/health
        admin,
        admin_audit,
        admin_kb_monitor,  # qa-bench v3.1 D5: KB 自动入库监控
        analytics,
        search_logs_admin,  # RAG PR6 (W92): SearchLog 前端接通 7 维日志
        auth,
        billing,  # W72 第 2 批 B-5 商业化计费
        billing_webhooks,  # W82 B-1 P0: 商业化支付 webhook 路由
        tenants,  # W73 第 1 批 B-1 多租户管理
        chat,
        chat_attachments,  # #P5: 全局附加文档 API (跨 session 复用)
        chat_feedback,  # W98 CHAT-P1-D3: POST /chat/feedback 用户反馈闭环
        chat_image_upload,  # #P5+: 聊天图片附件上传 (持久 URL)
        chat_history,
        dashboard,
        drive_files,
        drive_folders,
        drive_to_kb,  # W98: 网盘文件入库 RAG (drive → kb)
        drive_comments,  # v2 PR9 评论 thread
        drive_versions,  # v2 PR9 文件版本历史
        drive_version_diff,  # v2 PR9 文件版本对比
        drive_collab,  # v2 PR10 协同编辑 WS + REST
        drive_reactions,  # v2 PR12 表情反应 (W68 第 8 批 B-2)
        drive_version_tags,  # v2 PR15 文件版本标签 (W68 第 12 批 B-2)
team_folders,  # v2 PR18 团队共享盘 + 4 维审计 (W68 第 14 批 B-2)
        drive_dedupe,  # v2 PR17 文件秒传 (W68 第 14 批 B-1)
        drive_chunked_uploads,  # W72 B-3 Drive PR5 分片上传 (alembic 080)
        file_requests,
        ingest,  # W100 +73: admin auto-ingest endpoints (/admin/ingest/{run,status})
        knowledge,
        knowledge_graph,  # W85 B-1 Phase 9 batch 1: 课题组知识图谱查询端点
        meeting,
        meeting_progress,
        meeting_recording,
        admin_meetings,  # Batch C-2 会议管理 API
        member,
        notifications,
        project,
        push_notifications,  # v3.2 PWA 浏览器推送
        task,
        tencent_meeting,
        translation,
        upload,
        upload_multipart,
        voice,
        voice_live,  # 2026-11-30 Qwen-Audio-3.1-Live 实时语音代理
        voiceprint,
        ws_notifications,
    )
    from app.api.v1 import mobile as mobile_v1
    from app.api.v1.dashboard import mobile_router as mobile_aliases

    # 顺序必须保持不变：meeting_recording 要在 meeting 的动态参数路由之前。
    return [
        (health.router, {"prefix": "/api/v1", "tags": ["健康检查"]}),  # 类 20.198
        (auth.router, {"prefix": "/api/v1", "tags": ["认证"]}),
        (chat.router, {"prefix": "/api/v1", "tags": ["对话"]}),
        (chat_attachments.router, {"prefix": "/api/v1", "tags": ["对话附加文档"]}),  # #P5
        (chat_image_upload.router, {"prefix": "/api/v1", "tags": ["对话图片附件"]}),  # #P5+ 永久 URL
        (chat_feedback.router, {"prefix": "/api/v1", "tags": ["对话反馈"]}),  # W98 CHAT-P1-D3
        (task.router, {"prefix": "/api/v1", "tags": ["任务"]}),
        (meeting_recording.router, {"prefix": "/api/v1", "tags": ["录音会议"]}),
        (meeting.router, {"prefix": "/api/v1", "tags": ["会议"]}),
        (admin_meetings.router, {"prefix": "/api/v1", "tags": ["会议处理管理"]}),  # Batch C-2
        (member.router, {"prefix": "/api/v1", "tags": ["成员"]}),
        (project.router, {"prefix": "/api/v1", "tags": ["项目"]}),
        (knowledge.router, {"prefix": "/api/v1", "tags": ["知识库"]}),
        (knowledge_graph.router, {"prefix": "/api/v1", "tags": ["知识图谱"]}),  # W85 B-1 Phase 9 batch 1
        (mobile_aliases, {"prefix": "/api/v1", "tags": ["移动端别名"]}),
        (voice.router, {"prefix": "/api/v1", "tags": ["语音"]}),
        (voice_live.router, {"prefix": "/api/v1", "tags": ["实时语音对话"]}),  # 2026-11-30
        (upload.router, {"prefix": "/api/v1", "tags": ["文件上传"]}),
        (tencent_meeting.router, {"prefix": "/api/v1", "tags": ["腾讯会议"]}),
        (voiceprint.router, {"prefix": "/api/v1", "tags": ["声纹识别"]}),
        (meeting_progress.router, {"prefix": "/api/v1", "tags": ["会议进度"]}),
        (dashboard.router, {"prefix": "/api/v1", "tags": ["项目动态"]}),
        (analytics.router, {"prefix": "/api/v1", "tags": ["检索质量"]}),
        # RAG PR6 (W92): /admin/search-logs 7 维日志 (admin 鉴权, 不动 analytics 老路由)
        (search_logs_admin.router, {"prefix": "/api/v1", "tags": ["检索日志管理"]}),
        (chat_history.router, {"prefix": "/api/v1", "tags": ["聊天历史"]}),
        (admin.router, {"prefix": "/api/v1", "tags": ["管理"]}),
        (admin_kb_monitor.router, {"prefix": "/api/v1", "tags": ["KB 监控"]}),  # qa-bench v3.1 D5
        (ingest.router, {"prefix": "/api/v1", "tags": ["RAG auto-ingest (admin)"]}),  # W100 +73
        (drive_folders.router, {"prefix": "/api/v1", "tags": ["网盘文件夹"]}),
        (drive_files.router, {"prefix": "/api/v1", "tags": ["网盘文件"]}),
        (drive_to_kb.router, {"prefix": "/api/v1", "tags": ["网盘入库 RAG"]}),  # W98
        (drive_files.share_router, {"prefix": "/api/v1", "tags": ["网盘公开分享"]}),
        (drive_comments.router, {"prefix": "/api/v1", "tags": ["网盘评论 thread"]}),  # v2 PR9
        (drive_versions.router, {"prefix": "/api/v1", "tags": ["网盘文件版本"]}),  # v2 PR9
        (drive_version_diff.router, {"prefix": "/api/v1", "tags": ["网盘文件版本对比"]}),  # v2 PR9
        (drive_collab.router, {"prefix": "/api/v1", "tags": ["网盘协同编辑"]}),  # v2 PR10
        (drive_reactions.router, {"prefix": "/api/v1", "tags": ["网盘表情反应"]}),  # v2 PR12 (W68 第 8 批 B-2)
        (drive_version_tags.router, {"prefix": "/api/v1", "tags": ["网盘文件版本标签"]}),  # v2 PR15 (W68 第 12 批 B-2)
(team_folders.router, {"prefix": "/api/v1", "tags": ["团队共享盘 + 4 维审计"]}),  # v2 PR18 (W68 第 14 批 B-2)
        (drive_dedupe.router, {"prefix": "/api/v1", "tags": ["网盘文件秒传"]}),  # v2 PR17 (W68 第 14 批 B-1)
        (drive_chunked_uploads.router, {"prefix": "/api/v1", "tags": ["网盘分片上传"]}),  # W72 B-3
        (push_notifications.router, {"prefix": "/api/v1", "tags": ["PWA 浏览器推送"]}),  # v3.2
        (upload_multipart.router, {"prefix": "/api/v1", "tags": ["分片上传"]}),
        (ws_notifications.router, {"prefix": "/api/v1"}),
        (notifications.router, {}),
        (file_requests.router, {"prefix": "/api/v1"}),
        (admin_audit.router, {"prefix": "/api/v1"}),
        # 2026-12-10: 原先漏传前缀 ⇒ 实际挂在 /translation/translate，与前端
        # /api/v1/translation/translate 不符（404 死路径）。与其他路由统一补上。
        (translation.router, {"prefix": "/api/v1", "tags": ["翻译"]}),
        (mobile_v1.router, {"prefix": "/api/v1", "tags": ["移动端聚合"]}),
        (billing.router, {"prefix": "/api/v1", "tags": ["商业化计费"]}),  # W72 第 2 批 B-5 商业化 Phase 8 起步
        (billing_webhooks.router, {"prefix": "/api/v1", "tags": ["商业化支付 webhook"]}),  # W82 B-1 P0
        (tenants.router, {"prefix": "/api/v1", "tags": ["商业化多租户"]}),  # W73 第 1 批 B-1 多租户管理
    ]


async def _load_application_routers(app: FastAPI) -> None:
    routers = await asyncio.to_thread(_import_application_routers)
    if not getattr(app.state, "application_routers_loaded", False):
        for router, include_kwargs in routers:
            app.include_router(router, **include_kwargs)
        app.state.application_routers_loaded = True
        # 防止后台注册前有人请求过 OpenAPI，留下只有 /health 的缓存 schema。
        app.openapi_schema = None
        print(f"[router-loader] loaded; {len(app.routes)} routes ready")


def _router_loader_finished(task: asyncio.Task) -> None:
    """取出后台异常，避免静默丢失；请求侧仍会收到同一异常。"""
    if task.cancelled():
        return
    try:
        task.result()
    except Exception as exc:
        print(f"ERROR: 业务 router 后台加载失败: {exc!r}")


def _start_router_loader(app: FastAPI) -> asyncio.Task:
    task = getattr(app.state, "router_loader_task", None)
    if task is not None and task.done() and (
        task.cancelled() or task.exception() is not None
    ):
        task = None
    if task is None:
        task = asyncio.create_task(
            _load_application_routers(app),
            name="load-application-routers",
        )
        task.add_done_callback(_router_loader_finished)
        app.state.router_loader_task = task
    return task


def _warmup_ml_imports() -> None:
    """2026-09-14 知识库首屏冻结根治: 在启动线程池预热重型 ML 导入链。

    根因 (audit_log 实测指纹): /knowledge/entities 等 handler 是 async def,
    内部才 `from app.services.entity_service import EntityService` →
    embedding_service 顶层 `from sentence_transformers import SentenceTransformer`
    → torch/transformers/datasets 冷导入。async handler 跑在事件循环上,
    这段同步 import (Windows 容器冷启动实测 ~8s) 把**整个** loop 冻住,
    同刻并发的所有 /api/v1 请求一起排队 (duration_ms 7.8-8.4s 集体同时返回)。

    预热后请求路径命中 sys.modules 即 O(1)。失败不致命 (请求路径仍按老逻辑懒导入)。
    """
    t0 = time.monotonic()
    try:
        import sentence_transformers  # noqa: F401  torch/transformers/datasets 随之进 sys.modules
        print(f"[warmup] ML import chain ready in {time.monotonic() - t0:.1f}s")
    except Exception as e:
        print(f"[warmup] ML 预热失败 (请求路径将退回懒导入): {e!r}")

    # 2026-12-10: jieba 词典初始化预热。首条 BM25 检索会把初始化放进工作线程
    # （见 hybrid_retriever._refresh_bm25_incremental_index），但词典加载本身
    # 是 C 层长调用、持 GIL 约 100-330ms —— 放在这里（启动期后台线程）可避免
    # 首个检索请求出现一次性的 loop 停顿。失败不致命（检索路径会自行懒初始化）。
    try:
        import jieba
        t1 = time.monotonic()
        jieba.initialize()
        print(f"[warmup] jieba ready in {time.monotonic() - t1:.1f}s")
    except Exception as e:
        print(f"[warmup] jieba 预热失败 (检索路径将懒初始化): {e!r}")
    # 只预热模块导入（不构建索引）：首次 BM25 检索里的延迟 import 实测约
    # 100ms 的同步编译，会表现为一次 loop 停顿。
    try:
        from app.services import bm25_incremental  # noqa: F401
    except Exception as e:
        print(f"[warmup] bm25_incremental 导入预热失败: {e!r}")


async def _warmup_ml_background() -> None:
    try:
        await asyncio.to_thread(_warmup_ml_imports)
    except Exception as e:
        print(f"[warmup] 预热任务异常 (不影响服务): {e!r}")


async def _warmup_embedding_background() -> None:
    """2026-09-20 首次语义检索冻结事件循环根治: 启动即后台预载 embedding 模型。

    事故: app 重启后首条知识问题在请求路径懒加载 Qwen3-Embedding-0.6B
    (HF Hub 联网探测逐文件超时 + torch 构建 GIL 饥饿), 事件循环冻结 ~30s,
    同窗口所有 API (createServerSession 等) 排队 → 前端 10s 超时。
    预载后请求路径命中单例 O(1); 失败不致命 (请求路径仍可懒加载兜底)。
    """
    try:
        from app.services.embedding_service import _get_model
        t0 = time.monotonic()
        await asyncio.to_thread(_get_model)
        print(f"[warmup] Embedding 模型预载完成 in {time.monotonic() - t0:.1f}s")
    except Exception as e:
        print(f"[warmup] Embedding 预载失败 (请求路径将懒加载兜底): {e!r}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """应用生命周期管理"""

    # SECRET_KEY 安全校验
    if not settings.SECRET_KEY or settings.SECRET_KEY in (
        "change-this-to-a-random-string", "secret", "your-secret-key"
    ):
        if settings.APP_ENV == "production":
            print("ERROR: SECRET_KEY 未设置或使用了不安全的默认值，请在 .env 中配置 SECRET_KEY")
            sys.exit(1)
        else:
            warnings.warn("SECRET_KEY 使用了不安全的默认值，生产环境请务必修改")

    # 2026-08-14 类 20.155: 启动日志打印 sha256[:8] + length, 运维可跨重启比对是否轮换
    # 持久化: .env bind mount 已被 docker-compose.yml env_file 注入, 跨重启守恒
    # 校验: 若部署前记录了 sha256[:8], 部署后可对比; 不一致 = SECRET_KEY 已轮换, 所有旧 refresh_token 立即失效
    import hashlib as _hashlib
    _sk_hash = _hashlib.sha256(settings.SECRET_KEY.encode("utf-8")).hexdigest()[:8]
    _sk_len = len(settings.SECRET_KEY)
    if _sk_len < 32:
        warnings.warn(
            f"[startup] SECRET_KEY length {_sk_len} < 32 chars; HS256 推荐 ≥64. "
            f"sha256[0:8]={_sk_hash}"
        )
    print(f"[startup] SECRET_KEY sha256[0:8]={_sk_hash} length={_sk_len} app_env={settings.APP_ENV}")

    # 启动时执行
    # W67 第 41 步 (Agent 21): SKIP_DB_SETUP=1 时全量跳过 lifespan 内 DB 启动操作.
    # CI test app (qa-bench-ci.yml) 由 scripts/init_db.py 单独 docker exec 跑 create_all + seed,
    # lifespan 此处只阻塞 /health 端点 ~30s+ 没有任何收益. 见文档 memory/w67-...-init-db-fast-2026-07-23.md
    if SKIP_DB_SETUP:
        print("[SKIP_DB_SETUP] 跳过 lifespan 内 DB 启动操作 (create_all / reminder sync)")
    else:
        # 先尝试安装 pgvector 扩展（单独事务，失败不影响后续操作）
        try:
            async with engine.begin() as conn:
                await conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
            print("pgvector 扩展已安装")
        except Exception as e:
            print(f"pgvector 扩展安装失败（可忽略，语义搜索将不可用）: {e}")

        # 创建数据库表
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        print("数据库表创建完成")

        # 类 20.188 (2026-08-27): sequence 漂移自动修复
        # 原因: TRUNCATE / DELETE / RESTART IDENTITY / pg_restore 不推进 sequence
        # 现象: 用户首条 INSERT 报 UniqueViolation 500 (chat_messages_id_seq=6333, max=6339)
        # 同步所有 public.* 表的 *_id_seq 到 max(id), 防下次 INSERT 失败
        try:
            from sqlalchemy import text as _text
            async with engine.begin() as conn:
                # 用 dynamic SQL 动态查每张表 max(id)
                # 过滤: 1) data_type integer/bigint 2) 对应 *_id_seq 存在
                tbl_rows = await conn.execute(_text("""
                    SELECT t.table_name::text AS tbl
                    FROM information_schema.tables t
                    JOIN information_schema.columns c
                      ON c.table_name = t.table_name AND c.table_schema = t.table_schema
                         AND c.column_name = 'id'
                    JOIN pg_sequences seq
                      ON seq.schemaname = 'public' AND seq.sequencename = t.table_name || '_id_seq'
                    WHERE t.table_schema = 'public' AND t.table_type = 'BASE TABLE'
                      AND c.data_type IN ('integer', 'bigint')
                """))
                tables = [r[0] for r in tbl_rows.fetchall()]
                drifts = []
                for tbl in tables:
                    seq_row = await conn.execute(_text(
                        "SELECT COALESCE(last_value, 0) FROM pg_sequences "
                        "WHERE schemaname='public' AND sequencename=:n"
                    ), {"n": f"{tbl}_id_seq"})
                    seq_val = seq_row.scalar() or 0
                    max_row = await conn.execute(_text(f"SELECT COALESCE(MAX(id), 0) FROM public.{tbl}"))
                    max_id = max_row.scalar() or 0
                    if max_id > seq_val:
                        await conn.execute(_text(f"SELECT setval('{tbl}_id_seq', :v)"), {"v": max_id})
                        drifts.append((tbl, seq_val, max_id))
                if drifts:
                    print(f"[seq-sync] 修复 {len(drifts)} 个 sequence 漂移: " + ", ".join(f"{r[0]}({r[1]}→{r[2]})" for r in drifts))
                else:
                    print("[seq-sync] 所有 sequence 已对齐")
        except Exception as e:
            print(f"[seq-sync] 漂移检测失败（不影响启动）: {e}")

        # W2 +N 2026-08-04: 默认成员 seed (修复 0 用户事故)
        # 按 username 幂等, 既存用户不动, 不会阻塞启动
        try:
            from app.core.database import async_session
            from app.seed.member_seeder import seed_default_members
            async with async_session() as db:
                seed_result = await seed_default_members(db)
                if seed_result["added"] > 0:
                    print(
                        f"默认成员 seed: +{seed_result['added']} / "
                        f"跳过 {seed_result['skipped']} / 总数 {seed_result['total']}"
                    )
                else:
                    print(f"默认成员已存在 (跳过 {seed_result['skipped']})")
        except Exception as e:
            print(f"默认成员 seed 失败（不影响启动）: {e}")

        # 启动时同步待发送提醒到 Redis（实现秒级精确提醒）
        try:
            from app.core.database import async_session
            from app.models.reminder import Reminder
            from app.services.reminder_scheduler import reminder_scheduler
            from sqlalchemy import select
            async with async_session() as db:
                result = await db.execute(
                    select(Reminder).where(Reminder.status == "pending")
                )
                pending = result.scalars().all()
                if pending:
                    await reminder_scheduler.sync_from_db([
                        {"id": r.id, "remind_at_ts": r.remind_at.timestamp()}
                        for r in pending
                    ])
                    print(f"已同步 {len(pending)} 条待发送提醒到 Redis")
        except Exception as e:
            print(f"提醒同步到 Redis 失败（可忽略）: {e}")

    # W68 第 7 批 B-3: 启动时初始化 VAPID 密钥 (浏览器推送认证)
    # - 文件存在 (持久化): 加载
    # - 文件不存在 (新部署): 生成 + 持久化到 /data/push/vapid_*.pem
    # - 持久化失败 (容器只读 fs): 内存密钥 (重启后用户需重新订阅)
    try:
        from app.services.push_service import init_vapid_keys
        init_vapid_keys()
        print("[PUSH] VAPID 密钥初始化完成")
    except Exception as e:
        print(f"[PUSH] VAPID 初始化失败 (push 不可用, 其他模块不受影响): {e}")

    # 不能把加载逻辑直接写在 yield 后：asynccontextmanager 的 yield 后半段只在 shutdown 执行。
    # 后台 task 让 ASGI startup 立即完成；重型同步 import 在线程中执行，不占用事件循环，
    # 因而 /health 会在业务 router 尚未 ready 时也能持续响应。
    router_loader_task = _start_router_loader(app)
    # 2026-09-14 知识库首屏冻结根治: 启动即预热 ML 导入链 (线程中, 不阻塞 startup)
    warmup_task = asyncio.create_task(
        _warmup_ml_background(), name="warmup-ml-imports"
    )
    # 2026-10-26: **不再在启动时预载 embedding 模型**(主指挥决策: 所有模型不常驻, 按需启动)。
    # 保留上面 _warmup_ml_background 的 import 预热 —— 它只让 torch/transformers 进 sys.modules, 不占显存,
    # 但能避免首屏 import 冻结事件循环 (2026-09-14 事故)。
    # embedding 模型改为: 首次检索按需加载(在有界 executor 内, 不阻塞 loop) + 空闲自动卸载。
    # (_warmup_embedding_background 函数保留未删, 需要时可手动调用。)

    yield
    # 关闭时执行
    if not warmup_task.done():
        warmup_task.cancel()
    # 2026-10-26: embedding 预载任务已移除(模型改按需启动), 故不再有 embedding_warmup_task 需要取消
    if not router_loader_task.done():
        router_loader_task.cancel()
        try:
            await router_loader_task
        except asyncio.CancelledError:
            pass
    await close_redis()
    await engine.dispose()
    print("数据库和 Redis 连接已关闭")


app = FastAPI(
    title=settings.APP_NAME,
    description="微纳米气泡课题组智能Agent系统",
    version="1.0.0",
    lifespan=lifespan
)

# CORS配置
ALLOWED_ORIGINS = [
    "http://localhost:5173",
    "http://localhost:3000",
    "http://127.0.0.1:5173",
]
if settings.APP_ENV == "production":
    ALLOWED_ORIGINS.extend([
        "http://agent.mnb-lab.cn",
        "https://agent.mnb-lab.cn",
    ])
if settings.CORS_ORIGINS:
    ALLOWED_ORIGINS.extend([o.strip() for o in settings.CORS_ORIGINS.split(",") if o.strip()])

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# 统一异常处理
app.add_exception_handler(AppException, app_exception_handler)
app.add_exception_handler(Exception, generic_exception_handler)

# 全站限流中间件
app.middleware("http")(rate_limit_middleware)

# PR7: 自动审计 (集成在 rate_limit_middleware 内部末尾 — BaseHTTPMiddleware 单独 add_middleware 范式不 fire)
# 见 app/core/rate_limit.py 末尾的 audit 集成代码


@app.middleware("http")
async def wait_for_application_routers(request: Request, call_next):
    """业务请求等待后台 router ready；早就绪探针永不等待。"""
    if request.url.path not in {"/", "/health"}:
        # httpx.ASGITransport 默认不驱动 lifespan；测试/嵌入式调用也需按需启动 loader。
        # 每次都经 helper，失败或被取消的 task 才能在下一请求自动重试。
        await _start_router_loader(request.app)
    return await call_next(request)


# 安全响应头中间件
@app.middleware("http")
async def security_headers(request: Request, call_next):
    """安全响应头 + 请求追踪 + Cache-Control"""
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    # W87-H-1: 复用 request_context_middleware 设的 rid (派工 v6 §5 反馈类 20.28)
    # 避免重复生成 uuid4() 覆盖
    rid = get_request_id() or str(uuid4())
    response.headers["X-Request-ID"] = rid
    # API 响应：max-age=0 满足 webhint 规则（只接受 max-age，不接受 no-store/must-revalidate）
    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "max-age=0"
    return response


# W87-H-1: request_id contextvars middleware (派工 v6 §5 反馈类 20.28)
# 必须注册在 security_headers **之后** (更靠后 = Starlette LIFO 更外层 = 离客户端更近)
# 这样 security_headers 在响应回写 X-Request-ID 时可读到我们设的 rid, 而不是新生成 UUID
# 入口: 优先取 header X-Request-ID (客户端透传), 否则生成 UUID
# 出口: 把 rid 回写到 response header (客户端可拉取, 调试更顺)
@app.middleware("http")
async def request_context_middleware(request: Request, call_next):
    rid = request.headers.get("X-Request-ID") or str(uuid4())
    rid_token = set_request_id(rid)
    try:
        response = await call_next(request)
        response.headers["X-Request-ID"] = rid
        return response
    finally:
        reset_request_id(rid_token)


@app.get("/")
async def root():
    return {
        "name": settings.APP_NAME,
        "version": "1.0.0",
        "status": "running"
    }


@app.get("/health")
async def health_check():
    return {"status": "healthy"}
