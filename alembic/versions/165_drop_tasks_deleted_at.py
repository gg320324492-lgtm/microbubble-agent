"""alembic migration 2026-12-18: 删除任务表软删除列

背景（2026-12-18 主指挥拍板）:
- 产品决策：删除任务即直接删除，不再保留「垃圾桶」。
- 因此 `tasks.deleted_at` 失去意义；restore / permanent / batch-permanent
  三个端点、`auto_purge_trash_task` 定时任务与 `include_deleted` 参数已一并移除。
- 迁移前实测：`select count(*) from tasks where deleted_at is not null` == 0
  ⇒ 库里没有任何已软删除的任务，删除该列不会让数据变得不可达。
- 该列**没有独立索引**（`pg_indexes` 只有 tasks_pkey），故只需 DROP COLUMN。

迁移语义:
- upgrade: 列存在则 DROP（inspector 判断，兼容全新库重放）
- downgrade: 重新加回 nullable 列（旧语义可恢复，但不会还原历史值）

⚠️ 部署后 `alembic heads` 仍必须是单 head（本文件接 164）。
"""

from alembic import op
import sqlalchemy as sa


revision = "165_drop_tasks_deleted_at"  # 27 字符（VARCHAR(32) 限制内）
down_revision = "164_drop_research_tables"
branch_labels = None
depends_on = None


def _has_column(conn, table: str, column: str) -> bool:
    return bool(
        conn.execute(
            sa.text(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_name = :t AND column_name = :c"
            ),
            {"t": table, "c": column},
        ).first()
    )


def upgrade() -> None:
    conn = op.get_bind()
    if not _has_column(conn, "tasks", "deleted_at"):
        return
    op.drop_column("tasks", "deleted_at")


def downgrade() -> None:
    conn = op.get_bind()
    if _has_column(conn, "tasks", "deleted_at"):
        return
    op.add_column("tasks", sa.Column("deleted_at", sa.DateTime(), nullable=True))
