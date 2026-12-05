"""`pending` 只属于 drive 行 —— DB 层触发器（2026-12-05）

## 为什么

`knowledge.thumbnail_status` 的 `pending` 语义是「还没有缩略图，**等着被生成**」，
而只有 `storage_mode='drive'` 的行会被生成任务接手（`thumbnail_tasks` 两处查询硬校验
`storage_mode == 'drive'`，周期任务 `thumbnail.sweep_pending` 同）。kb 行（知识卡片、
drive 的 kb 孪生）永远不会有缩略图，却靠列的 `server_default='pending'` 落成 `pending`
⇒ 状态字段在说谎（类 20.220）。实测 564 行 kb 全部是 `pending`。

## 三层保证里的第三层

1. ORM：`app/models/knowledge.py` 注册的 `before_insert` / `before_update` 钩子
   （策略在 `app/services/thumbnail_state.py`）—— 2026-12-05 实测覆盖 6 种写入场景；
2. **本迁移的触发器** —— 兜住**绕过 ORM 的写入**：
   Core `update(Knowledge)`（实测不触发 ORM 钩子）、迁移 141 的 `downgrade`
   `INSERT INTO knowledge`、psql、`results/insert_kb.sql`、
   `pg_restore --data-only` / `COPY`；
3. 存量：`scripts/backfill_thumbnail_state.py --scope kb`（走所有者 `mark_skipped`）。

## 为什么用触发器而不是 CHECK 约束

CHECK 会**拒绝**写入 ⇒ `pg_restore --data-only` 恢复旧 dump（564+ 行 kb `pending`）
会整次失败；触发器是**归一**，恢复照常成功（类 20.256 的同型教训：恢复链路不能被新约束卡死）。

## 语义（与所有者 `enforce_pending_only_for_drive` 逐条同源）

* `storage_mode <> 'drive'` **且** `thumbnail_status = 'pending'` ⇒ 改成 `skipped`；
* `ready`（`extract_to_kb` 把同一行从 drive 翻成 kb 时带过来的真缩略图）与 `failed`
  （如实留痕）**一律不动**；
* 触发器体内 `NEW.thumbnail_path := NULL` / `NEW.thumbnail_generated_at := NULL`
  是**防御性**的：`pending` 行按定义就不带产物（161 的 CHECK 保证），写出来只是让
  触发器在 `pending` 这一点上与所有者 `_apply` 的形状完全一致。

## 前置条件（不满足就 raise，不静默跳过）

`thumbnail_status` 词汇表外取值必须为 0 行（161 已保证；这里再查一次是因为 162 可能
在别的环境单独跑）。**不做**「kb pending 必须为 0」的前置检查 —— 存量 564 行正是本迁移
要归一的对象，回填在触发器建好之后跑（顺序：迁移 → 回填 → 读回 0）。

本迁移**幂等**：函数用 `CREATE OR REPLACE`、触发器先 `DROP ... IF EXISTS` 再建
（类 20.256 ②）。

revision: 162_thumb_pending_drive_only (31 字符 ≤ 32，类 20.227 ③：
CI 的 alembic_version.version_num 是 VARCHAR(32)，生产是 VARCHAR(64) ⇒ 超长只会 CI 红)
down_revision: 161_knowledge_thumbnail_checks
"""
from alembic import op
import sqlalchemy as sa

revision = "162_thumb_pending_drive_only"
down_revision = "161_knowledge_thumbnail_checks"
branch_labels = None
depends_on = None

FUNCTION_NAME = "mnb_knowledge_thumbnail_pending_guard"
TRIGGER_NAME = "trg_knowledge_thumbnail_pending_guard"

THUMBNAIL_STATUSES = ("pending", "ready", "failed", "skipped")

FUNCTION_SQL = f"""
CREATE OR REPLACE FUNCTION {FUNCTION_NAME}() RETURNS trigger AS $$
BEGIN
    IF NEW.storage_mode IS DISTINCT FROM 'drive' AND NEW.thumbnail_status = 'pending' THEN
        NEW.thumbnail_status := 'skipped';
        NEW.thumbnail_path := NULL;
        NEW.thumbnail_generated_at := NULL;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
"""

TRIGGER_SQL = f"""
CREATE TRIGGER {TRIGGER_NAME}
BEFORE INSERT OR UPDATE ON knowledge
FOR EACH ROW EXECUTE FUNCTION {FUNCTION_NAME}();
"""


def _trigger_exists(conn) -> bool:
    return conn.execute(sa.text(
        "SELECT 1 FROM pg_trigger t "
        "JOIN pg_class c ON c.oid = t.tgrelid "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname='public' AND c.relname='knowledge' AND t.tgname=:n "
        "AND NOT t.tgisinternal"
    ), {"n": TRIGGER_NAME}).fetchone() is not None


def _preflight(conn) -> None:
    bad = conn.execute(sa.text(
        "SELECT coalesce(thumbnail_status, '<NULL>'), count(*) FROM knowledge "
        "WHERE thumbnail_status IS NULL OR thumbnail_status <> ALL(:allowed) "
        "GROUP BY 1 ORDER BY 2 DESC"
    ), {"allowed": list(THUMBNAIL_STATUSES)}).fetchall()
    if bad:
        raise RuntimeError(
            f"[162] knowledge.thumbnail_status 有词汇表外取值: {[tuple(r) for r in bad]}。"
            "唯一所有者是 app/services/thumbnail_state.py —— 先查清是谁写的再迁。"
        )


def upgrade() -> None:
    conn = op.get_bind()
    _preflight(conn)

    op.execute(FUNCTION_SQL)
    # 无条件先删再建 ⇒ 真正幂等（重放本迁移不会因 `trigger already exists` 炸）。
    # `DROP TRIGGER IF EXISTS` 在触发器不存在时是 no-op。
    op.execute(f"DROP TRIGGER IF EXISTS {TRIGGER_NAME} ON knowledge")
    op.execute(TRIGGER_SQL)
    print(f"[162] 已建触发器 {TRIGGER_NAME}（函数 {FUNCTION_NAME}）")


def downgrade() -> None:
    conn = op.get_bind()
    if _trigger_exists(conn):
        op.execute(f"DROP TRIGGER {TRIGGER_NAME} ON knowledge")
        print(f"[162] 已删触发器 {TRIGGER_NAME}")
    op.execute(f"DROP FUNCTION IF EXISTS {FUNCTION_NAME}()")
