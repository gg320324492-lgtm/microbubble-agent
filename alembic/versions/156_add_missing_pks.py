"""补齐 57 张表的主键约束 (2026-12-04 底层重写).

背景：生产库 226 张表里只有 11 张有主键，而 **ORM 模型声明了 65 张表有主键**
⇒ **57 张表是「ORM 声明 primary_key=True 但数据库没有任何主键约束」**。
后果（类 20.256）：
  * id 可能重复 —— 没有任何唯一性保证；
  * 外键无法引用这些表 —— 全库只有 6 个外键，级联删除只能靠应用层；
  * ORM 的 identity map / session.merge() 依赖主键，语义不可靠；
  * `INSERT ... ON CONFLICT` 无法使用。

根因：`scripts/dump_prod_to_fixture.sh` 用 `pg_dump --data-only` 导出，
`--data-only` **不含 schema** ⇒ 恢复即丢全部约束（PK / FK / unique）。

实测前置条件（2026-12-04）：57 张表**全部无 NULL、无重复 id** ⇒ 可安全加约束。
最大表 `search_logs` 43517 行，索引构建为秒级，不需要 CONCURRENTLY。

实现纪律（类 20.256 ②③）：
  * 一律写成 alembic 迁移（幂等 + 可重放），**不写手工 ALTER**；
  * **表/列清单硬编码** —— 迁移不可依赖运行时的 ORM 元数据
    （否则 ORM 一改，迁移行为就变，违反迁移不可变原则）；
  * 前置条件（NULL / 重复）不满足时 **raise 而不是静默跳过**。

revision: 156_add_missing_pks (≤32 字符)
down_revision: 155_chunk_mm_and_indexes
"""
from alembic import op
import sqlalchemy as sa

revision = "156_add_missing_pks"
down_revision = "155_chunk_mm_and_indexes"
branch_labels = None
depends_on = None

# (表名, 主键列名) —— 2026-12-04 由 ORM 元数据与 DB 实况对比得出，全部单列主键。
# 硬编码而非运行时读 ORM：迁移必须可重放且行为不随代码漂移。
MISSING_PKS = [
    ("chat_messages", "id"),
    ("chat_session_attached_documents", "id"),
    ("chat_sessions", "id"),
    ("chat_shares", "id"),
    ("chunked_upload_sessions", "id"),
    ("commercial_invoices", "invoice_id"),
    ("commercial_licenses", "license_key_hash"),
    ("commercial_plans", "plan_code"),
    ("commercial_subscriptions", "subscription_id"),
    ("commercial_tenants", "tenant_id"),
    ("commercial_usage_records", "id"),
    ("drive_chunked_uploads", "id"),
    ("drive_comments", "id"),
    ("drive_doc_op_logs", "id"),
    ("drive_documents", "id"),
    ("drive_file_stars", "id"),
    ("drive_file_versions", "id"),
    ("drive_folder_members", "id"),
    ("drive_folder_shares", "id"),
    ("drive_folder_stars", "id"),
    ("drive_notification_dedup", "id"),
    ("drive_reactions", "id"),
    ("drive_version_tags", "id"),
    ("entity_co_occurrence", "id"),
    ("feedback", "id"),
    ("file_comments", "id"),
    ("file_mentions", "id"),
    ("folders", "id"),
    ("kg_entities", "id"),
    ("knowledge_chunks", "id"),
    ("knowledge_entities", "id"),
    ("knowledge_extractions", "id"),
    ("knowledge_gaps", "id"),
    ("knowledge_hypotheses", "id"),
    ("knowledge_images", "id"),
    ("knowledge_layouts", "id"),
    ("knowledge_page_transcripts", "id"),
    ("knowledge_relations", "id"),
    ("knowledge_versions", "id"),
    ("meeting_participants", "id"),
    ("meeting_speaker_adjudications", "id"),
    ("members", "id"),
    ("memories", "id"),
    ("milestones", "id"),
    ("projects", "id"),
    ("prompt_templates", "id"),
    ("push_subscriptions", "id"),
    ("push_topic_subscriptions", "id"),
    ("push_topics", "id"),
    ("rag_evaluations", "id"),
    ("reminders", "id"),
    ("search_logs", "id"),
    ("task_dependencies", "id"),
    ("tasks", "id"),
    ("team_folder_audit_log", "id"),
    ("team_folders", "id"),
    ("voiceprint_history", "id"),
]


def _table_exists(conn, table: str) -> bool:
    return conn.execute(sa.text(
        "SELECT 1 FROM information_schema.tables "
        "WHERE table_schema='public' AND table_name=:t"
    ), {"t": table}).fetchone() is not None


def _has_primary_key(conn, table: str) -> bool:
    return conn.execute(sa.text(
        "SELECT 1 FROM pg_constraint con "
        "JOIN pg_class c ON c.oid = con.conrelid "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname='public' AND c.relname=:t AND con.contype='p'"
    ), {"t": table}).fetchone() is not None


def upgrade() -> None:
    conn = op.get_bind()
    added, skipped = [], []

    for table, col in MISSING_PKS:
        if not _table_exists(conn, table):
            skipped.append(f"{table}(表不存在)")
            continue
        if _has_primary_key(conn, table):
            skipped.append(f"{table}(已有主键)")
            continue

        # ---- 前置条件：不得有 NULL / 重复，否则 ADD PRIMARY KEY 会失败 ----
        # 宁可 raise 让人工介入，也不静默跳过（跳过等于把缺陷藏起来）。
        nulls = conn.execute(sa.text(
            f'SELECT count(*) FROM "{table}" WHERE "{col}" IS NULL'
        )).scalar() or 0
        dupes = conn.execute(sa.text(
            f'SELECT count(*) FROM (SELECT "{col}" FROM "{table}" '
            f'WHERE "{col}" IS NOT NULL GROUP BY "{col}" HAVING count(*) > 1) x'
        )).scalar() or 0
        if nulls or dupes:
            raise RuntimeError(
                f"无法为 {table}.{col} 加主键：NULL={nulls} 重复组={dupes}。"
                f"请先清理数据再重跑迁移（不要跳过——跳过等于把缺陷藏起来）。"
            )

        op.execute(sa.text(
            f'ALTER TABLE "{table}" ADD CONSTRAINT "{table}_pkey" PRIMARY KEY ("{col}")'
        ))
        added.append(f"{table}.{col}")

    print(f"[156_add_missing_pks] 已加主键 {len(added)} 张，跳过 {len(skipped)} 张")
    if skipped:
        print(f"[156_add_missing_pks] 跳过明细: {', '.join(skipped)}")


def downgrade() -> None:
    """回滚：删除本次加的主键。

    ⚠️ 回滚会**重新失去唯一性保证**（回到「ORM 声明了但 DB 没有」的不一致状态）。
    仅在确有必要时执行。
    """
    conn = op.get_bind()
    dropped = 0
    for table, _col in MISSING_PKS:
        if _table_exists(conn, table) and _has_primary_key(conn, table):
            op.execute(sa.text(f'ALTER TABLE "{table}" DROP CONSTRAINT "{table}_pkey"'))
            dropped += 1
    print(f"[156_add_missing_pks] 回滚：删除 {dropped} 个主键约束")
