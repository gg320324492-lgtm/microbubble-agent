"""给 knowledge 的缩略图三字段加 CHECK 约束（2026-12-05）

## 为什么

`thumbnail_status` 的词汇表此前只存在于注释里（`app/models/knowledge.py`、
`app/api/v1/drive_files.py`），而注释不会拦住写入。实测库里 962 行全部落在
`pending`(687) / `failed`(275)，`ready` **0 行** —— 生成链路自 2026-07-12 起就
因 NameError 从未成功过。修好之后必然开始出现 `ready` / `skipped`，
此时**必须**有东西保证形状正确，而不是靠每个写入者各自记得清空另外两个字段。

## 约束

1. `ck_knowledge_thumbnail_status`
   `thumbnail_status IN ('pending', 'ready', 'failed', 'skipped')`
2. `ck_knowledge_thumbnail_artifact`
   `(thumbnail_status = 'ready') = (thumbnail_path IS NOT NULL)`
   **且** `(thumbnail_status = 'ready') = (thumbnail_generated_at IS NOT NULL)`

与 `app/services/thumbnail_state.py`（唯一所有者）同源。

## 前置条件（不满足就 raise，不静默跳过）

* 词汇表外取值必须为 0 行；
* 不变量必须成立：`ready ⇔ path IS NOT NULL ⇔ generated_at IS NOT NULL`。

实测（2026-12-05）两条都已满足：`failed|f|f` 275、`pending|f|f` 687，词汇表外 0。
若将来跑本迁移时前置条件不满足，说明有第二个写入者绕过了所有者 —— 先查清再迁。

本迁移**幂等**：约束已存在则跳过（类 20.256 ②）。

revision: 161_knowledge_thumbnail_checks (30 字符 ≤ 32，类 20.227 ③：
CI 的 alembic_version.version_num 是 VARCHAR(32)，生产是 VARCHAR(64) ⇒ 超长只会 CI 红)
down_revision: 160_meeting_proc_status_checks
"""
from alembic import op
import sqlalchemy as sa

revision = "161_knowledge_thumbnail_checks"
down_revision = "160_meeting_proc_status_checks"
branch_labels = None
depends_on = None

THUMBNAIL_STATUSES = ("pending", "ready", "failed", "skipped")

STATUS_CONSTRAINT = "ck_knowledge_thumbnail_status"
ARTIFACT_CONSTRAINT = "ck_knowledge_thumbnail_artifact"


def _constraint_exists(conn, table: str, name: str) -> bool:
    return conn.execute(sa.text(
        "SELECT 1 FROM pg_constraint c "
        "JOIN pg_class t ON t.oid = c.conrelid "
        "JOIN pg_namespace n ON n.oid = t.relnamespace "
        "WHERE n.nspname='public' AND t.relname=:t AND c.conname=:n"
    ), {"t": table, "n": name}).fetchone() is not None


def _preflight(conn) -> None:
    bad = conn.execute(sa.text(
        "SELECT coalesce(thumbnail_status, '<NULL>'), count(*) FROM knowledge "
        "WHERE thumbnail_status IS NULL OR thumbnail_status <> ALL(:allowed) "
        "GROUP BY 1 ORDER BY 2 DESC"
    ), {"allowed": list(THUMBNAIL_STATUSES)}).fetchall()
    if bad:
        raise RuntimeError(
            f"[161] knowledge.thumbnail_status 有词汇表外取值: {[tuple(r) for r in bad]}。"
            "请先查清是谁写的（唯一所有者是 app/services/thumbnail_state.py），"
            "再用 scripts/backfill_thumbnail_state.py --write 归一。"
        )
    violations = conn.execute(sa.text(
        "SELECT count(*) FROM knowledge "
        "WHERE (thumbnail_status = 'ready') <> (thumbnail_path IS NOT NULL) "
        "   OR (thumbnail_status = 'ready') <> (thumbnail_generated_at IS NOT NULL)"
    )).scalar_one()
    if violations:
        raise RuntimeError(
            f"[161] {violations} 行违反「ready ⇔ path IS NOT NULL ⇔ generated_at IS NOT NULL」。"
            "请先跑 scripts/backfill_thumbnail_state.py --write。"
        )


def upgrade() -> None:
    conn = op.get_bind()
    _preflight(conn)

    if not _constraint_exists(conn, "knowledge", STATUS_CONSTRAINT):
        op.create_check_constraint(
            STATUS_CONSTRAINT,
            "knowledge",
            "thumbnail_status IN ('pending', 'ready', 'failed', 'skipped')",
        )
        print(f"[161] 已建 {STATUS_CONSTRAINT}")
    else:
        print(f"[161] {STATUS_CONSTRAINT} 已存在，跳过")

    if not _constraint_exists(conn, "knowledge", ARTIFACT_CONSTRAINT):
        op.create_check_constraint(
            ARTIFACT_CONSTRAINT,
            "knowledge",
            "(thumbnail_status = 'ready') = (thumbnail_path IS NOT NULL) "
            "AND (thumbnail_status = 'ready') = (thumbnail_generated_at IS NOT NULL)",
        )
        print(f"[161] 已建 {ARTIFACT_CONSTRAINT}")
    else:
        print(f"[161] {ARTIFACT_CONSTRAINT} 已存在，跳过")


def downgrade() -> None:
    conn = op.get_bind()
    for name in (ARTIFACT_CONSTRAINT, STATUS_CONSTRAINT):
        if _constraint_exists(conn, "knowledge", name):
            op.drop_constraint(name, "knowledge", type_="check")
            print(f"[161] 已删 {name}")
