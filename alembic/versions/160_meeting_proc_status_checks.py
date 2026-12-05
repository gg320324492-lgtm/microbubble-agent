"""给 meeting_processing_runs / meeting_processing_stages 加状态 CHECK 约束（2026-12-05）

## 为什么

状态字段的词汇表此前只存在于**注释**里（`app/models/meeting_processing.py`），
而库里的实际分布已经跑偏：`overall_status` 里有 `completed`(15 行) 与 `cancelled`(1 行)
—— 都是 2026-11-09 之前把 `meeting.status` 直接塞进来的残留。
注释不会拦住写入，CHECK 约束会。

## 词汇表（与 `app/services/meeting_processing_service.py` 同源）

* `overall_status` ∈ {running, success, warning, error}
* `status`（阶段）∈ {started, success, warning, error, retry, skipped}
  —— ⚠️ `warning` 是**真实存在**的合法值（会议 273 的 `generating_analysis`），
  旧注释漏了它；若照旧注释建约束，这条合法行会被判成脏数据。

## 前置条件（不满足就 raise，不静默跳过）

1. 词汇表外的取值必须为 0 行（`completed` / `cancelled` 等）；
2. 不变量必须成立：
   * `overall_status='running'` ⇔ `finished_at IS NULL`
   * `status='started'` ⇔ `finished_at IS NULL`
3. 以上两条由 `scripts/backfill_meeting_processing_runs.py --write` 保证。

本迁移**幂等**：约束已存在则跳过（按类 20.256 ②）。

revision: 160_meeting_proc_status_checks (31 字符 ≤ 32，类 20.227 ③)
down_revision: 159_drop_meeting_proc_status
"""
from alembic import op
import sqlalchemy as sa

revision = "160_meeting_proc_status_checks"
down_revision = "159_drop_meeting_proc_status"
branch_labels = None
depends_on = None

RUN_STATUSES = ("running", "success", "warning", "error")
STAGE_STATUSES = ("started", "success", "warning", "error", "retry", "skipped")

RUN_CONSTRAINT = "ck_meeting_proc_runs_overall_status"
RUN_FINISHED_CONSTRAINT = "ck_meeting_proc_runs_running_finished"
STAGE_CONSTRAINT = "ck_meeting_proc_stages_status"
STAGE_FINISHED_CONSTRAINT = "ck_meeting_proc_stages_started_finished"


def _constraint_exists(conn, table: str, name: str) -> bool:
    return conn.execute(sa.text(
        "SELECT 1 FROM pg_constraint c "
        "JOIN pg_class t ON t.oid = c.conrelid "
        "JOIN pg_namespace n ON n.oid = t.relnamespace "
        "WHERE n.nspname='public' AND t.relname=:t AND c.conname=:n"
    ), {"t": table, "n": name}).fetchone() is not None


def _preflight(conn) -> None:
    """词汇表外取值与不变量必须先归零，否则约束建不上（且会掩盖脏数据）。"""
    run_bad = conn.execute(sa.text(
        "SELECT overall_status, count(*) FROM meeting_processing_runs "
        "WHERE overall_status <> ALL(:allowed) GROUP BY 1 ORDER BY 2 DESC"
    ), {"allowed": list(RUN_STATUSES)}).fetchall()
    if run_bad:
        raise RuntimeError(
            "[160] meeting_processing_runs.overall_status 有词汇表外取值: "
            f"{[tuple(r) for r in run_bad]}。"
            "请先执行 `python scripts/backfill_meeting_processing_runs.py --write` 归一，"
            "再跑本迁移（历史值 completed/cancelled 是 2026-11-09 之前透传 meeting.status 的残留）。"
        )
    stage_bad = conn.execute(sa.text(
        "SELECT status, count(*) FROM meeting_processing_stages "
        "WHERE status <> ALL(:allowed) GROUP BY 1 ORDER BY 2 DESC"
    ), {"allowed": list(STAGE_STATUSES)}).fetchall()
    if stage_bad:
        raise RuntimeError(
            "[160] meeting_processing_stages.status 有词汇表外取值: "
            f"{[tuple(r) for r in stage_bad]}。请先跑回填脚本。"
        )

    bad_running = conn.execute(sa.text(
        "SELECT count(*) FROM meeting_processing_runs "
        "WHERE (overall_status='running') <> (finished_at IS NULL)"
    )).scalar_one()
    if bad_running:
        raise RuntimeError(
            f"[160] {bad_running} 行 run 违反「running ⇔ finished_at IS NULL」。"
            "请先跑回填脚本收尾卡住的 run。"
        )
    bad_started = conn.execute(sa.text(
        "SELECT count(*) FROM meeting_processing_stages "
        "WHERE (status='started') <> (finished_at IS NULL)"
    )).scalar_one()
    if bad_started:
        raise RuntimeError(
            f"[160] {bad_started} 行 stage 违反「started ⇔ finished_at IS NULL」。"
            "请先跑回填脚本。"
        )


def upgrade() -> None:
    conn = op.get_bind()
    _preflight(conn)

    if not _constraint_exists(conn, "meeting_processing_runs", RUN_CONSTRAINT):
        op.create_check_constraint(
            RUN_CONSTRAINT,
            "meeting_processing_runs",
            "overall_status IN ('running', 'success', 'warning', 'error')",
        )
        print(f"[160] 已建 {RUN_CONSTRAINT}")
    else:
        print(f"[160] {RUN_CONSTRAINT} 已存在，跳过")

    if not _constraint_exists(conn, "meeting_processing_runs", RUN_FINISHED_CONSTRAINT):
        op.create_check_constraint(
            RUN_FINISHED_CONSTRAINT,
            "meeting_processing_runs",
            "(overall_status = 'running') = (finished_at IS NULL)",
        )
        print(f"[160] 已建 {RUN_FINISHED_CONSTRAINT}")
    else:
        print(f"[160] {RUN_FINISHED_CONSTRAINT} 已存在，跳过")

    if not _constraint_exists(conn, "meeting_processing_stages", STAGE_CONSTRAINT):
        op.create_check_constraint(
            STAGE_CONSTRAINT,
            "meeting_processing_stages",
            "status IN ('started', 'success', 'warning', 'error', 'retry', 'skipped')",
        )
        print(f"[160] 已建 {STAGE_CONSTRAINT}")
    else:
        print(f"[160] {STAGE_CONSTRAINT} 已存在，跳过")

    if not _constraint_exists(conn, "meeting_processing_stages", STAGE_FINISHED_CONSTRAINT):
        op.create_check_constraint(
            STAGE_FINISHED_CONSTRAINT,
            "meeting_processing_stages",
            "(status = 'started') = (finished_at IS NULL)",
        )
        print(f"[160] 已建 {STAGE_FINISHED_CONSTRAINT}")
    else:
        print(f"[160] {STAGE_FINISHED_CONSTRAINT} 已存在，跳过")


def downgrade() -> None:
    conn = op.get_bind()
    for table, name in (
        ("meeting_processing_stages", STAGE_FINISHED_CONSTRAINT),
        ("meeting_processing_stages", STAGE_CONSTRAINT),
        ("meeting_processing_runs", RUN_FINISHED_CONSTRAINT),
        ("meeting_processing_runs", RUN_CONSTRAINT),
    ):
        if _constraint_exists(conn, table, name):
            op.drop_constraint(name, table, type_="check")
            print(f"[160] 已删 {name}")
