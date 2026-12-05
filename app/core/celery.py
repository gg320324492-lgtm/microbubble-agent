from celery import Celery, signals

from app.config import settings
from app.core.request_context import set_task_id, reset_task_id

celery_app = Celery(
    "microbubble",
    broker=settings.REDIS_URL,
    backend=settings.REDIS_URL,
)

celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="Asia/Shanghai",
    enable_utc=True,
    task_track_started=True,
    task_acks_late=True,
    task_reject_on_worker_lost=True,  # worker OOM/重启时重新入队，避免任务静默丢失
    # 2026-09-15 P0 修复（听会会议 250 重跑失败事故）
    # ------------------------------------------------------------------
    # 事故：post_meeting_process(250) 于 21:09:23 启动，因 GPU ASR 链路卡了 40 分钟
    # 才回退 SenseVoice，整条流水线（转写 7min + 声纹 4min + 27B 润色 ~30min+）
    # 必然超过 1 小时。而 `task_acks_late=True` + Redis broker 的默认
    # `visibility_timeout=3600s` 会在满 1 小时时把**尚未 ack 的任务重新投递**：
    # 22:09:27 出现了同 task id 的第二次执行，从阶段 0 重跑，撞上瞬时的
    # SenseVoice 健康检查失败 → 直接把会议标记为 error，而第一次执行的结果
    # 因为流水线只在最后一步落库，全部作废。
    # 修法：把 visibility_timeout 提到 6 小时，覆盖最长会议的全流水线耗时。
    # 注意 task_time_limit=600 对 `--pool=threads` **不生效**（Celery 时间限制
    # 仅 prefork 池可用），所以这里的上限实际由 visibility_timeout 决定。
    broker_transport_options={
        "visibility_timeout": 21600,  # 6h，长会议流水线跑完前不得重复投递
    },
    task_time_limit=600,  # 单 task 最长 10 分钟，硬终止失控任务
    task_soft_time_limit=540,  # 9 分钟软警告，给任务清理资源的机会
    worker_max_tasks_per_child=1000,  # 定期回收 worker，防止长期内存泄漏
    worker_prefetch_multiplier=1,
    # 2026-08-04 Batch D-1: 路由表, 让 meeting-processing 走独立队列
    # 2026-09-15 P0 修复（会议 250 重跑事故）: 原 pattern 与实际 task name 不匹配 ——
    #   真实模块是 `app.services.post_meeting_tasks.post_meeting_process`（实测
    #   `celery inspect registered` 确认），而 pattern 写成了
    #   `app.services.post_meeting_process.*`（不存在的模块名），
    #   于是**会议后处理从未走进 meeting-processing 队列**，一直被通用
    #   celery-worker（--pool=threads --concurrency=4）兜住：
    #     · 专用 worker（-Q meeting-processing --pool=solo，且带 GPU 预留）长期空转；
    #     · 会议处理与提醒/统计/网盘等任务抢 4 个线程与 4G 内存；
    #     · （实测已确认）---pool=threads 和 --pool=solo 都**不执行** task_time_limit，
    #       所以长会议没有硬上限，真正的兜底是 broker 的 visibility_timeout。
    # `app.services.meeting_reprocessing.*` 同样是死路由（没有该模块的 task），
    # 改为指向真实的会议相关任务模块。
    task_routes={
        "app.services.post_meeting_tasks.*": {"queue": "meeting-processing"},
        "app.services.qa_bench_tasks.*": {"queue": "meeting-processing"},
        # 2026-12-05: 收割器走默认队列 —— 会议 worker 是 `--pool=solo --concurrency=1`，
        # 长会议跑着的时候它腾不出手；收割器必须由通用 worker（threads 池）执行。
        # 它不会把自己判成"该会议还有活任务"：收割器任务的 args 里没有 meeting_id，
        # 而判据是 `headers.task == post_meeting_process` 才解析 args[0]。
    },
    # 长会议流水线（转写 + 声纹 + 润色 + 纪要）在实测中约需 60 分钟，
    # 300s/600s 这类默认上限会直接掐死它。这里显式放大到 3h 以备将来
    # 切换到 prefork 池（prefork 才会真正执行时间限制）。
    task_annotations={
        "app.services.post_meeting_tasks.post_meeting_process": {
            "rate_limit": "6/m",
            "time_limit": 10800,
            "soft_time_limit": 10500,
        },
    },
    beat_schedule={
        "check-reminders": {
            "task": "app.services.reminder_service.process_reminders_task",
            "schedule": 10.0,  # 每10秒检查一次，秒级精确提醒
        },
        "knowledge-evolution-weekly": {
            "task": "app.services.knowledge_evolution_tasks.evolve_knowledge_base",
            "schedule": 7 * 24 * 3600.0,  # 每周
        },
        "knowledge-gap-processing": {
            "task": "app.services.knowledge_evolution_tasks.process_pending_gaps",
            "schedule": 6 * 3600.0,  # 每6小时处理待填补空白
        },
        "process-pending-knowledge": {
            "task": "app.services.knowledge_polling_service.process_pending_knowledge_task",
            "schedule": float(settings.KB_POLLING_INTERVAL_SEC),  # 默认每 5 分钟，可由 env 覆盖
        },
        "knowledge-health-check": {
            "task": "app.services.knowledge_evolution_tasks.health_check_knowledge_base",
            "schedule": 12 * 3600.0,  # 每12小时
        },
        "entity-fusion-daily": {
            "task": "app.services.knowledge_evolution_tasks.fuse_entities_task",
            "schedule": 24 * 3600.0,  # 每日实体融合
        },
        # PR5 W91 +6: 离线 RAG 评估 nightly schedule (派工 brief §2 +6)
        # 跑 200 题 ground-truth 走 HybridRetriever.retrieve → NDCG@10/MRR/hit_rate 写 rag_eval_reports 表
        # 凌晨 2:00 跑避开业务高峰, 性能门禁 P95 ≤ 10min (派工 brief +10)
        # 派工 v11 件 4a 双门控: 仅新增 1 行, 不动已有 schedule
        "rag-eval-nightly-2am": {
            "task": "app.services.rag_eval_runner.run_nightly_evaluation",
            "schedule": 24 * 3600.0,  # 每日 1 次
        },
        "auto-purge-trash": {
            "task": "app.services.task_service.auto_purge_trash_task",
            # 2026-06-03 教训 v2：4h 调度意味着任务最坏要等 4h 才被清理，
            # 用户看到 auto_delete_at 过了但任务还在（延迟达数小时），困惑。
            # 改为 1h 调度，最大延迟 1h（retention=3天时仅 1.4% 误差），
            # 用户体验上等同于"准点清理"。权衡：每天 24 次 DB 扫描，可忽略。
            "schedule": 3600.0,  # 每1小时清理过期垃圾桶（retention=3天时）
        },
        # 2026-06-12 防御机制：每 10 分钟清理超 1h 且未收到任何 chunk 的孤儿会议
        "cleanup-orphan-meetings": {
            "task": "app.services.orphan_meeting_cleanup.cleanup_orphan_meetings",
            "schedule": 600.0,  # 10 分钟
        },
        # 2026-12-04 主指挥拍板「尽量减少人为改动」：失败会议自动恢复。
        # 15 分钟一次（比孤儿清理略慢，给人工介入留窗口）；内容失败永不重试，
        # 重试上限 2 次（数 meeting_processing_runs，不改 schema）。
        "auto-recover-failed-meetings": {
            "task": "app.services.meeting_auto_recovery.auto_recover_failed_meetings",
            "schedule": 900.0,
        },
        # 2026-12-05 卡住 run 的收割器。每 30 分钟一次（阈值是 6h，30 分钟粒度足够；
        # 比自动恢复慢，避免两套机制在同一场会议上抢着收尾）。
        # ⚠️ 它**判活**才动手：结果后端 RETRY、broker unacked/队列、会议在排队
        # 任一命中就跳过；结果后端 STARTED 是「不可判」（键只在开工时写一次、永不更新）
        # ⇒ unknown，同样不收割；查询失败一律不收割（宁可漏，不可误）。
        "reap-stale-meeting-runs": {
            "task": "app.services.meeting_run_reaper.reap_stale_meeting_runs",
            "schedule": 1800.0,
        },
        # 2026-12-05: 补上「缺向量兜底」的调度。recalc_missing_embeddings_task 早就
        # 注册在 celery imports 里, 却**没有任何 beat 条目** ⇒ 只有手动跑
        # scripts/reindex_all.py 才会执行 ⇒ 任何一次 embedding 抖动留下的空洞都不会
        # 自愈（实测 25 条 kb 行无父向量、70 条 drive chunk 无 chunk 向量，躺了一个多月）。
        "recalc-missing-embeddings-hourly": {
            "task": "app.services.embedding_recalc.recalc_missing_embeddings_task",
            "schedule": 3600.0,
        },
        # 2026-12-05: 缩略图「漏派发」兜底。上传时只 fire-and-forget 派发一次 ——
        # Celery 不可达 / 消息丢失 / worker 被杀都会让那一行永远停在 pending，而没有
        # 任何东西会再看它一眼（与上面 recalc 同型：自动化失败必须有人看见）。
        # 只派发、不生成；pending 的语义就是「还没有缩略图」，运行中不落别的状态。
        "sweep-pending-thumbnails": {
            "task": "thumbnail.sweep_pending",
            "schedule": 1800.0,
        },
        # 2026-06-30 #043 Phase 7: chat_sessions 软删除 30 天物理清除
        # 对齐 task 垃圾桶 1h 调度频率（CLAUDE.md 2026-06-03 教训：1h 粒度是准点清理的合理上限）
        "chat-history-cleanup-soft-deleted": {
            "task": "app.services.chat_history_tasks.cleanup_soft_deleted_sessions_task",
            "schedule": 3600.0,  # 每 1 小时扫描（retention=30 天时误差 < 0.14%）
        },
        # 2026-07-01 课题组网盘 PR1: drive 文件 + 孤儿 folder 3 天物理清除
        # 对齐 task/chat 清理模式 + 1h 调度频率
        "drive-cleanup-expired": {
            "task": "app.services.drive_cleanup_tasks.cleanup_expired_drive_files_task",
            "schedule": 3600.0,  # 每 1 小时扫描（retention=3 天时误差 < 1.4%）
        },
        # W72 B-3: Drive PR5 分片上传会话 24h TTL, 每小时清临时 chunk + DB row
        "drive-chunked-upload-cleanup-hourly": {
            "task": "app.services.drive_chunked_upload_tasks.cleanup_expired_uploads_task",
            "schedule": 3600.0,
        },
        # 2026-11-09 外部收件 (Alembic 150): 匿名分片会话的 staging 回收。
        # ⚠️ 这条 beat 不是"可选优化"而是**磁盘安全的兜底**: 收件人传一半关页面
        #    是最常见的结局, 没有它每次中断都留下 GB 级永久残留, 而 Docker 数据
        #    就躺在这台机器的 E 盘上 (E 盘剩 1.9 TB, 但"没人管"不等于"不会满")。
        #    与 drive 那份同频 (1h), 复用同一个清理窗口避免两次扫描。
        "file-request-upload-cleanup-hourly": {
            "task": (
                "app.services.file_request_upload_tasks"
                ".cleanup_file_request_uploads_task"
            ),
            "schedule": 3600.0,
        },
        # 2026-07-02 v2 PR6-P9: file_mentions 通知 30 天物理清除
        # 一刀切 (is_read 不分), 24h 调度对齐 task 垃圾桶节奏 (CLAUDE.md 2026-06-03 教训)
        "file-mention-cleanup-old": {
            "task": "app.services.file_mention_tasks.cleanup_old_mentions_task",
            "schedule": 86400.0,  # 每 24 小时扫描 (retention=30 天时误差 < 1.4%)
        },
        # 2026-07-20 W2 T3 P2-A: chat_share 过期主动清理 (24h Redis TTL 失效 PG 行兜底)
        # 对齐 file_mention 24h 调度频率 (chat_share 本身 24h 过期, 主动清理立即生效)
        "chat-share-cleanup-expired": {
            "task": "app.services.chat_share_tasks.cleanup_expired_chat_shares_task",
            "schedule": 86400.0,  # 每 24 小时扫描 (chat_share 24h 过期语义对齐)
        },
        # 2026-07-24 W68 第 7 批 B-1: Drive v2 PR10 协同编辑 Y.Doc snapshot 周期刷盘
        "drive-collab-flush-ydoc": {
            "task": "app.services.drive_collab_tasks.flush_ydoc_state_task",
            "schedule": 30.0,  # 每 30s 把活跃文档 Y.Doc snapshot 刷盘 (设计 doc §4.2)
        },
        # 2026-07-24 W68 第 7 批 B-1: Drive v2 PR10 op log 7 天压缩 (审计窗口外删除)
        "drive-collab-compress-op-logs": {
            "task": "app.services.drive_collab_tasks.compress_op_logs_task",
            "schedule": 24 * 3600.0,  # 每天一次 (设计 doc §4.2: 凌晨 03:00 语义, beat 用间隔近似)
        },
        # 2026-07-24 W68 第 12 批 B-1: Drive v2 PR14 历史评论 path 慢速回填
        # 凌晨 02:00 低峰跑 (与 drive_collab_compress_op_logs 02:00 错开 1h)
        "drive-comments-path-backfill-daily": {
            "task": "app.services.drive_comments_path_backfill_tasks.backfill_paths_task",
            "schedule": 24 * 3600.0,  # 每天 02:00 (beat 用 24h 间隔近似)
        },
        # 2026-07-27 W71 B-3: qa-bench auto_intake_rollback daily (派生新任务, 升级 scripts/auto_intake_rollback.py CLI)
        # 对齐 drive_cleanup / file_mention 24h 调度 (rollback_count 喂 KbMonitorView, knowledge API §rollback_count)
        "qa-bench-auto-intake-rollback-daily": {
            "task": "app.services.qa_bench_tasks.auto_intake_rollback_task",
            "schedule": 24 * 3600.0,  # 每天 04:00 (beat 用 24h 间隔近似)
        },
        # W86 mini-11 D fix P1-5: audit_log 90 天物理清除 (cleanup_old_logs 之前未注册)
        # 对齐 file_mention / chat_share 24h 调度 (audit_log 默认 retention=30 天)
        "cleanup-old-audit-logs-daily": {
            "task": "app.services.audit_service.cleanup_old_logs",
            "schedule": 24 * 3600.0,  # 每天 05:00 (beat 用 24h 间隔近似)
        },
        # W89 DERIVE-04: 恢复 W86 heartbeat；W87 grand-closure merge 曾误删注册。
        "analytics-heartbeat-every-5-min": {
            "task": "app.services.analytics_tasks.analytics_heartbeat",
            "schedule": 300.0,
        },
        # 2026-08-04 Batch D-4: 会议健康巡检
        "meeting-inspector-daily": {
            "task": "app.services.meeting_inspector.scan_meeting_health",
            "schedule": 6 * 3600.0,
        },
        # W100 +73: RAG auto-ingest pending files (knowledge.analysis_status='pending')
        # 每 1 小时扫描, 与 knowledge_polling_service 错开 (polling 是 analysis 流水线,
        # 本 task 显式走 ingestion 状态机 pending → ingesting → done | failed)
        "rag-auto-ingest-hourly": {
            "task": "app.services.rag_auto_ingest_service.auto_ingest_pending_files_task",
            "schedule": 3600.0,  # 每 1 小时
        },
        # W100 +74: 每日 03:00 聚合负面反馈 → knowledge_quarantine (Knowledge.meta JSONB)
        "rag-feedback-aggregate-daily": {
            "task": "app.services.rag_feedback_iteration_service.aggregate_feedback_daily_task",
            "schedule": 24 * 3600.0,  # 每天一次
        },
    },
)

