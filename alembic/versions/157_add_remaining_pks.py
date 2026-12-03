"""补齐迁移 156 漏掉的 7 张表主键 (2026-12-04).

背景：迁移 156 只补了 57 张表，**漏了 7 张**。根因是枚举 ORM 时用了
`import app.models` —— `app/models/__init__.py` **并未导入全部模型模块**
（只注册 65 张表），而逐个导入 `app/models/*.py` 的 46 个模块后是 **72 张**。

漏掉的 7 张都是**活跃使用**的表（`meeting_chunks` 995 行 / `meeting_processing_stages`
649 行 / `meeting_processing_runs` 150 行 …），其中
`meeting_processing_stages.run_id` 引用 `meeting_processing_runs.id` ——
后者没有主键 ⇒ **该外键在数据库里根本建不出来**（PG 报
`no unique constraint matching given keys`，类 20.256 记录的正是这个症状）。

⚠️ 教训（已写入 CLAUDE.md）：**判「ORM 声明 vs DB 实况」的缺口时，必须逐个导入
`app/models/*.py` 全部模块**，不能只 `import app.models`。
本次是靠「有数据的表却没有 ORM 模型」这个**矛盾**交叉核对才发现漏了 7 张。

实测前置条件：7 张表全部单列主键 `id`、无 NULL、无重复 id。

revision: 157_add_remaining_pks (≤32 字符)
down_revision: 156_add_missing_pks
"""
from alembic import op
import sqlalchemy as sa

revision = "157_add_remaining_pks"
down_revision = "156_add_missing_pks"
branch_labels = None
depends_on = None

# (表名, 主键列名) —— 2026-12-04 由**完整** ORM 枚举（46 个模型模块，72 张表）
# 与 DB 实况对比得出。硬编码而非运行时读 ORM（迁移必须可重放且行为不随代码漂移）。
MISSING_PKS = [
    ("meeting_chunks", "id"),
    ("meeting_processing_runs", "id"),
    ("meeting_processing_stages", "id"),
    ("member_voice_history", "id"),
    ("rag_eval_reports", "id"),
    ("research_user_profiles", "id"),
    ("research_workspaces", "id"),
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

    print(f"[157_add_remaining_pks] 已加主键 {len(added)} 张，跳过 {len(skipped)} 张")
    if skipped:
        print(f"[157_add_remaining_pks] 跳过明细: {', '.join(skipped)}")


def downgrade() -> None:
    """回滚：删除本次加的主键（会重新失去唯一性保证）。"""
    conn = op.get_bind()
    dropped = 0
    for table, _col in MISSING_PKS:
        if _table_exists(conn, table) and _has_primary_key(conn, table):
            op.execute(sa.text(f'ALTER TABLE "{table}" DROP CONSTRAINT "{table}_pkey"'))
            dropped += 1
    print(f"[157_add_remaining_pks] 回滚：删除 {dropped} 个主键约束")
