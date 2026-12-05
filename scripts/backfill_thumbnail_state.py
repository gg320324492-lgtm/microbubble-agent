#!/usr/bin/env python
"""缩略图状态的历史归一（2026-12-05）

## 为什么需要

生成链路自 2026-07-12 起就因 NameError 从未成功过，于是库里 962 行全部落在：

| 现状 | 行数 | 成因 |
|---|---|---|
| `pending` 且扩展名**不支持** | 106 | 任务从未跑过；这些文件永远生成不了缩略图（pptx 39 / zip 38 / iso 5 / csv 4 / xlsx 4 / docx 3 / …）⇒ 本脚本改成 `skipped` |
| `pending` 且扩展名支持 | 17 | 任务从未跑过；修好之后**该真的生成**（pdf 9 / mp4 5 / png 2 / jpg 1）—— 本脚本**不动它们**（已经是目标状态，等周期任务派发） |
| `failed` | 275 | 全是 pptx、全部在 2026-10-10 10:02:02–07 这 **5 秒内**被一次性写入 —— 不是 Celery 任务写的（275 个任务不可能 5 秒跑完），是那天人工改的。**本脚本不动它们**：回填不该替生成任务下「不支持」的结论 |

## 范围（2026-12-05 追加 `--scope kb`）

* **`drive`（默认）**：只处理 `storage_mode='drive'` 的行（上面的表）。
* **`kb`**：**非 drive 行**（`storage_mode <> 'drive'`，实测 564 行）的 `pending` → `skipped`。
  kb 行永远不会有缩略图（生成任务与周期任务都硬校验 `storage_mode == 'drive'`），
  它们的 `pending` 是列 `server_default='pending'` 造成的假状态（类 20.220：状态字段在说谎）。
  `ready`（`extract_to_kb` 把**同一行**从 drive 翻成 kb 时带过来的真缩略图）与
  `failed`（如实留痕）**一律不动**。
* **`all`**：两个范围依次执行，各用**自己的**备份表。

⚠️ 回填只是三层保证里的第三层（存量）：新行由 ORM 钩子
（`app/models/knowledge.py`）+ alembic 162 的 DB 触发器拦住，不再长出 `pending`。

## 做什么

1. `pending` 且扩展名不支持 → `skipped`（走所有者 `mark_skipped`）；
2. 非 drive 行的 `pending` → `skipped`（`--scope kb` / `all`）；
3. 其它一律不动（drive `pending` 且支持 = 等周期任务派发；`failed` / `ready` / `skipped` 保持原样）；
4. **不生成任何缩略图**（本脚本只归一状态；生成由 Celery 任务做）；
5. 写后回读：不变量「ready ⇔ path ⇔ generated_at」必须 0 违规、词汇表外 0 行；
   `kb` 范围额外要求「非 drive 行 `pending` 为 0」。

## 安全

* 默认 **dry-run**，只打印计划；`--write` 才写库。
* 写前在**同一事务**里建带日期的备份表（先建表再改 ORM 对象，否则 autoflush 会把
  改后的行刷进备份 —— 类 20.269 ①）。
* 备份表已存在则**拒绝执行**（不 DROP、不覆盖）。两个范围各有一张备份表，互不干扰。
* 改行只调用所有者函数（类 20.264 ③），脚本自己不赋值。

## 用法（容器内）

    python scripts/backfill_thumbnail_state.py                    # dry-run（drive）
    python scripts/backfill_thumbnail_state.py --scope kb         # dry-run（非 drive 行）
    python scripts/backfill_thumbnail_state.py --scope all --write  # 两个范围依次真写库
"""
import argparse
import asyncio
import sys
from dataclasses import dataclass, field

sys.path.insert(0, "/app")

BACKFILL_DATE = "20261205"
BACKUP_KNOWLEDGE = f"knowledge_backup_pre_thumbnail_state_{BACKFILL_DATE}"
BACKUP_KNOWLEDGE_KB = f"knowledge_backup_pre_thumbnail_kb_state_{BACKFILL_DATE}"

SCOPES = ("drive", "kb", "all")

