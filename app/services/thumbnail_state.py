"""knowledge 缩略图三字段的**唯一状态所有者**（2026-12-05）

## 为什么需要

`thumbnail_status` / `thumbnail_path` / `thumbnail_generated_at` 此前由
`thumbnail_tasks` 直接在 ORM 对象上赋值，且只有它一个写入者 —— 看起来不需要
「所有者」。但它**没有形状不变量**：任何一次改动都可以写出 `status='ready'`
却没有 `thumbnail_path`、或者 `failed` 却带着 path，而没有任何东西会拦。

更根本的是：`pending` 这个值混了两种东西 ——「还没跑过」与「正在跑」。
前端 `DriveDetailRail.vue` 已经在按 `thumbnail_status === 'processing'` 显示
「缩略图生成中…」，而**没有任何代码写过 `processing`**（类 20.220：状态字段
在说谎）。本模块把词汇表定死，并提供唯一的写入入口。

## 词汇表与形状不变量

| status | path | generated_at | 含义 |
|---|---|---|---|
| `pending` | 空 | 空 | **还没有缩略图**（待派发，或正在生成） |
| `ready` | **非空** | **非空** | 成功 |
| `failed` | 空 | 空 | 本该能生成却失败了（已重试到上限） |
| `skipped` | 空 | 空 | 扩展名不在白名单（不是失败，不重试） |

⇒ `ready ⇔ path IS NOT NULL ⇔ generated_at IS NOT NULL`（三者同进同退）。
⇒ 库里有 CHECK 约束 `ck_knowledge_thumbnail_status` / `ck_knowledge_thumbnail_artifact`
   兜底（alembic 161）。

## `pending` 只属于 drive 行（2026-12-05）

`pending` 的语义是「还没有缩略图，**等着被生成**」—— 而只有 `storage_mode='drive'` 的行
会被生成任务接手（`thumbnail_tasks` 两处查询都硬校验 `storage_mode == 'drive'`，
周期任务 `thumbnail.sweep_pending` 同）。kb 行（知识卡片、drive 的 kb 孪生）**永远不会有**
缩略图，却靠列的 `server_default='pending'` 落成 `pending` ⇒ 状态字段在说谎（类 20.220）。

⇒ 不变量：**`storage_mode <> 'drive'` ⇒ `thumbnail_status <> 'pending'`**。
   非 drive 行只允许 `skipped`（本来就没有）/ `ready`（**历史遗留**：旧 `extract_to_kb`
   把同一行原地翻成 kb 时带过来的真缩略图；现役 drive→kb 由 DriveToKBService 建孪生行、
   不再复制缩略图，故新行不会产生 `ready`）/ `failed`（翻过来之前就失败过，如实留痕）。

**三层保证**（不是只回填一次 —— 回填挡不住新行继续长出来）：
1. **ORM**：本模块的 `enforce_pending_only_for_drive` 由 **`app/models/knowledge.py` 里注册的
   `before_insert` / `before_update` 钩子**调用（钩子内延迟 import 本模块）。
   ⚠️ 2026-12-05 实测：**只导入模型时监听器是 0 个**，只有导入本模块才注册 ——
   而 API 进程、两个 Celery worker、测试库（`create_all`，没有触发器）都不保证导入本模块
   ⇒ 钩子必须挂在模型上，策略仍归本模块（单一写入者不变）。
   钩子不做模块级 `app.models → app.services` 导入：模型层反向依赖服务层现状是 **0 例**，
   且 `alembic/env.py` 会 `import app.models`，不能让迁移链背上服务层依赖。
2. **DB**：alembic 162 的 `BEFORE INSERT OR UPDATE` 触发器，兜住绕过 ORM 的写入
   （Core `update(Knowledge)`、迁移 141 的 downgrade、`results/insert_kb.sql`、psql、
   `pg_restore --data-only` / `COPY`）；
3. **存量**：`scripts/backfill_thumbnail_state.py --scope kb`（走本模块的 `mark_skipped`）。

⚠️ **为什么 DB 层用触发器而不是 CHECK 约束**：CHECK 会**拒绝**写入，而 `pg_restore
--data-only` 恢复旧 dump 时 564+ 行 kb `pending` 会让整次恢复失败；触发器是**归一**，
恢复照常成功（类 20.256 的同型教训：恢复链路不能被新约束卡死）。

## 为什么**没有** `processing`

一个「正在跑」的状态必须有人负责把卡住的行捞回来（任务崩溃 ⇒ 行永远停在
`processing` ⇒ 前端永远显示「生成中」），那正是会议 run 那边刚踩过的坑。
`pending` 的语义是「还没有缩略图」，运行期间保持 `pending` **不撒谎**；
「有没有在跑」由周期任务 `thumbnail.sweep_pending` 负责重新派发，不靠状态字段。
⇒ 任何状态都不会永久卡住：pending 会被周期任务接手，failed 是终态。

## 单一所有者纪律（类 20.264）

* 只有本模块能写这三个字段；`thumbnail_tasks` 只能调这里的 `mark_*`。
* 其它调用方（回填脚本）一律走这里。
* `tests/test_thumbnail_state.py::TestSingleOwnerAst` 扫 `app/` + `scripts/`
  把第二个写入者拦下来。
"""
from __future__ import annotations

from datetime import datetime
from typing import Optional

from sqlalchemy import inspect

