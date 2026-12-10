"""alembic migration 2026-12-11: 删除 research 两张孤儿表

背景（2026-12-11 死代码清理）:
- `app/models/research_user_profile.py` / `app/models/research_workspace.py`
  两个 ORM 模型经「静态引用扫描 + import blocker 运行时实测」确证零调用方
  （屏蔽后排除自身的新增导入失败数 == 0），已删除。
- 这两张表由 127/128 迁移创建，**全库 0 行**、**无任何外键引用**（实测
  `pg_constraint` 中 confrelid 命中 0 行），删除不损失任何数据。
- 157_add_remaining_pks 对这两张表加主键时有 `_table_exists` 容错，
  即使在全新库上重放到本迁移之前也不会报错。

迁移语义:
- upgrade: 若表存在则 DROP（`IF EXISTS` 语义由 inspector 判断实现）
- downgrade: 重建表结构（与 127/128 的 DDL 逐字一致，便于回滚）

⚠️ 部署后 `alembic heads` 仍必须是单 head（本文件接 163）。
"""

from alembic import op
import sqlalchemy as sa


revision = "164_drop_research_tables"  # 25 字符 (VARCHAR(32) 限制内)
down_revision = "163_retrieval_trgm_indexes"
branch_labels = None
depends_on = None


def _table_exists(conn, table: str) -> bool:
    return conn.execute(
        sa.text(
            "SELECT 1 FROM information_schema.tables "
            "WHERE table_schema='public' AND table_name=:t"
        ),
        {"t": table},
    ).fetchone() is not None


def upgrade() -> None:
    conn = op.get_bind()
    # 顺序无关（两表之间无外键），但先删 workspaces 再删 profiles 与建表顺序相反，便于阅读
    for table in ("research_workspaces", "research_user_profiles"):
        if _table_exists(conn, table):
            op.drop_table(table)


def downgrade() -> None:
    conn = op.get_bind()
    if not _table_exists(conn, "research_user_profiles"):
        op.create_table(
            "research_user_profiles",
            sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
            sa.Column("user_id", sa.Integer(), nullable=False),
            sa.Column("name", sa.String(50), nullable=False),
            sa.Column("research_domain", sa.String(80), nullable=False),
            sa.Column("expertise_level", sa.String(20), nullable=False),
            sa.Column("research_topics", sa.JSON(), nullable=True),
            sa.Column("preferred_answer_style", sa.String(40), nullable=True),
            sa.Column("research_preferences", sa.JSON(), nullable=True),
            sa.Column("current_projects", sa.JSON(), nullable=True),
            sa.Column(
                "created_at", sa.DateTime(), nullable=False,
                server_default=sa.text("CURRENT_TIMESTAMP"),
            ),
            sa.Column(
                "updated_at", sa.DateTime(), nullable=False,
                server_default=sa.text("CURRENT_TIMESTAMP"),
            ),
            sa.UniqueConstraint("user_id", name="uq_research_user_profiles_user_id"),
        )
        op.create_index(
            "idx_research_user_profiles_user_id", "research_user_profiles", ["user_id"]
        )

    if not _table_exists(conn, "research_workspaces"):
        op.create_table(
            "research_workspaces",
            sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
            sa.Column("user_id", sa.Integer(), nullable=False),
            sa.Column("title", sa.String(200), nullable=False),
            sa.Column("description", sa.String(2000), nullable=True),
            sa.Column("domain", sa.String(80), nullable=False),
            sa.Column("status", sa.String(20), nullable=False, server_default="active"),
            sa.Column("goal", sa.String(1000), nullable=True),
            sa.Column("hypotheses", sa.JSON(), nullable=True),
            sa.Column("evidence_summary", sa.JSON(), nullable=True),
            sa.Column(
                "current_stage", sa.String(20), nullable=False,
                server_default="exploration",
            ),
            sa.Column("progress_payload", sa.JSON(), nullable=True),
            sa.Column(
                "created_at", sa.DateTime(), nullable=False,
                server_default=sa.text("CURRENT_TIMESTAMP"),
            ),
            sa.Column(
                "updated_at", sa.DateTime(), nullable=False,
                server_default=sa.text("CURRENT_TIMESTAMP"),
            ),
        )
        op.create_index(
            "idx_research_workspaces_user_status",
            "research_workspaces",
            ["user_id", "status"],
        )
        op.create_index(
            "idx_research_workspaces_domain_stage",
            "research_workspaces",
            ["domain", "current_stage"],
        )
