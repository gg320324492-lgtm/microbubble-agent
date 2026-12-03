"""删除 9 张遗留表（2026-12-04，用户批准「全删 9 张」）

这 9 张表的共同特征：**有数据、无 ORM 模型、无主键**，属已下线功能 /
实验产物 / 测试残留。

| 表 | 行数 | 性质 | 代码引用 |
|---|---|---|---|
| `t_a` / `t_a3` / `t_b` / `t_b3` | 1~2 | 测试残留 | 0 |
| `knowledge_formulas` | 229 | 公式功能（2026-09-13 下线） | 0 |
| `formula_categories` | 24 | 同上 | 0 |
| `meeting_templates` | 4 | 模板管理已并入 /meetings 的 TemplatesPanel | `member_cleanup.py` 的**容错引用**（注释明写「表不存在时 _count 返 0」）|
| `member_enrollment_candidates_*` ×2 | 各 201 | 声纹实验产物 | `scripts/voiceprint/enroll_phase*.py` 用 `CREATE TABLE IF NOT EXISTS` |

⚠️ 最后两张的特殊性：删表能生效，但**重跑那两个声纹分析脚本会重建它们**
（脚本里有 `CREATE TABLE IF NOT EXISTS`）。若要彻底移除，需同时处理那两个脚本。

安全性已核实：全库仅 6 个外键，**没有一个**指向或来自这 9 张表
⇒ `DROP TABLE` 不需要 CASCADE，不会级联误删别的数据。

按类 20.256 ②：写成幂等 alembic 迁移（先查存在性），不写手工 DROP。

revision: 158_drop_legacy_tables (≤32 字符)
down_revision: 157_add_remaining_pks
"""
from alembic import op
import sqlalchemy as sa

revision = "158_drop_legacy_tables"
down_revision = "157_add_remaining_pks"
branch_labels = None
depends_on = None

LEGACY_TABLES = [
    "t_a",
    "t_a3",
    "t_b",
    "t_b3",
    "knowledge_formulas",
    "formula_categories",
    "meeting_templates",
    "member_enrollment_candidates_eres2netv2_phase1_20261031",
    "member_enrollment_candidates_phase0_20261031",
]


def _table_exists(conn, table: str) -> bool:
    return conn.execute(sa.text(
        "SELECT 1 FROM information_schema.tables "
        "WHERE table_schema='public' AND table_name=:t"
    ), {"t": table}).fetchone() is not None


def upgrade() -> None:
    conn = op.get_bind()
    dropped, skipped = [], []
    for table in LEGACY_TABLES:
        if _table_exists(conn, table):
            # 不用 CASCADE：已核实全库 6 个 FK 无一指向/来自这些表
            op.execute(sa.text(f'DROP TABLE "{table}"'))
            dropped.append(table)
        else:
            skipped.append(table)
    print(f"[158_drop_legacy_tables] 已删 {len(dropped)} 张，跳过 {len(skipped)} 张（不存在）")


def downgrade() -> None:
    """无法回滚：表结构与数据已随 DROP 丢失。

    这些表没有 ORM 模型，结构只存在于历史迁移里（部分已下线），
    重建需要重新定义 schema —— 刻意不提供自动回滚，避免产出「结构不对的空表」。
    """
    raise NotImplementedError(
        "158_drop_legacy_tables 不可回滚：9 张表无 ORM 模型，"
        "重建需重新定义 schema。请从备份恢复（meetings_backup_* 系列或 pg_dump）。"
    )