from app.models.base import utcnow
from app.models.knowledge import Knowledge

# ---- 词汇表（唯一来源；DB CHECK 约束与测试都从这里取）----
THUMBNAIL_STATUSES = ("pending", "ready", "failed", "skipped")

STATE_PENDING = "pending"
STATE_READY = "ready"
STATE_FAILED = "failed"
STATE_SKIPPED = "skipped"

THUMBNAIL_FIELDS = ("thumbnail_status", "thumbnail_path", "thumbnail_generated_at")


def _validate(status: str, path: Optional[str], generated_at: Optional[datetime]) -> None:
    if status not in THUMBNAIL_STATUSES:
        raise ValueError(f"thumbnail_status 词汇表外取值: {status!r}（合法: {THUMBNAIL_STATUSES}）")
    is_ready = status == STATE_READY
    if is_ready and not path:
        raise ValueError(f"status={status!r} 必须同时给出 thumbnail_path")
    if is_ready and generated_at is None:
        raise ValueError(f"status={status!r} 必须同时给出 thumbnail_generated_at")
    if not is_ready and (path or generated_at is not None):
        raise ValueError(
            f"status={status!r} 不得带 thumbnail_path / thumbnail_generated_at"
            f"（path={path!r}, generated_at={generated_at!r}）"
        )


def _apply(k: Knowledge, status: str, path: Optional[str], generated_at: Optional[datetime]) -> None:
    _validate(status, path, generated_at)
    k.thumbnail_status = status
    k.thumbnail_path = path
    k.thumbnail_generated_at = generated_at


def mark_ready(k: Knowledge, thumb_object_name: str, *, generated_at: Optional[datetime] = None) -> None:
    """成功。`generated_at` 只给回填用（用真实的生成时刻，不是"今天"）。"""
    _apply(k, STATE_READY, thumb_object_name, generated_at or utcnow())


def mark_failed(k: Knowledge) -> None:
    """本该能生成却失败了。path 必须清空 —— 失败不许留半张图。"""
    _apply(k, STATE_FAILED, None, None)


def mark_skipped(k: Knowledge) -> None:
    """本来就不会有缩略图（不是失败，不重试）。

    两种来源：① 扩展名不在白名单的 drive 行；② 非 drive 行（见下面的小节）。
    """
    _apply(k, STATE_SKIPPED, None, None)


def reset_to_pending(k: Knowledge) -> None:
    """回到「还没有缩略图」，等周期任务重新派发。

    ⚠️ 只对 drive 行有意义：非 drive 行调用后会被 `enforce_pending_only_for_drive`
    在同一次 flush 里收敛回 `skipped`（没有东西会来生成它）。
    """
    _apply(k, STATE_PENDING, None, None)


# ---------------------------------------------------------------------------
# `pending` 只属于 drive 行 —— 见模块 docstring 的同名小节
# ---------------------------------------------------------------------------

DRIVE_STORAGE_MODE = "drive"


def _server_default(attr: str) -> Optional[str]:
    """列的 `server_default`（取不到就 None）。

    兼容两种写法：`server_default="pending"`（arg 是 str）与
    `server_default=sa.text("'pending'")`（arg 是 TextClause，取 `.text`）。
    """
    default = Knowledge.__table__.c[attr].server_default
    if default is None:
        return None
    arg = getattr(default, "arg", None)
    if isinstance(arg, str):
        return arg
    text = getattr(arg, "text", None)
    return text.strip("'") if isinstance(text, str) else None


def enforce_pending_only_for_drive(k: Knowledge, *, is_insert: bool) -> None:
    """非 drive 行不得停在 `pending` —— 收敛成 `skipped`（幂等，只在真要改时改）。

    这是**唯一**允许在 flush 期间改这三个字段的地方（`before_insert` / `before_update`
    里属性赋值不会产生额外的 UPDATE）。只在 `pending` 时动手：
    `ready`（历史遗留，旧 `extract_to_kb` 原地翻转所留；现役孪生行不产生）与
    `failed`（如实留痕）一律不动。

    **只凭「已经加载的值」判断，绝不为了判断去触发一次加载**（用 `InstanceState.dict`
    而不是 `getattr`）：`load_only` / `defer` / commit 后 expire 都会让字段不在已加载集合里，
    此时 UPDATE 路径**直接不动**（交给 DB 触发器），否则可能把一个实际是 `ready`
    的 kb 行错改成 `skipped` —— 那是毁数据，不是归一。

    INSERT 路径不同：新对象未赋值的字段在事件里是 `None`（2026-12-05 实测 ——
    `server_default` 由数据库在 INSERT 时补，事件里看不到），而 `storage_mode` /
    `thumbnail_status` 两列都是 NOT NULL 且有 `server_default`，所以未赋值 ⇔ 取默认值。
    """
    loaded = inspect(k).dict
    if is_insert:
        mode = loaded.get("storage_mode") or _server_default("storage_mode")
        status = loaded.get("thumbnail_status") or _server_default("thumbnail_status")
    else:
        if "storage_mode" not in loaded or "thumbnail_status" not in loaded:
            # 字段未加载（deferred / expired）⇒ 看不到真实值 ⇒ 不猜
            return
        mode, status = loaded["storage_mode"], loaded["thumbnail_status"]
    if mode == DRIVE_STORAGE_MODE or status != STATE_PENDING:
        return
    k.thumbnail_status = STATE_SKIPPED