# 选行谓词（**不变量**，不是具体值）：drive = 网盘文件；kb = 一切非 drive 行。
# 范围名与谓词必须同时改（类 20.264 ④）。
_SCOPE_WHERE = {
    "drive": "storage_mode = 'drive'",
    "kb": "storage_mode <> 'drive'",
}


@dataclass
class Plan:
    to_skipped: list[int] = field(default_factory=list)
    already_clean: int = 0

    @property
    def empty(self) -> bool:
        return not self.to_skipped


def classify(file_name: str | None) -> str:
    from app.services.thumbnail_service import _classify_file

    return _classify_file(file_name or "")


def plan_normalization(rows) -> Plan:
    """把快照折算成一份**只含变更**的计划（纯函数，幂等）。

    rows: 可迭代的 (id, file_name, status, path_is_null, gen_is_null)，
    **只含 `storage_mode='drive'` 的行**（kb 行从不生成缩略图，不归本脚本管）。

    判定（**只动 `pending`**）：
    * `pending` 且扩展名不支持 → `skipped`；
    * `pending` 且扩展名支持 → 已是目标状态，不动（等周期任务派发）；
    * `failed` / `ready` / `skipped` → **一律不动**。

    为什么 `failed` 不动：库里 275 行 `failed` 全是 pptx、全部在 2026-10-10 10:02:02–07
    这 5 秒内被人工一次性写入（不是任务写的）。回填脚本不该替它们下「不支持」这个结论
    —— 那是生成任务的判据。要重试由人显式重置回 `pending`（走所有者），再由周期任务接手。
    """
    plan = Plan()
    for kid, file_name, status, path_null, gen_null in rows:
        if status != "pending":
            plan.already_clean += 1
            continue
        if classify(file_name) == "unsupported":
            plan.to_skipped.append(kid)
        else:
            plan.already_clean += 1
    return plan


def plan_kb_normalization(rows) -> Plan:
    """非 drive 行的计划（纯函数，幂等）：**只把 `pending` 改成 `skipped`**。

    rows 与 `plan_normalization` 同形：(id, file_name, status, path_null, gen_null)，
    但选行谓词是 `storage_mode <> 'drive'`（见 `_SCOPE_WHERE`）。

    为什么 kb 行不按扩展名判：kb 行**根本不会**被生成任务或周期任务接手
    （两者都硬校验 `storage_mode == 'drive'`），所以无论扩展名是什么都不该停在
    `pending`。`ready` / `failed` 一律不动（见模块 docstring）。
    """
    plan = Plan()
    for kid, _file_name, status, _path_null, _gen_null in rows:
        if status == "pending":
            plan.to_skipped.append(kid)
        else:
            plan.already_clean += 1
    return plan


def validate_after(rows) -> list[str]:
    """写后回读的判据（返回违规描述；空列表 = 干净）。"""
    from app.services.thumbnail_state import THUMBNAIL_STATUSES

    problems: list[str] = []
    bad_vocab = [r[0] for r in rows if r[2] not in THUMBNAIL_STATUSES]
    if bad_vocab:
        problems.append(f"词汇表外取值 {len(bad_vocab)} 行: {bad_vocab[:20]}")
    bad_shape = [r[0] for r in rows if (r[2] == "ready") != (not r[3]) or (r[2] == "ready") != (not r[4])]
    if bad_shape:
        problems.append(f"违反「ready ⇔ path ⇔ generated_at」{len(bad_shape)} 行: {bad_shape[:20]}")
    return problems


def validate_kb_after(rows) -> list[str]:
    """非 drive 行的写后判据 = 通用形状判据 + 「不得停在 `pending`」。

    `rows` 已由 `_SCOPE_WHERE['kb']` 限定为非 drive 行，所以这里不再看 storage_mode。
    """
    problems = validate_after(rows)
    still_pending = [r[0] for r in rows if r[2] == "pending"]
    if still_pending:
        problems.append(f"非 drive 行仍停在 pending {len(still_pending)} 行: {still_pending[:20]}")
    return problems


async def _load_snapshot(db, scope: str = "drive"):
    from sqlalchemy import text as sqlt

    where = _SCOPE_WHERE[scope]
    return (await db.execute(sqlt(
        "SELECT id, file_name, thumbnail_status, "
        "       (thumbnail_path IS NULL) AS path_null, "
        "       (thumbnail_generated_at IS NULL) AS gen_null "
        f"FROM knowledge WHERE {where} ORDER BY id"
    ))).all()


