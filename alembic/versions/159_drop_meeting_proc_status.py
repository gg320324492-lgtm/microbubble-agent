"""删除 meetings.processing_status 死列（2026-12-04）

为什么它是死列（三条独立证据）
------------------------------
1. **数据**：全库 44 场会议该列**全部为 NULL**（`SELECT count(*) WHERE processing_status IS NOT NULL` = 0）。
2. **代码**：`app/` 里除 `app/models/meeting.py` 的列定义外**零读写**；
   `scripts/` 里唯一的写点是 `recover_meeting_audio.py` 的 `= None`（写 NULL）。
3. **语义**：会议处理进度走 **Redis**（实时 UI，1h TTL）+ **`meeting_processing_runs`
   / `meeting_processing_stages`**（永久审计），两者都不经过这一列。
   `meetings.status` 是会议生命周期（scheduled/recording/processing/completed/error），
   `quality_status` 是质量门结果 —— 四个状态字段里只有它从未被赋过值。

留着一个"看起来像状态、实际没人写"的列，代价是每个读 `meetings` 的人都要花时间
确认它是不是真的没用（类 20.220：字段名在说谎）。按用户「底层重写、不留遗患」
的要求直接删列，而不是"先留着以后可能用"。

可回滚性
--------
列里**没有任何数据** ⇒ downgrade 重建一个 nullable 列即完全等价，无信息损失。

按类 20.256 ②：写成幂等 alembic 迁移（先查列是否存在），不写手工 ALTER。

revision: 159_drop_meeting_proc_status (28 字符 ≤ 32，类 20.227 ③)
down_revision: 158_drop_legacy_tables
"""
from alembic import op
import sqlalchemy as sa

revision = "159_drop_meeting_proc_status"
down_revision = "158_drop_legacy_tables"
branch_labels = None
depends_on = None

TABLE = "meetings"
COLUMN = "processing_status"


def _column_exists(conn) -> bool:
    return conn.execute(sa.text(
        "SELECT 1 FROM information_schema.columns "
        "WHERE table_schema='public' AND table_name=:t AND column_name=:c"
    ), {"t": TABLE, "c": COLUMN}).fetchone() is not None


def upgrade() -> None:
    conn = op.get_bind()
    if not _column_exists(conn):
        print(f"[159] {TABLE}.{COLUMN} 不存在，跳过（幂等）")
        return
    # 前置条件必须 fail-loud：只要还有非 NULL 值就不许删（否则会丢数据）。
    non_null = conn.execute(sa.text(
        f'SELECT count(*) FROM "{TABLE}" WHERE "{COLUMN}" IS NOT NULL'
    )).scalar_one()
    if non_null:
        raise RuntimeError(
            f"{TABLE}.{COLUMN} 还有 {non_null} 行非 NULL —— 死列判定已过期，"
            "请先查清谁在写它，再决定是否删列。"
        )
    op.drop_column(TABLE, COLUMN)
    print(f"[159] 已删 {TABLE}.{COLUMN}（0 行非 NULL，无数据损失）")


def downgrade() -> None:
    conn = op.get_bind()
    if _column_exists(conn):
        return
    op.add_column(TABLE, sa.Column(COLUMN, sa.String(16), nullable=True))