# 2026-06-02 修复：autodiscover_tasks 默认 related_name='tasks'，会尝试 import
# {package}.tasks 子模块，但本项目任务直接在包内（如 post_meeting_tasks.py 不是
# tasks.py），autodiscover 静默失败导致 worker [tasks] 列表缺少任务。
# 改用显式 imports 配置，强制 worker 启动时 import 这些模块
celery_app.conf.imports = [
    "app.services.reminder_service",
    "app.services.post_meeting_tasks",
    "app.services.knowledge_evolution_tasks",
    "app.services.task_service",
    "app.services.orphan_meeting_cleanup",
    "app.services.meeting_auto_recovery",  # 2026-12-04 失败会议自动恢复（必须显式注册，否则 worker 静默丢弃）
    # 2026-12-05 卡住 run 的收割器。⚠️ 类 20.219：本模块定义了 @celery_app.task，
    # 不同时进本列表 ⇒ beat 派发会被 worker 以 "Received unregistered task" 静默丢弃，
    # 症状是"功能看着在、其实从未跑过、且不报任何错"（本仓已有 5 例同型）。
    "app.services.meeting_run_reaper",
    "app.services.agent_trace_tasks",  # 2026-06-12 可观测性
    "app.services.content_formatter_service",  # 2026-06-20 v28 step 18 异步重排
    "app.services.paper_layout_service",  # v28 step 105 vision 看整篇论文
    "app.services.embedding_recalc",  # v29 Qwen3-Embedding 全量重算
    "app.services.knowledge_service",  # 2026-06-29 修复 #257 异步分析
    "app.services.knowledge_polling_service",  # pending knowledge 每 5 分钟后台处理
    "app.services.chat_history_tasks",  # 2026-06-30 #043 Phase 7 软删除 30 天清理
    "app.services.drive_cleanup_tasks",  # 2026-07-01 课题组网盘 PR1 软删除 3 天清理
    "app.services.thumbnail_tasks",  # 2026-07-01 课题组网盘 PR5 缩略图生成
    "app.services.storage_tasks",  # 2026-07-01 课题组网盘 PR5 配额重算 + 分片 session 清理
    "app.services.drive_chunked_upload_tasks",  # W72 B-3 alembic 080 分片上传 24h 清理
    # 2026-11-09 外部收件分片 (Alembic 150) 过期 staging 清理。
    # ⚠️ 类 20.219 纪律逐字执行: 本模块定义了 @celery_app.task, 若不同时进本列表,
    #    beat 派发会被 worker 以 "Received unregistered task" **静默丢弃** ——
    #    本仓已有 4 例同型 (meeting_chunk / drive_index / auto_rag / rag_eval_runner),
    #    症状全是"功能看着在、其实从未跑过、且不报任何错"。部署后固定验证项:
    #    `celery inspect registered | grep file_request_upload`  + worker 日志
    #    grep -i unregistered 必须为空。
    "app.services.file_request_upload_tasks",
    "app.services.file_mention_tasks",  # 2026-07-02 v2 PR6-P9 通知 30 天清理
    "app.services.chat_share_tasks",  # 2026-07-20 W2 T3 P2-A 过期 share 清理
    "app.services.drive_collab_tasks",  # 2026-07-24 W68 第 7 批 B-1 Drive v2 PR10 协同编辑刷盘
    "app.services.drive_comments_path_backfill_tasks",  # 2026-07-24 W68 第 12 批 B-1 Drive v2 PR14 path 回填
    "app.services.qa_bench_tasks",  # 2026-07-27 W71 B-3 qa-bench 7 天 auto_intake_rollback Celery task
    "app.services.audit_service",  # W86 mini-11 D fix P1-5: cleanup_old_logs 注册 Celery beat
    # 2026-10-15 类 20.219 同源: beat (rag-eval-nightly-2am) 注册了
    # rag_eval_runner.run_nightly_evaluation, 但该模块既无 @celery_app.task
    # 也从未进本 imports 列表 → worker 以 "Received unregistered task" 静默丢弃,
    # 自 PR5 落盘起 nightly 评测一次都没跑过 (rag_eval_reports 全库 0 行)。
    "app.services.rag_eval_runner",  # PR5 W91 离线 RAG nightly 评测 (beat dispatch)
    "app.services.analytics_tasks",  # W89 DERIVE-04: 恢复检索质量数据源心跳注册
    "app.services.meeting_inspector",  # Batch D-4: 会议健康巡检
    "app.services.rag_auto_ingest_service",  # W100 +73: RAG 自动 ingestion 流水线
    "app.services.rag_feedback_iteration_service",  # W100 +74: 负面反馈聚合 quarantine
    "app.services.drive_ingest_tasks",  # 2026-09-05 网盘文件默认入库 (上传/版本更新自动 drive → kb)
    # 2026-10-08 会议 255 事故追查发现: 模块存在但未注册, 任务派发被 worker 静默丢弃
    # ("Received unregistered task of type ..."), 自 d1aa07adb 起每条新会议转录都没进
    # meeting_chunks 索引表 → 会议这一路的 RAG 检索实际为空 (chunk 落库本身不依赖 LLM,
    # 不受 MIMO 401 影响)。
    "app.services.meeting_chunk_service",  # WP1 会议转录 chunk 索引 (post_meeting 管线 dispatch)
    # 2026-10-09 类 20.219 同源第 2 例: drive_index_service 自 bd9c09bcf (2026-09-02)
    # 落盘起就从未进过本列表 → drive_service.create_file:594 的
    # index_drive_content_task.delay(knowledge.id) 被 worker 静默丢弃。
    # 存量后果不是"零 chunk"而是更隐蔽的脏数据: 注册缺失后 drive 原文始终没被解析,
    # 但 rag_auto_ingest_service (已注册, hourly beat) 不按 storage_mode 过滤,
    # 会把 drive 行的占位 content "[drive upload] <file_name>" 当正文切 chunk +
    # embedding, 于是检索命中的是 30 字符的占位串而非 PPT/PDF 真内容。
    # 修: 注册本模块 → drive 原文重新走 MinIO 下载 + 解析 + 分块 (幂等 DELETE 重插)。
    "app.services.drive_index_service",  # WP2 网盘文件内容索引 (drive_service.create_file dispatch)
    # 2026-10-09 类 20.219 同源第 3 例: auto_rag_tasks 自 W101 P2 落盘起就从未进过本列表 →
    # auto_rag_service.py:197 的 retrieve_and_cache_task.delay(...) 被 worker 静默丢弃
    # ("Received unregistered task of type ...")。任务创建/会议完成/知识库上传后的自动
    # 预检索缓存 (Redis) 从未真正建立, get_cached_auto_rag() 恒定返回 None。
    "app.services.auto_rag_tasks",  # W101 P2: Auto-RAG 后台检索 + Redis 缓存 (auto_rag_service dispatch)
]  # fmt: skip
# 保留 autodiscover_tasks 作 fallback（不传 related_name 让它能 import 主模块）
celery_app.autodiscover_tasks(
    [
        "app.services.reminder_service",
        "app.services.post_meeting_tasks",
        "app.services.knowledge_evolution_tasks",
        "app.services.task_service",
        "app.services.orphan_meeting_cleanup",
        "app.services.agent_trace_tasks",  # 2026-06-12
        "app.services.content_formatter_service",  # 2026-06-20 v28 step 18
        "app.services.paper_layout_service",  # v28 step 105
        "app.services.knowledge_service",  # 2026-06-29 修复 #257
        "app.services.knowledge_polling_service",  # pending knowledge 后台处理
        "app.services.chat_history_tasks",  # 2026-06-30 #043 Phase 7 软删除 30 天清理
        "app.services.drive_cleanup_tasks",  # 2026-07-01 课题组网盘 PR1 软删除 3 天清理
        "app.services.drive_chunked_upload_tasks",  # W72 B-3 alembic 080 分片上传清理
        "app.services.drive_collab_tasks",  # 2026-07-24 W68 第 7 批 B-1 Drive v2 PR10 协同编辑刷盘
        "app.services.drive_comments_path_backfill_tasks",  # 2026-07-24 W68 第 12 批 B-1 Drive v2 PR14 path 回填
        "app.services.qa_bench_tasks",  # 2026-07-27 W71 B-3 qa-bench 7 天 auto_intake_rollback Celery task
        "app.services.audit_service",  # W86 mini-11 D fix P1-5: cleanup_old_logs 注册
        "app.services.rag_eval_runner",  # 2026-10-15: nightly RAG 评测注册 (beat dispatch)
        "app.services.analytics_tasks",  # W89 DERIVE-04: 恢复检索质量数据源心跳注册
        "app.services.meeting_inspector",  # Batch D-4: 会议健康巡检
        "app.services.rag_auto_ingest_service",  # W100 +73: RAG 自动 ingestion
        "app.services.rag_feedback_iteration_service",  # W100 +74: 反馈聚合 quarantine
        "app.services.drive_ingest_tasks",  # 2026-09-05 网盘文件默认入库
    ],
    related_name=None,
)


# ── W87-H-1: Celery signal 接 contextvars ─────────────────────────
# (派工 v6 §5 反馈类 20.28: task_id 必 request_id 解耦注入)
# task_prerun: 入口设 task_id (worker 进程内单 task 生命周期)
# task_postrun: 出口重置 (防御性, ContextVar 在 worker 进程 thread-local 自动失效)
# 注意: Celery prefork worker 是多进程, 每 task 自带 ContextVar 上下文
# 信号不会跨进程泄漏 — 但同一进程内串行 task 间需确保 reset, 防止上一 task 的 task_id 污染


@signals.task_prerun.connect
def _task_prerun_set_task_id(sender=None, task_id=None, **kwargs):
    """Celery task 入口设 task_id contextvars."""
    set_task_id(task_id or sender.request.id if hasattr(sender, "request") else None)


@signals.task_postrun.connect
def _task_postrun_clear_task_id(sender=None, task_id=None, **kwargs):
    """Celery task 出口清 task_id (防御性, 防止 worker 进程内 task 间污染)."""
    # 用 token reset 需要保留, 但 set(None) 更直接 (worker 进程即将执行下一 task)
    set_task_id(None)
