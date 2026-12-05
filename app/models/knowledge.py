from sqlalchemy import Column, Integer, BigInteger, SmallInteger, String, Text, ARRAY, ForeignKey, Float, Boolean, DateTime, Index, CheckConstraint, event, text as sa_text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import relationship

from app.core.database import Base
from app.models.base import TimestampMixin
from app.models.types import HalfVector  # W-N-B 阶段 B.5: halfvec 量化 (Vector -> HalfVector)
from pgvector.sqlalchemy import Vector  # 2026-11-17: embedding_mm (1536d) 用 vector 类型


class Knowledge(Base, TimestampMixin):
    """知识库模型"""
    __tablename__ = "knowledge"

    id = Column(Integer, primary_key=True, index=True)
    title = Column(String(200), nullable=False)
    content = Column(Text, nullable=False)

    # 分类和标签
    category = Column(String(100))  # 预设分类（论文/方法/标准/综述/案例/FAQ/笔记/手册）
    topic = Column(String(200))  # 具体研究方向（如"臭氧气泡消毒动力学"）
    tags = Column(ARRAY(String))

    # 动态分析结果
    key_concepts = Column(ARRAY(String), nullable=True)     # LLM提取的核心概念
    related_topics = Column(ARRAY(String), nullable=True)   # LLM建议的关联主题
    knowledge_type = Column(String(50), nullable=True)      # 文献/方法/标准/综述/案例/报告/FAQ
    analysis_status = Column(String(20), default="pending") # pending/analyzing/done/failed
    auto_researched = Column(Boolean, default=False)        # 是否已触发自主研究
    quality_score = Column(Float, nullable=True)            # 内容质量评分 0-1
    needs_review = Column(Boolean, default=False)           # 是否需人工审阅（矛盾检测后标记）
    entities = Column(JSONB, nullable=True)                 # 实体三元组 [{subject, predicate, object, condition, confidence}]

    # 来源
    source = Column(String(500))  # 来源链接或文件路径
    source_type = Column(String(50))  # paper/notes/sop/manual/conversation/auto_research/auto_expansion/chat
    meta = Column(JSONB, nullable=True)  # #043: 自动拓展条目的 RichBlock 数据 + qa-bench 元信息

    # 文件上传
    file_path = Column(String(500), nullable=True)  # MinIO object_name
    file_name = Column(String(200), nullable=True)  # 原始文件名 (Agent 7 5th-wave 教训: 加 index 性能 + length 约束)
    file_type = Column(String(200), nullable=True)  # MIME 类型
    summary = Column(Text, nullable=True)  # LLM 生成的摘要
    formatted_content = Column(Text, nullable=True)  # AI 排版后的 Markdown 内容

    # ==================== Agent 7 5th-wave 5-file-name 索引 + 长度约束 2026-07-23 ====================
    # 5th-wave 教训:
    # - 5 file_name 字段在 v2 网盘 PR4+ 后成为高频查询维度 (file_name LIKE '%xxx%')
    # - 5th-wave runner 集成 grayscale=100 + AUTO_KB_INTAKE=true 污染 KB 表
    #   → file_name 含超长 1KB 字符串 (MinIO metadata 反射) 拖慢查询
    # - 加 index 优化 LIKE 前缀查询 + length CHECK 防超长污染
    #
    # 设计:
    # 1. ix_knowledge_file_name btree 索引 (覆盖 file_name IS NOT NULL 部分行, 与 storage_mode 联合)
    # 2. CheckConstraint length(file_name) <= 200 (匹配 String(200), 防止 INSERT 超长数据)
    #
    # 不写 alembic 迁移 (W62 锚点范式: 0 production code 改动铁律沿用):
    # - 现有数据无超长 (psql 验证 max=180 chars)
    # - 新增 index 在新部署自动生效 (Base.metadata.create_all)
    # ==================== /Agent 7 5th-wave 索引 ====================

    # 向量嵌入 (pgvector Vector(1024), v29 Qwen3-Embedding-0.6B, A/B baseline 验证完成)
    embedding = Column(HalfVector(1024), nullable=True)  # W-N-B 阶段 B.5: float32 -> float16

    # 2026-11-17: 切 embedding_mm (1536d, MiniMax embo-01) — DB 为 vector(1536) (迁移 153);
    # 旧 halfvec(1024) 列冻结保留为回滚, 不再写入。新列统一用 vector (非 halfvec), 见迁移 153。
    embedding_mm = Column(Vector(1536), nullable=True)

    # W-N-C 阶段 C.2: embedding 后端版本标记 (qwen3-0.6b | bge-m3 灰度)
    # nullable=False + server_default="qwen3-0.6b" 兼容历史全部行
    # 灰度切换时: WHERE embedding_model_version = 'qwen3-0.6b' 选行重 embed
    # 2026-11-17: 默认值改 embo-01 (云端口径); 迁移 154 同步了 server_default 与存量行
    embedding_model_version = Column(
        String(32), nullable=False, server_default="embo-01", index=True
    )

    # 创建者 (2026-09 单一团队空间: 纯溯源字段, 不再参与权限判定;
    # 删成员前经 app/services/drive_ownership.reassign_member_rows 转给锚点成员)
    created_by = Column(Integer, ForeignKey("members.id"))

    # ==================== 课题组网盘 (Lab Group Drive) 2026-07-01 ====================
    # storage_mode: kb (传统 KB 卡片) | drive (网盘原始文件，不入 embedding 索引)
    # visibility: private | team | public — 2026-09 单一团队空间: drive 行 private
    # 概念退役 (create_file 收口点强制 team + alembic 133 回填存量), 列保留兼容历史
    # folder_id: NULL = 顶级目录，指向 folders.id (Folders 表自引用 parent_id)
    # deleted_at: 软删除时间戳，NULL = 活跃，Celery beat 3 天后物理删除
    storage_mode = Column(String(16), nullable=False, server_default="kb", index=True)
    folder_id = Column(Integer, ForeignKey("folders.id", ondelete="SET NULL"), nullable=True, index=True)
    # 2026-11-10: 外部收件来源请求 (文件请求详情页"收到的文件"据此过滤)。
    # 之前只能靠 content 里的 `[file_request] token=xxxxxxxx***` 标记猜归属 ——
    # 那是"注释当数据", 改文案即失效 (类 20.225); 这里落成真列。
    file_request_id = Column(
        Integer,
        ForeignKey("file_requests.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    visibility = Column(String(16), nullable=False, server_default="team", index=True)
    deleted_at = Column(DateTime, nullable=True, index=True)
    # W72 B-3 trash 收口: 软删瞬间快照原目录。故意不设 FK，父目录被物理删除后
    # 仍保留审计值；恢复时仅在目录仍存在且可用时放回，否则回退根目录。
    original_parent_id = Column(Integer, nullable=True)
    original_path = Column(String(1000), nullable=True)
    # ==================== /课题组网盘 ====================

    # ==================== PR2.7 分享链接 + 下载计数 2026-07-01 ====================
    download_count = Column(Integer, nullable=False, server_default="0")   # 原子计数
    share_token = Column(String(32), nullable=True)                         # 公开分享 token
    share_expires_at = Column(DateTime, nullable=True)                       # 到期时间
    # ==================== /PR2.7 ====================

    # ==================== v2 PR1 分享链接提取码 2026-07-01 ====================
    # SHA256 hex hash (64 chars). NULL = 无提取码（公开分享），非 NULL = 必填密码访问。
    share_password = Column(String(64), nullable=True)
    # ==================== /v2 PR1 ====================

    # ==================== v2 PR2 收藏星标 2026-07-01 ====================
    # is_starred: 用户收藏标记 (True=收藏, False=普通)
    # starred_at: 收藏时间 (用于 sort by starred_at desc; 取消收藏时重置为 NULL)
    # 索引: ix_knowledge_starred (partial WHERE is_starred = true, alembic 043)
    is_starred = Column(Boolean, nullable=False, server_default="false")
    starred_at = Column(DateTime, nullable=True)
    # ==================== /v2 PR2 ====================

    # ==================== v2 PR6-P19 团队共享盘隔离 2026-07-11 ====================
    # is_team_shared: 【2026-09 单一团队空间: 退役, 服务端恒 True】
    #   历史语义 (用户上传时所在视图 personal/team 决定 list 隔离) 已废除:
    #   - create_file / create_instant_upload / complete_chunked_upload 恒写 True
    #   - 存量行由 alembic 133_single_team_workspace 回填 true
    #   - list API 的 view=personal|team|all 继续接受但不再按本列过滤
    #   列保留 (partial 索引 ix_knowledge_team_shared 亦保留), 未来另立 PR 删列。
    # 索引: ix_knowledge_team_shared (partial WHERE deleted_at IS NULL AND is_team_shared = true, alembic 058)
    is_team_shared = Column(Boolean, nullable=False, server_default="false")
    # ==================== /v2 PR6-P19 ====================

    # ==================== v2 PR4 秒传 + 版本历史 2026-07-01 ====================
    # file_size: 文件字节大小（之前硬编码 0, 044 后真值; dedup_saved_bytes 计算 + UI 显示用）
    # file_hash: MD5/SHA256 hex hash (64 chars); 部分索引 WHERE deleted_at IS NULL AND storage_mode='drive'
    # is_latest: 当前活跃版本标记 (True=显示给用户的最新版本); 多版本时旧行 = False
    # parent_version_id: 父版本 ID (Self FK ON DELETE SET NULL); 同一文件多版本时记录历史链
    # version_number: 版本号 (v1 / v2 / v3...); 新上传默认 1, 创建版本时 +1
    file_size = Column(BigInteger, nullable=True)
    file_hash = Column(String(64), nullable=True)
    is_latest = Column(Boolean, nullable=False, server_default="true")
    parent_version_id = Column(Integer, ForeignKey("knowledge.id", ondelete="SET NULL"), nullable=True)
    version_number = Column(Integer, nullable=False, server_default="1")
    # ==================== /v2 PR4 ====================

    # ==================== v2 PR5 缩略图字段 2026-07-01 ====================
    # thumbnail_path: MinIO object_name (thumbnails/{file_id}.jpg), NULL = 未生成
    # thumbnail_status: pending | ready | failed | skipped
    #   唯一所有者 = app/services/thumbnail_state.py；形状不变量与 DB CHECK 见 alembic 161。
    # thumbnail_generated_at: 生成完成时间戳
    # 部分索引: ix_knowledge_thumb_pending (WHERE status='pending' AND storage_mode='drive')
    thumbnail_path = Column(String(500), nullable=True)
    thumbnail_status = Column(String(16), nullable=False, server_default="pending")
    thumbnail_generated_at = Column(DateTime, nullable=True)
    # ==================== /v2 PR5 ====================

    # ==================== v2 PR17 文件秒传审计 2026-07-24 (W68 第 14 批 B-1) ====================
    # 秒传本身走 file_hash (已有列 + ix_knowledge_file_hash 部分索引). 这 2 列纯审计:
    # drive_dedupe_count: 该 file 被秒传命中的累计次数 (每次命中 mark_dedupe_hit +1)
    # drive_dedupe_first_hit_at: 首次被秒传命中的时间戳 (分析热点文件)
    # alembic 078_drive_dedupe_audit (down=076_drive_comments_path_backfill)
    drive_dedupe_count = Column(Integer, nullable=False, server_default="0")
    drive_dedupe_first_hit_at = Column(DateTime, nullable=True)
    # ==================== /v2 PR17 ====================

    def __repr__(self):
        return f"<Knowledge(id={self.id}, title='{self.title}', storage_mode='{self.storage_mode}')>"

    # ==================== PR3 W89 +6 PG 全文索引 (tsvector + trigram) 2026-07-30 ====================
    # search_text: text, 缓存 token 化文本 (knowledge_service 钩子写入)
    # content_tsvector: GENERATED ALWAYS AS (to_tsvector('simple', coalesce(search_text, ''))) STORED
    #   SQLAlchemy 不必显式声明 GENERATED 列, alembic 089 已加; ORM 仅在 SELECT 时透传
    #   (knowledge_service 不直接 ORM 写 content_tsvector, 由 PG 触发器自动算)
    # 列长度约束: ck_knowledge_search_text_len (alembic 089) 限制 ≤ 6000 字符
    search_text = Column(Text, nullable=True)
    # ==================== /PR3 W89 +6 ====================

    # ==================== 多模态子表: 必须在此声明 (2026-10-11) ====================
    # 原来这两条是 KnowledgeImage / KnowledgeExtraction 上用 backref="images" 自动
    # 生成的。SQLAlchemy 删父行时, 若 ORM 在**父侧**认得这条一对多且没设
    # passive_deletes, 就发 `UPDATE 子表 SET knowledge_id=NULL` 让 DB 级联靠边站;
    # 而 knowledge_images.knowledge_id / knowledge_extractions.knowledge_id 都是
    # NOT NULL + FK ON DELETE CASCADE ⇒ 撞 NOT NULL:
    #   NotNullViolationError: null value in column "knowledge_id" ...
    # 2026-10-11 实测炸点: DriveService.permanent_delete / permanent_delete_batch
    # 删「网盘文件 + 其 KB 孪生」时, 孪生挂着图片就抛, 而批量是**单事务** ⇒
    # 用户选 8 个点「彻底删除」→ 整批 0 删除, 前端红 toast「物理删除失败」。
    #
    # ⚠️ passive_deletes 必须**父子两侧都**加: 加在本侧(父)、加在子侧、
    #    写在 backref() 里, 三种写法单独用都无效, backref() 那种还会**静默丢弃**。
    #    隔离库 scratch_kbcascade + 本仓真实孪生 2818 实测:
    #      仅子侧 relationship(passive_deletes=True)  → 父侧读出 False → 仍 FAIL
    #      backref=backref("images", passive_deletes=True) → 父侧 False → 仍 FAIL
    #      仅本处(父侧) passive_deletes=True            → 父侧 True → **仍 FAIL**
    #          (父侧 OneToManyDP 跳过了, 但子侧 ManyToOneDP.presort_deletes
    #           照旧置空 FK —— dependency.py:1039 `if not self.passive_deletes:`)
    #      父子两侧都 passive_deletes=True + back_populates → OK, 子行归 0
    #    ⇒ 本处与 knowledge_multimodal.py 的两侧声明必须成对出现, 不可只改一边。
    #
    # ⚠️ 为什么不用 cascade="all, delete-orphan" 逐行删: (a) 20 张图 = 20 次往返;
    #    (b) delete-orphan 语义是"子行一旦解除关联即删除", 而 _reset_multimodal_data
    #    一类重组逻辑会重连子行, 爆炸半径远大于本 bug。DB 层 CASCADE 已实测存在
    #    (information_schema.referential_constraints, 两表 delete_rule 均 CASCADE),
    #    让 DB 负责是与真实 schema 一致的最小改法。
    #
    # ⚠️ 未纳入: KnowledgePageTranscript 同样 NOT NULL + CASCADE, 但它那条
    #    relationship 没有 backref ⇒ 父侧无该关系 ⇒ ORM 不发 UPDATE, DB 级联
    #    已生效 (隔离库同型实测 DELETE OK / 子行归 0), 故无需改动。
    images = relationship(
        "KnowledgeImage", back_populates="knowledge", passive_deletes=True,
    )
    extractions = relationship(
        "KnowledgeExtraction", back_populates="knowledge", passive_deletes=True,
    )
    # ==================== 多模态子表: 必须在此声明 (2026-10-11) ====================

    # Agent 7 5th-wave 5-file-name 索引 + 长度约束 (table-level)
    __table_args__ = (
        Index(
            "ix_knowledge_file_name_storage",
            "file_name", "storage_mode",
            postgresql_where=(Column("deleted_at").is_(None)),
        ),
        CheckConstraint(
            "file_name IS NULL OR length(file_name) <= 200",
            name="ck_knowledge_file_name_length",
        ),
    )

    # ==================== 缩略图不变量钩子（2026-12-05） ====================
    # `pending` 只属于 drive 行（kb 行永远不会有缩略图，却靠列的 server_default 落成
    # `pending` ⇒ 状态字段在说谎）。策略在唯一所有者 `app/services/thumbnail_state.py`，
    # 这里只负责**保证钩子一定被注册** —— 2026-12-05 实测：若把监听器注册在所有者模块里，
    # 只导入模型时监听器是 0 个，而 API / Celery / 测试库（create_all，无 DB 触发器）
    # 都不保证导入所有者。
    #
    # ⚠️ 用**函数内延迟 import**，不在模块级导入服务层：
    #   ① 模型层反向依赖服务层现状是 0 例，且 `alembic/env.py` 会 `import app.models`；
    #   ② 所有者模块 import 本模型 ⇒ 模块级互相导入会成环（`import app.services.thumbnail_state`
    #      会先触发 `app.models` 包初始化，再回到尚未执行完的自身 ⇒ ImportError）。
    # 策略函数只在 flush 时被调用，那时两个模块都已完整加载。
    @staticmethod
    def _thumbnail_pending_guard(mapper, connection, target, *, is_insert: bool) -> None:
        from app.services.thumbnail_state import enforce_pending_only_for_drive

        enforce_pending_only_for_drive(target, is_insert=is_insert)


def _thumbnail_guard_before_insert(mapper, connection, target):
    Knowledge._thumbnail_pending_guard(mapper, connection, target, is_insert=True)


def _thumbnail_guard_before_update(mapper, connection, target):
    Knowledge._thumbnail_pending_guard(mapper, connection, target, is_insert=False)


# 类体**全部**执行完（列、relationship、__table_args__ 都已就位）才注册。
# ⚠️ 用具名模块级函数而不是 lambda：mapper 级事件不接受 `name=` 关键字
# （2026-12-05 实测 `TypeError: base_listen() got an unexpected keyword argument 'name'`），
# 而具名函数可被 `event.contains` / `event.remove` 按引用识别与摘除。
event.listen(Knowledge, "before_insert", _thumbnail_guard_before_insert)
event.listen(Knowledge, "before_update", _thumbnail_guard_before_update)
# ==================== /缩略图不变量钩子 ====================


class KnowledgeRelation(Base, TimestampMixin):
    """知识条目之间的关联关系"""
    __tablename__ = "knowledge_relations"

    id = Column(Integer, primary_key=True, index=True)
    source_id = Column(Integer, ForeignKey("knowledge.id", ondelete="CASCADE"), nullable=False)
    target_id = Column(Integer, ForeignKey("knowledge.id", ondelete="CASCADE"), nullable=False)
    relation_type = Column(String(30))    # similar/supplements/contradicts/cites/extends/prerequisite
    score = Column(Float, default=0.5)    # 关联强度 0-1
    reason = Column(String(500))          # 关联原因
    created_by = Column(String(20), default="auto")  # auto/manual/llm


class KnowledgeGap(Base, TimestampMixin):
    """知识空白记录 — QA 引擎检测到的知识缺失"""
    __tablename__ = "knowledge_gaps"

    id = Column(Integer, primary_key=True, index=True)
    query = Column(Text, nullable=False)          # 触发空白的用户问题
    area = Column(String(200), nullable=True)     # 空白领域
    filled = Column(Boolean, default=False)       # 是否已填补
    filled_at = Column(String, nullable=True)     # 填补时间
    knowledge_ids = Column(ARRAY(Integer), default=[])  # 填补时入库的知识条目 ID


class RAGEvaluation(Base, TimestampMixin):
    """RAG 评估记录 — 质量监控"""
    __tablename__ = "rag_evaluations"

    id = Column(Integer, primary_key=True, index=True)
    query = Column(Text, nullable=False)          # 用户问题
    answer = Column(Text, nullable=True)          # 生成的回答
    context = Column(Text, nullable=True)         # 检索到的上下文
    faithfulness = Column(Float, nullable=True)   # 回答是否基于检索结果
    answer_relevancy = Column(Float, nullable=True)  # 回答是否切题
    context_precision = Column(Float, nullable=True)  # 检索结果排序是否合理
    context_recall = Column(Float, nullable=True)     # 是否检索到了所有相关信息


class KnowledgeVersion(Base):
    """文件版本历史明细 (v2 PR4 引入)

    与 Knowledge (file_size/file_hash/is_latest/version_number) 配套:
    - knowledge 行的 is_latest=True 是当前用户看到的"活版本"
    - 每次 create_version() 会:
      1. 把旧 is_latest 翻 False (Knowledge 行保留, 历史可追溯)
      2. 新建一行 Knowledge (is_latest=True, version_number+=1, parent_version_id=旧.id)
      3. 在 knowledge_versions 写一条明细 (file_hash + file_size + uploaded_by + change_note)

    恢复版本 = create_version 同流程, 但从历史 object_name 重新 copy_object 取得数据
    ON DELETE CASCADE: 删 file 行 (is_latest=True) 时, 所有历史版本明细自动清
    """
    __tablename__ = "knowledge_versions"

    id = Column(Integer, primary_key=True, index=True)
    file_id = Column(Integer, ForeignKey("knowledge.id", ondelete="CASCADE"), nullable=False, index=True)
    version_number = Column(Integer, nullable=False)
    file_hash = Column(String(64), nullable=False)
    file_size = Column(BigInteger, nullable=False)
    uploaded_by = Column(Integer, ForeignKey("members.id"), nullable=False)
    change_note = Column(Text, nullable=True)
    created_at = Column(DateTime, nullable=False, server_default="now()")


class ChunkedUploadSession(Base):
    """分片上传 + 断点续传 session (v2 PR5 引入)

    设计原则 (简化版, 不走 S3 真分片 API):
    - 前端把大文件切成 N 个 chunk (默认 5MB/chunk), 顺序 POST /files/upload/chunk/{idx}
    - 每个 chunk 完整写入 MinIO 的临时 staging object (upload_id/chunk_{idx})
    - /complete 把所有 chunks 顺序拼接 → 最终 object_name → 创建 Knowledge 行
    - /abort 删除 staging object 和 session

    断点续传:
    - 前端 reload 页面 / 切换网络 → 从 localStorage 读 upload_id → GET /files/upload/{id}
    - 端点返 { uploaded_chunks: [0,1,3], total_chunks: 5 } → 前端跳 4 和 2 重传
    - 服务端按需从已上传 chunks 拼接到当前位置

    字段:
    - id: uuid hex (32 chars), upload_id
    - uploaded_chunks: 已成功上传的 chunk 索引列表 (ARRAY)
    - status: active | completed | aborted | expired
    - expires_at: 24h 后, Celery beat 清理
    """
    __tablename__ = "chunked_upload_sessions"

    id = Column(String(32), primary_key=True)
    user_id = Column(Integer, ForeignKey("members.id", ondelete="CASCADE"), nullable=False, index=True)
    file_name = Column(String(500), nullable=False)
    file_size = Column(BigInteger, nullable=False)
    file_hash = Column(String(64), nullable=True)
    folder_id = Column(Integer, nullable=True)
    visibility = Column(String(16), nullable=False, server_default="team")
    total_chunks = Column(Integer, nullable=False)
    uploaded_chunks = Column(ARRAY(Integer), nullable=False, server_default="{}")
    status = Column(String(16), nullable=False, server_default="active")
    object_name = Column(String(500), nullable=True)
    created_at = Column(DateTime, nullable=False, server_default="now()")
    expires_at = Column(DateTime, nullable=False)
    completed_at = Column(DateTime, nullable=True)

    def __repr__(self):
        return f"<ChunkedUploadSession(id='{self.id[:8]}...', user_id={self.user_id}, status='{self.status}', chunks={len(self.uploaded_chunks or [])}/{self.total_chunks})>"


class FileMention(Base):
    """v2 PR6: @ 提醒 (mention notifications)

    - mentioned_user_id: 被 @ 的人 (受提醒者)
    - mentioned_by: 触发提醒的人 (NULL = 系统, 例如定时清理通知)
    - context: 触发场景 ('comment' | 'share' | 'mention' | 'version_restore')
    - is_read: 未读/已读 (前端 NotificationBell 红点)
    - read_at: 已读时间

    生命周期:
    - 写: drive_service 在评论/分享/上传时同步插入
    - 读: GET /notifications?unread_only=true
    - 删除: 已读后保留 30 天, Celery beat 清理
    """
    __tablename__ = "file_mentions"

    id = Column(BigInteger, primary_key=True, index=True)
    file_id = Column(Integer, ForeignKey("knowledge.id", ondelete="CASCADE"), nullable=False)
    mentioned_user_id = Column(Integer, ForeignKey("members.id", ondelete="CASCADE"), nullable=False)
    mentioned_by = Column(Integer, ForeignKey("members.id", ondelete="SET NULL"), nullable=True)
    context = Column(String(500), nullable=True)
    is_read = Column(Boolean, nullable=False, server_default="false")
    read_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, nullable=False, server_default="now()")
    # v2 PR6-P7: 5s dedup 合并计数 (default 1, dedup 命中 +1)
    repeated_count = Column(Integer, nullable=False, server_default="1")
    # v2 PR6-P8: rich title/body (推送服务 metadata 增强)
    # NULL = 历史数据, 走实时拼 fallback (notification_service._build_title_body_fallback)
    title = Column(String(200), nullable=True)
    body = Column(Text, nullable=True)
    # file_type 缓存 (创建时从 Knowledge 取, 避免后续 list_notifications N+1)
    file_type = Column(String(50), nullable=True)

    def __repr__(self):
        return f"<FileMention(id={self.id}, file_id={self.file_id}, mentioned_user_id={self.mentioned_user_id}, is_read={self.is_read}, repeated_count={self.repeated_count}, title='{self.title}')>"


class ActivityEvent(Base):
    """v2 PR6: 活动动态流 (audit trail for drive changes)

    - actor_id: 触发动作的人 (NULL = 系统清理)
    - action: upload | rename | move | delete | restore | share | version_restore | comment | mention | star
    - target_type: file | folder | comment
    - target_id: 对应目标 id
    - target_name: 冗余存名字 (目标删除后仍能展示)
    - metadata: JSONB, action 特定的额外信息 (例如 mention 列表 / old_value / new_value)

    用途:
    - /drive/activity 时间线 (按 created_at desc)
    - /admin/audit 安全审计
    - 个人主页 '最近活动'
    """
    __tablename__ = "activity_events"

    id = Column(BigInteger, primary_key=True, index=True)
    actor_id = Column(Integer, ForeignKey("members.id", ondelete="SET NULL"), nullable=True)
    action = Column(String(50), nullable=False)
    target_type = Column(String(20), nullable=False)
    target_id = Column(Integer, nullable=True)
    target_name = Column(String(500), nullable=True)
    meta_data = Column("metadata", JSONB, nullable=True)  # 'metadata' PG 列名, Python attr 改名避开 SQLAlchemy reserved
    created_at = Column(DateTime, nullable=False, server_default="now()")

    def __repr__(self):
        return f"<ActivityEvent(id={self.id}, actor_id={self.actor_id}, action='{self.action}', target_type='{self.target_type}', target_id={self.target_id})>"


class FileComment(Base):
    """v2 PR6: 文件评论 (collaboration comments on drive files)

    - user_id: 评论者
    - content: 评论内容 (纯文本,前端 Markdown 渲染)
    - mentions: ARRAY 冗余存 user_id 列表 (前端 O(1) 显示 '王天志 提到 你')
    - parent_comment_id: 自引用 FK, NULL = 顶层评论 (v2 PR6-P5 threading)
    - thread_depth: 0/1/2 (顶层/回复/回复的回复), MAX_DEPTH=3 (v2 PR6-P5)
    - reply_count: 冗余存, 加快 tree list 渲染 (v2 PR6-P5)

    关联:
    - file_id → knowledge.id (CASCADE)
    - user_id → members.id (SET NULL = 用户注销保留评论)
    - parent_comment_id → file_comments.id (CASCADE, 子评论随父删)
    """
    __tablename__ = "file_comments"

    id = Column(Integer, primary_key=True, index=True)
    file_id = Column(Integer, ForeignKey("knowledge.id", ondelete="CASCADE"), nullable=False)
    user_id = Column(Integer, ForeignKey("members.id", ondelete="SET NULL"), nullable=True)
    content = Column(Text, nullable=False)
    mentions = Column(ARRAY(Integer), nullable=True)
    parent_comment_id = Column(
        BigInteger, ForeignKey("file_comments.id", ondelete="CASCADE"), nullable=True, index=True,
    )
    thread_depth = Column(SmallInteger, nullable=False, server_default="0")
    reply_count = Column(Integer, nullable=False, server_default="0")
    created_at = Column(DateTime, nullable=False, server_default="now()")

    def __repr__(self):
        return (
            f"<FileComment(id={self.id}, file_id={self.file_id}, user_id={self.user_id}, "
            f"parent_id={self.parent_comment_id}, depth={self.thread_depth})>"
        )


class FileRequest(Base):
    """v2 PR7: 文件请求 (Dropbox 招牌 '文件请求' 收作业场景)

    - token: 32 字符随机公开 token (URL 不暴露内部 id, 防枚举)
    - target_folder_id: 提交文件落到哪个文件夹 (NULL = 创建者根目录)
    - allowed_extensions ARRAY: 限制文件类型 ('pdf','docx',...), NULL = 不限
    - require_uploader_name: true=必填姓名 / false=可选 (匿名提交)
    - max_file_size_mb: 单文件大小上限 (NULL = 不限)
    - submission_count: 已成功提交数 (每次 submit +1)
    - is_active: false=手动关闭 / expires_at 过期后失效

    公开访问流程 (无 JWT):
      POST /api/v1/file-requests/{token}/submit  (multipart + uploader_name)

    关联:
      - created_by → members.id (RESTRICT, 不能删创建者后丢文件请求)
      - target_folder_id → folders.id (SET NULL, 文件夹删了文件请求保留)
    """
    __tablename__ = "file_requests"

    id = Column(Integer, primary_key=True, index=True)
    token = Column(String(32), nullable=False, unique=True, index=True)
    title = Column(String(200), nullable=False)
    description = Column(Text, nullable=True)
    target_folder_id = Column(Integer, ForeignKey("folders.id", ondelete="SET NULL"), nullable=True)
    created_by = Column(Integer, ForeignKey("members.id", ondelete="RESTRICT"), nullable=False, index=True)
    expires_at = Column(DateTime, nullable=True)
    allowed_extensions = Column(ARRAY(String), nullable=True)
    require_uploader_name = Column(Boolean, nullable=False, server_default="true")
    max_file_size_mb = Column(Integer, nullable=True)
    submission_count = Column(Integer, nullable=False, server_default="0")
    is_active = Column(Boolean, nullable=False, server_default="true")

    # ── 安全闸 (alembic 150, 2026-11-09 10GB 外部收件立项) ───────────────────
    # ⚠️ 这三道闸是**匿名写端点的前置条件**, 不是优化: 原先只有一个自增的
    #    submission_count 而没有上限, 也没有总量闸 ⇒ token 一外泄, 任何人都能
    #    无限灌本机磁盘 (Docker 全在这台 PC 上)。
    max_submissions = Column(Integer, nullable=True)      # NULL = 不限 (创建端点默认给值)
    max_total_bytes = Column(BigInteger, nullable=True)   # 本请求累计占盘上限
    used_bytes = Column(BigInteger, nullable=False, server_default="0")
    auto_close_on_limit = Column(Boolean, nullable=False, server_default="true")
    # ⚠️ 2026-11-10: 原写 server_default="now()" (裸字符串) ⇒ PG 把 DEFAULT 'now()'
    #    字面量在建表时刻求值成**冻结常量**, 全表任何行的时间戳都=建表日
    #    (生产实锤: 11-09 新建链接显示 07-01, 迁移 151 修复)。
    #    必须 text() 包裹才是活函数 —— 类 20.184 的第一次生产事故。
    #    ⚠️ 这里的 now() 是 DB 会话时区 (UTC) 的 now; 展示层负责转北京时间,
    #       不要在这里改成本地时间 (统一 UTC 存储是本仓铁律, 类 20.221)。
    created_at = Column(DateTime, nullable=False, server_default=sa_text("now()"))
    updated_at = Column(DateTime, nullable=False, server_default=sa_text("now()"))

    def __repr__(self):
        return f"<FileRequest(id={self.id}, title='{self.title[:30]}', submissions={self.submission_count}, active={self.is_active})>"


class AuditLog(Base):
    """v2 PR7: 完整安全审计 (谁在什么时候做了什么)

    数据来源:
      - RequestLoggingMiddleware: 自动记录所有 /api/v1/* 调用
      - 服务层显式 log: 高敏感操作 (share-link 创建, visibility 改, 文件请求创建/submit)

    字段:
      - user_id: 登录用户 (NULL = 匿名, 如 /r/:token 公开提交)
      - ip_address: 客户端 IP (via X-Forwarded-For 或 request.client.host)
      - user_agent: 浏览器 UA (string, 用于审计浏览器版本)
      - method+path: HTTP 方法 + 路径 (token 查询参数已脱敏)
      - action: 标准化动作 ('read'| 'write'| 'delete'| 'login'| 'share'| ...)
      - resource_type+id: 受影响资源 ('file:42' | 'folder:7' | 'comment:99' | NULL)
      - status_code+duration_ms: HTTP 响应状态 + 耗时 (运维质量)
      - metadata JSONB: 动作特定扩展数据 (重命名 old/new name, 删除前 file 名, ...)

    生命周期:
      - 写: 同步写 (audit 必须可靠, 不能丢)
      - 读: GET /api/v1/admin/audit (admin only) + 30 天保留 (Celery beat)
    """
    __tablename__ = "audit_log"

    id = Column(BigInteger, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("members.id", ondelete="SET NULL"), nullable=True, index=True)
    ip_address = Column(String(45), nullable=True, index=True)  # IPv6 max 45
    user_agent = Column(Text, nullable=True)
    method = Column(String(10), nullable=False, index=True)
    path = Column(String(500), nullable=False, index=True)
    action = Column(String(50), nullable=False, index=True)
    resource_type = Column(String(20), nullable=True)
    resource_id = Column(String(50), nullable=True)
    status_code = Column(Integer, nullable=True)
    duration_ms = Column(Integer, nullable=True)
    meta_data = Column(JSONB, nullable=True)  # alembic 048 列名 = meta_data (与 ORM attr 统一, 不要 metadata 重名)
    created_at = Column(DateTime, nullable=False, server_default="now()", index=True)

    __table_args__ = (
        Index("ix_audit_log_user_action_time", "user_id", "action", "created_at"),
        Index("ix_audit_log_action_time", "action", "created_at"),
    )

    def __repr__(self):
        return f"<AuditLog(id={self.id}, action='{self.action}', user_id={self.user_id}, status={self.status_code})>"