async def _table_exists(db, name: str) -> bool:
    from sqlalchemy import text as sqlt

    return (await db.execute(sqlt(
        "SELECT 1 FROM information_schema.tables "
        "WHERE table_schema='public' AND table_name=:n"
    ), {"n": name})).first() is not None


async def _create_backup(db, name: str) -> None:
    """**先建表再改 ORM 对象** —— 否则 autoflush 会把改后的行刷进备份。

    不用 `IF NOT EXISTS`：同名表存在时应当报错，由调用方（`_run_scope`）先查再拒绝。
    """
    from sqlalchemy import text as sqlt

    await db.execute(sqlt(f'CREATE TABLE "{name}" AS SELECT * FROM knowledge'))


async def _apply(db, plan: Plan) -> None:
    from sqlalchemy import select

    from app.models.knowledge import Knowledge
    from app.services import thumbnail_state as ts

    for kid in plan.to_skipped:
        k = (await db.execute(select(Knowledge).where(Knowledge.id == kid))).scalar_one()
        ts.mark_skipped(k)
    await db.flush()


def parse_args(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--write", action="store_true", help="真写库（默认只打印计划）")
    ap.add_argument(
        "--scope", choices=SCOPES, default="drive",
        help="drive=只处理网盘行（默认）；kb=只处理非 drive 行；all=两者依次",
    )
    return ap.parse_args(argv)


async def _run_scope(db, scope: str, *, write: bool) -> int:
    """跑一个范围：快照 → 计划 → （dry-run | 备份 → 写 → 回读）。"""
    rows = await _load_snapshot(db, scope)
    if scope == "drive":
        plan, validate, backup = plan_normalization(rows), validate_after, BACKUP_KNOWLEDGE
    else:
        plan, validate, backup = plan_kb_normalization(rows), validate_kb_after, BACKUP_KNOWLEDGE_KB

    print(f"[{scope}] snapshot rows={len(rows)} clean={plan.already_clean}", flush=True)
    print(f"[{scope}] plan to_skipped={len(plan.to_skipped)}", flush=True)
    if plan.to_skipped:
        print(f"  → skipped: {plan.to_skipped[:40]}", flush=True)

    if plan.empty:
        problems = validate(rows)
        if problems:
            print(f"[{scope}][FAIL] 虽无需变更但回读仍有问题:", flush=True)
            for p in problems:
                print("   -", p, flush=True)
            return 1
        print(f"[{scope}][done] 无需变更（数据已归一）；判据全部成立 ✓", flush=True)
        return 0

    if not write:
        print(f"[{scope}][dry-run] 未写库。加 --write 执行。", flush=True)
        return 0

    if await _table_exists(db, backup):
        print(f"[{scope}][ABORT] 备份表已存在且本次仍有 {len(plan.to_skipped)} 行要改 skipped: "
              f"{backup}。请先人工确认上一次备份的处置。", flush=True)
        return 2

    await _create_backup(db, backup)
    print(f"[{scope}][backup] 已建 {backup}", flush=True)

    await _apply(db, plan)
    await db.commit()
    print(f"[{scope}][write] 已提交", flush=True)

    rows2 = await _load_snapshot(db, scope)
    problems = validate(rows2)
    if problems:
        print(f"[{scope}][FAIL] 写后回读不满足判据:", flush=True)
        for p in problems:
            print("   -", p, flush=True)
        return 1
    extra = " / 非 drive 行 pending 0" if scope == "kb" else ""
    print(f"[{scope}][verify] 词汇表外 0 / ready⇔path⇔generated_at 0 违规{extra} ✓", flush=True)
    return 0


async def main() -> int:
    args = parse_args()
    scopes = ("drive", "kb") if args.scope == "all" else (args.scope,)

    from app.core.celery_db import create_celery_engine_and_session

    engine, session_factory = create_celery_engine_and_session()
    try:
        async with session_factory() as db:
            code = 0
            for scope in scopes:
                rc = await _run_scope(db, scope, write=args.write)
                if rc and not code:
                    code = rc
            return code
    finally:
        await engine.dispose()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
