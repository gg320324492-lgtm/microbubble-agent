"""会议处理 run/stage 的定时收割器（2026-12-05，主指挥拍板「归一 + 收割器 + 启用重试」）

## 它解决什么

`meeting_processing_runs` 里有 5 行 `running` 且 `finished_at` 为 NULL（2026-12-05 实测：
run 60/117/118/122/123）。成因不是"任务卡住"，而是：

1. 第一次执行的 worker 进程死了（`--pool=solo` + 容器重启 / OOM）；
2. `task_acks_late=True` ⇒ 消息没 ack，留在 broker 的 unacked hash 里；
3. 6 小时后 `visibility_timeout=21600` 到期，kombu `restore_visible` 把它重新投递；
4. 第二次执行**另起了一条 run**（同 task_id）并成功；
5. 第一次那条 run 没有任何人收尾 ⇒ 永远 `running`。

⇒ 收割器 = 定时找「running 且超过 visibility_timeout」的 run，**先判活再收尾**。

## 判活（三态，宁可漏不可误）

判据来自三处，全部是"任务是否真的还活着"的**副作用证据**，不是状态字段：

| 证据 | 含义 |
|---|---|
| 结果后端 `celery-task-meta-<task_id>` 的 status | `RETRY` ⇒ 活；`SUCCESS`/`FAILURE`/`REVOKED` ⇒ 死；**`STARTED` ⇒ unknown（不可判，见下）** |
| broker 的 `unacked` hash 与队列 list 里有没有这个 task_id | 有 ⇒ 还在排队/在跑（含 6h 内尚未重投递的） |
| 队列消息 body 里的 `args[0]` 是否等于该 meeting_id | 该会议还有排队/在跑的后处理消息 ⇒ 活 |

⚠️ **`STARTED` 不能当"活"**：`task_track_started=True` 只在任务**开始时**写一次
`{"status":"STARTED","date_done":null}`，**之后永不更新**。worker 被 OOM/重启杀掉后这个键
永远停在 `STARTED`，而同一 task_id 6 小时后会被重投递并另起一条 run ⇒ 若把 `STARTED`
判成 alive，那条超时 run **永不收割**（正是库里那 5 条的成因）。
⇒ `STARTED` 且不在 broker 里 = **不可判** ⇒ `unknown`，不收割；它由重投递那次执行
跑完把 meta 改成 `SUCCESS`/`FAILURE` 而自然收敛。

⚠️ **重试中的任务不是死任务**：`Task.retry` 抛 Retry 时 `mark_as_retry` 会把结果写成
`RETRY`，而 `countdown=60` 期间消息在 worker 内存定时器里、**不在 broker 的队列 list 中**
（kombu redis 传输无原生 ETA 支持，worker 弹出后自己 `call_at` 排队）。
⇒ 只看 broker 会把"正在重试"误判成死 ⇒ 必须把 `RETRY` 当活。

⚠️ **查询失败 ≠ 查不到**：Redis 不可达时 `query_ok=False` ⇒ 一律返回 `unknown` ⇒ **不收割**。
宁可漏掉一个真死 run（下次再收），也不能把活任务收掉（会把正在跑的会议判死）。

## 另外两件收尾

* **卡在 `started` 的阶段行**：父 run 已是终态却还有 `started`/`finished_at IS NULL` 的阶段行
  ⇒ 按父 run 的终态收尾（2026-12-04 的 `_run_stage` 对 quality 占位就是这么做的）。
* **停在 `processing` 却既没有 running run 也没有活任务的会议**：置 `error` 并写
  `error_reason`，让 `meeting_auto_recovery` 能接手（它只扫 `status='error'`）。
  ⚠️ **重试 countdown 期间的会议属于"活着"** —— `_retry_or_fail` 已把 run 收尾、
  消息又不在 broker 队列里，若按"无 running run + 不在队列"判死就会翻成 error，
  自动恢复随即再派发一次 ⇒ 双流水线同时处理同一场会议。
  所以会议级判活与 run 级**同源**：读该会议最新 run 的 `task_id` 的结果后端。

## 幂等

所有收尾都带 `overall_status == 'running'` / `status == 'started'` 条件，重复跑只会命中 0 行。
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Optional

from app.core.celery import celery_app

logger = logging.getLogger("microbubble.meeting_run_reaper")

# 2026-12-05 修：原先这里写死 `21600`，与 `celery.py` 的
# `broker_transport_options['visibility_timeout']` 是**同一个数字写两遍** ——
# 改配置时收割器会先用错的值跑一轮（阈值偏小 ⇒ 误收割还在跑的长会议；
# 偏大 ⇒ 卡住的 run 多躺几小时），只有测试会红。
# 现在从配置派生，配置改一次两边一起变。
#
# 为什么取它：超过这个时长还没 ack 的消息，broker 自己会重新投递 ——
# 也就是说"到点后同一 task_id 会再跑一次"，第一次那条 run 不可能再有任何进展。
# 不能取更小：长会议全流水线实测约 60 分钟，`task_annotations` 的 time_limit 是 3h
# （prefork 才生效），阈值小于 3h 会误收割还在跑的长会议。
RUN_STALE_SECONDS = int(
    celery_app.conf.broker_transport_options["visibility_timeout"]
)

# 会议级：`status='processing'` 且 `updated_at` 超过这个时长、又没有 running run / 活任务。
# 与 run 级同源：会议卡住的成因就是它那条 run 卡住。
MEETING_STALE_SECONDS = RUN_STALE_SECONDS

# 收割器自己占用的队列（默认队列，由通用 worker 的 threads 池执行，不占会议 worker）
QUEUE_BASES = ("meeting-processing", "celery")
# kombu redis 传输的优先级队列后缀（`Channel.priority_steps = [0, 3, 6, 9]`）
PRIORITY_STEPS = (0, 3, 6, 9)
# `Channel.sep`
QUEUE_SEP = "\x06\x16"

POST_MEETING_TASK_NAME = "app.services.post_meeting_tasks.post_meeting_process"

# 三态
ALIVE = "alive"
DEAD = "dead"
UNKNOWN = "unknown"


# ============================================================================
# 纯函数（不碰 Redis / DB，供测试直接喂样本）
# ============================================================================


def queue_keys(bases: Iterable[str] = QUEUE_BASES) -> list[str]:
    """列出可能承载后处理消息的 Redis 队列键（含 kombu 的优先级后缀）。"""
    keys: list[str] = []
    for base in bases:
        keys.append(base)
        for pri in PRIORITY_STEPS:
            keys.append(f"{base}{QUEUE_SEP}{pri}")
    return keys


def decode_wire_body(body: Any, body_encoding: Optional[str]) -> Any:
    """把 broker 里消息的 body 还原成 Python 对象。

    2026-12-05 实测（在 scratch 队列上真发一条 `post_meeting_process` 再读回原始字节）：
    wire 上的 body 是 **base64 字符串**，`properties.body_encoding == 'base64'`
    （kombu 的 json 序列化器本身不 base64，是 virtual channel 的 `encode_body` 做的）。
    解码后是 `[[259], {}, {"callbacks": null, ...}]` —— args[0] 就是 meeting_id。

    ⚠️ 不要照抄"body 一定是 dict/list"的记忆：`body_encoding` 为 None 时才是原样对象。
    """
    if body is None:
        return None
    if isinstance(body, (bytes, bytearray)):
        body = body.decode("utf-8", errors="replace")
    if isinstance(body, str) and body_encoding and body_encoding.lower() == "base64":
        try:
            body = base64.b64decode(body.encode("ascii")).decode("utf-8")
        except Exception:  # noqa: BLE001 — 坏消息不该让收割器崩
            return None
    if isinstance(body, str):
        try:
            return json.loads(body)
        except Exception:  # noqa: BLE001
            return None
    return body


def task_id_from_raw_message(raw: Any) -> Optional[str]:
    """从 kombu 的 `message._raw`（dict）里取 task id（`headers.id`）。"""
    if not isinstance(raw, dict):
        return None
    headers = raw.get("headers") or {}
    if not isinstance(headers, dict):
        return None
    tid = headers.get("id")
    return str(tid) if tid else None


def task_name_from_raw_message(raw: Any) -> Optional[str]:
    if not isinstance(raw, dict):
        return None
    headers = raw.get("headers") or {}
    if not isinstance(headers, dict):
        return None
    name = headers.get("task")
    return str(name) if name else None


def body_encoding_of(raw: Any) -> Optional[str]:
    """`body_encoding` 在 `properties` 里（kombu `prepare_message` 的 properties 默认值 +
    `_inplace_augment_message` 的写入点），**不在顶层** —— 2026-12-05 实测踩中过。"""
    if not isinstance(raw, dict):
        return None
    props = raw.get("properties")
    if isinstance(props, dict) and props.get("body_encoding"):
        return str(props["body_encoding"])
    # 兜底：少数版本/手工构造的消息会把它放在顶层
    enc = raw.get("body_encoding")
    return str(enc) if enc else None


def meeting_id_from_body(body: Any) -> Optional[int]:
    """从任务 body 里取 `args[0]`（后处理任务唯一的参数是 meeting_id）。"""
    if not isinstance(body, (list, tuple)) or not body:
        return None
    args = body[0]
    if not isinstance(args, (list, tuple)) or not args:
        return None
    try:
        return int(args[0])
    except (TypeError, ValueError):
        return None


def parse_unacked_payload(value: Any) -> tuple[Optional[str], Optional[int]]:
    """解析 `unacked` hash 的 value：`dumps([message._raw, exchange, routing_key])`。

    Returns: (task_id, meeting_id)
    """
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8", errors="replace")
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except Exception:  # noqa: BLE001
            return None, None
    if not isinstance(value, (list, tuple)) or not value:
        return None, None
    raw = value[0]
    tid = task_id_from_raw_message(raw)
    mid = None
    if task_name_from_raw_message(raw) == POST_MEETING_TASK_NAME:
        mid = meeting_id_from_body(decode_wire_body(raw.get("body"), body_encoding_of(raw)))
    return tid, mid


def parse_queue_message(raw_bytes: Any) -> tuple[Optional[str], Optional[int]]:
    """解析队列 list 里的一条消息（wire 上是 `dumps(message)` 的 JSON 文本）。"""
    if isinstance(raw_bytes, (bytes, bytearray)):
        raw_bytes = raw_bytes.decode("utf-8", errors="replace")
    if not isinstance(raw_bytes, str):
        return None, None
    try:
        msg = json.loads(raw_bytes)
    except Exception:  # noqa: BLE001
        return None, None
    if not isinstance(msg, dict):
        return None, None
    tid = task_id_from_raw_message(msg)
    mid = None
    if task_name_from_raw_message(msg) == POST_MEETING_TASK_NAME:
        mid = meeting_id_from_body(decode_wire_body(msg.get("body"), body_encoding_of(msg)))
    return tid, mid


def evaluate_liveness(
    *,
    query_ok: bool,
    task_id: Optional[str],
    meta_found: bool,
    meta_status: Optional[str],
    in_broker: bool,
    meeting_queued: bool,
) -> str:
    """三态判活（见模块 docstring）。

    * `query_ok=False`（Redis 查不到/报错/解析失败）⇒ `unknown`，**不收割**；
    * 结果后端 `RETRY` ⇒ `alive`（重试的 countdown 期间就是 RETRY）；
    * 结果后端 `SUCCESS` / `FAILURE` / `REVOKED` ⇒ `dead`（任务已有终态，**优先于 broker**）；
    * 该 task_id 在 unacked/队列里，或该会议还有后处理消息在排队 ⇒ `alive`
      （消息确实还在 broker 里 ⇒ 不管 meta 写的是什么，它都还没死）；
    * 结果后端 `STARTED` 且**不在** broker 里 ⇒ **`unknown`（2026-12-05 修，审核 #7）**。理由见下；
    * 结果后端键在但**解析不出 status** ⇒ `unknown`（解析失败与查询失败同属"不知道"，
      与 `scan_broker` 的处理一致 —— 不能因为读不懂一个键就把任务判死）；
    * 其余（PENDING / 无 meta 键）且 broker 里也没有 ⇒ `dead`。

    为什么 `STARTED` 不能当 `alive`：`task_track_started=True` 只在任务**开始时**写一次
    `celery-task-meta-<id> = {"status":"STARTED","date_done":null}`，**之后永不更新**。
    worker 进程被 OOM/重启杀掉后，这个键会永远停在 `STARTED` —— 而同一 task_id 6 小时后
    会被 broker 重投递并另起一条 run。于是收割器看到的是「这条 run 超时 6 小时 +
    结果后端说 STARTED」⇒ 恒判 alive ⇒ **这条 run 永不收割**（正是那 5 条卡住的 run）。
    「STARTED 且没在 broker 里」是一个**不可判**的状态，不是「活着」⇒ `unknown`，不收割；
    它会由重投递的执行跑完后把 meta 改成 SUCCESS/FAILURE 而自然收敛。
    """
    if not query_ok:
        return UNKNOWN
    if meta_found and meta_status == "RETRY":
        return ALIVE
    if meta_found and meta_status in ("SUCCESS", "FAILURE", "REVOKED"):
        return DEAD
    if in_broker or meeting_queued:
        return ALIVE
    if meta_found and (meta_status is None or meta_status == "STARTED"):
        # 键在但没人更新它（STARTED）/ 读不懂它（解析失败）⇒ 不收割
        return UNKNOWN
    return DEAD


def should_reap_run(
    *, started_at: datetime, now: datetime, stale_seconds: int = RUN_STALE_SECONDS
) -> bool:
    """超过阈值才进入判活流程（阈值内一律不动）。"""
    return (now - started_at).total_seconds() >= stale_seconds


def terminal_status_for_orphan_stage(parent_run_status: str) -> str:
    """父 run 已终态、阶段行还卡在 started 时，阶段该收成什么。

    与 2026-12-04 `_run_stage` 对 quality 占位的处理一致：父 run 成功 ⇒ 阶段成功。
    父 run 失败 ⇒ 阶段失败（没有别的信息可用，宁可如实说"这个阶段没跑完"）。
    """
    if parent_run_status == "success":
        return "success"
    if parent_run_status == "error":
        return "error"
    return "warning"


# ============================================================================
# Redis 侧读取（唯一会碰 broker 的地方）
# ============================================================================


async def scan_broker(redis_client) -> tuple[set[str], set[int], bool]:
    """扫 broker 的 unacked hash 与队列 list。

    Returns: (task_ids, meeting_ids_of_post_meeting, ok)
    `ok=False` 表示读取失败 **或解析失败** ⇒ 调用方必须把它当成 `unknown`（不收割）。

    2026-12-05 修（审核 #6）：原先「查询成功但某条消息**解析失败**」时，那条消息的
    task_id / meeting_id 都不进集合，而 `ok` 仍为 True ⇒ 配合「结果后端无键」就会被
    判成 `dead` 并收割 —— 与本模块自称的「查询失败 ≠ 查不到」纪律冲突。
    解析失败与查询失败同属「不知道」⇒ 必须让 `ok=False`，整轮不收割。
    """
    task_ids: set[str] = set()
    meeting_ids: set[int] = set()
    try:
        unacked = await redis_client.hgetall("unacked")
        for value in (unacked or {}).values():
            tid, mid = parse_unacked_payload(value)
            if tid is None and mid is None:
                raise RuntimeError("unacked 里有一条消息解析不出 task_id / meeting_id")
            if tid:
                task_ids.add(tid)
            if mid is not None:
                meeting_ids.add(mid)
        for key in queue_keys():
            # 队列不存在时 LRANGE 返回空列表（不报错）
            items = await redis_client.lrange(key, 0, -1)
            for item in items or []:
                tid, mid = parse_queue_message(item)
                if tid is None and mid is None:
                    raise RuntimeError(f"队列 {key} 里有一条消息解析不出 task_id / meeting_id")
                if tid:
                    task_ids.add(tid)
                if mid is not None:
                    meeting_ids.add(mid)
    except Exception as e:  # noqa: BLE001 — 查询失败必须显式表达，不能静默当"查不到"
        logger.warning(f"收割器读取 broker 失败（本轮不收割）: {e}")
        return set(), set(), False
    return task_ids, meeting_ids, True


async def read_task_meta(redis_client, task_id: Optional[str]) -> tuple[bool, Optional[str]]:
    """读结果后端的 meta。

    Returns: (found, status)
    ⚠️ 不用 `backend.get_task_meta()`：它在键不存在时返回 `PENDING`，与"真的在排队"
    无法区分。这里直接读原始键，`found` 表达"键是否存在"。
    """
    if not task_id:
        return False, None
    try:
        key = celery_app.backend.get_key_for_task(task_id)
    except Exception:  # noqa: BLE001
        key = f"celery-task-meta-{task_id}"
    try:
        raw = await redis_client.get(key)
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"读取任务结果键失败: {e}") from e
    if raw is None:
        return False, None
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", errors="replace")
    try:
        meta = json.loads(raw)
    except Exception:  # noqa: BLE001
        return True, None
    return True, (meta.get("status") if isinstance(meta, dict) else None)


# ============================================================================
# 收割主体
# ============================================================================


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def _reap_once(redis_client, *, dry_run: bool = False) -> dict:
    from sqlalchemy import select

    from app.core.celery_db import create_celery_engine_and_session
    from app.models.meeting import Meeting
    from app.models.meeting_processing import MeetingProcessingRun, MeetingProcessingStage
    from app.services.meeting_processing_service import MeetingProcessingService

    now = _now()
    cutoff = now - timedelta(seconds=RUN_STALE_SECONDS)
    meeting_cutoff = now - timedelta(seconds=MEETING_STALE_SECONDS)
    report: dict[str, Any] = {
        "scanned_runs": 0,
        "reaped_runs": [],
        "skipped_alive": [],
        "skipped_unknown": [],
        "reaped_stages": [],
        "reaped_meetings": [],
        "broker_ok": True,
        "dry_run": dry_run,
    }

    task_ids_in_broker, meetings_queued, broker_ok = await scan_broker(redis_client)
    report["broker_ok"] = broker_ok

    engine, session_factory = create_celery_engine_and_session()
    try:
        async with session_factory() as db:
            owner = MeetingProcessingService(db)

            # ---------- 1) 超时仍在 running 的 run ----------
            rows = (await db.execute(
                select(MeetingProcessingRun).where(
                    MeetingProcessingRun.overall_status == "running",
                    MeetingProcessingRun.finished_at.is_(None),
                    MeetingProcessingRun.started_at < cutoff,
                )
            )).scalars().unique().all()
            report["scanned_runs"] = len(rows)

            for run in rows:
                if not should_reap_run(started_at=run.started_at, now=now):
                    continue
                try:
                    meta_found, meta_status = await read_task_meta(redis_client, run.task_id)
                except RuntimeError as e:
                    # 读 meta 失败 ⇒ 与 broker 失败同级：这一条判 unknown，不收割
                    logger.warning(f"run {run.id} 判活失败（不收割）: {e}")
                    report["skipped_unknown"].append(run.id)
                    continue
                verdict = evaluate_liveness(
                    query_ok=broker_ok,
                    task_id=run.task_id,
                    meta_found=meta_found,
                    meta_status=meta_status,
                    in_broker=bool(run.task_id and run.task_id in task_ids_in_broker),
                    meeting_queued=run.meeting_id in meetings_queued,
                )
                if verdict == ALIVE:
                    report["skipped_alive"].append(run.id)
                    continue
                if verdict == UNKNOWN:
                    report["skipped_unknown"].append(run.id)
                    continue
                # dead ⇒ 收尾（先收阶段行，再收 run）
                #
                # ⚠️ 显式查询，不用 `run.stages` —— async session 里惰性关系在属性访问时
                # 做同步 IO ⇒ `MissingGreenlet`（本仓已踩过同类坑）。
                stuck_stages = (await db.execute(
                    select(MeetingProcessingStage).where(
                        MeetingProcessingStage.run_id == run.id,
                        MeetingProcessingStage.status == "started",
                        MeetingProcessingStage.finished_at.is_(None),
                    )
                )).scalars().all()
                for st in stuck_stages:
                    if not dry_run:
                        await owner.finish_stage(
                            st, status="error",
                            error=RuntimeError("run 已超时且任务不再存活"),
                        )
                if not dry_run:
                    await owner.fail_run(
                        run,
                        "收割器：任务已超时且判活为死（worker 进程死亡后 broker 已重投递，"
                        "另起了一条 run；本条永远不会有进展）",
                        metrics={
                            "reaped_by": "meeting_run_reaper",
                            "task_id": run.task_id,
                            "meta_status": meta_status,
                        },
                    )
                report["reaped_runs"].append(run.id)
                logger.warning(
                    f"收割 run {run.id}（meeting={run.meeting_id}, task_id={run.task_id}, "
                    f"meta={meta_status}）"
                )

            # ---------- 2) 父 run 已终态、阶段行仍卡 started ----------
            orphan_stages = (await db.execute(
                select(MeetingProcessingStage, MeetingProcessingRun)
                .join(MeetingProcessingRun,
                      MeetingProcessingRun.id == MeetingProcessingStage.run_id)
                .where(
                    MeetingProcessingStage.status == "started",
                    MeetingProcessingStage.finished_at.is_(None),
                    MeetingProcessingRun.overall_status.in_(["success", "warning", "error"]),
                )
            )).all()
            for st, parent in orphan_stages:
                target = terminal_status_for_orphan_stage(parent.overall_status)
                if not dry_run:
                    await owner.finish_stage(
                        st, status=target,
                        finished_at=parent.finished_at or _now(),
                    )
                report["reaped_stages"].append(st.id)
                logger.warning(
                    f"收割阶段行 {st.id}（run={parent.id} 已 {parent.overall_status}，"
                    f"阶段停在 started ⇒ {target}）"
                )

            await db.commit()

            # ---------- 3) 停在 processing 且没有任何活任务的会议 ----------
            stuck = (await db.execute(
                select(Meeting).where(
                    Meeting.status == "processing",
                    Meeting.updated_at < meeting_cutoff,
                )
            )).scalars().all()
            for m in stuck:
                running = (await db.execute(
                    select(MeetingProcessingRun.id).where(
                        MeetingProcessingRun.meeting_id == m.id,
                        MeetingProcessingRun.overall_status == "running",
                    ).limit(1)
                )).first()
                if running:
                    continue
                if not broker_ok:
                    report["skipped_unknown"].append(f"meeting:{m.id}")
                    continue
                if m.id in meetings_queued:
                    continue
                # 2026-12-05 修：**重试 countdown 期间的会议不能被翻成 error**。
                # `_retry_or_fail` 在重试前把当前 run 收尾成 error、会议**保持 processing**，
                # 而 countdown（60s）期间消息在 worker 内存定时器里、**不在 broker 队列**，
                # 下一轮 run 还没建 ⇒ 上面三条判据（无 running run / broker 可读 / 不在队列）
                # **全部通过**，旧实现会把它翻成 error ⇒ `meeting_auto_recovery` 随即再派发一次
                # ⇒ 同一场会议被两条流水线同时处理（双倍 GPU + 结果互相覆盖）。
                # 判据与 run 级**同源**：拿该会议最新一条 run 的 task_id 读结果后端，
                # `RETRY` ⇒ alive、`STARTED`/读不懂 ⇒ unknown，一律不动。
                latest = (await db.execute(
                    select(MeetingProcessingRun)
                    .where(MeetingProcessingRun.meeting_id == m.id)
                    .order_by(MeetingProcessingRun.id.desc())
                    .limit(1)
                )).scalar_one_or_none()
                meta_found, meta_status = False, None
                if latest is not None and latest.task_id:
                    try:
                        meta_found, meta_status = await read_task_meta(redis_client, latest.task_id)
                    except RuntimeError as e:
                        logger.warning(f"会议 {m.id} 判活失败（不收割）: {e}")
                        report["skipped_unknown"].append(f"meeting:{m.id}")
                        continue
                verdict = evaluate_liveness(
                    query_ok=broker_ok,
                    task_id=latest.task_id if latest is not None else None,
                    meta_found=meta_found,
                    meta_status=meta_status,
                    in_broker=False,          # 队列判据已在上面用过（meetings_queued）
                    meeting_queued=False,
                )
                if verdict == ALIVE:
                    report["skipped_alive"].append(f"meeting:{m.id}")
                    continue
                if verdict == UNKNOWN:
                    report["skipped_unknown"].append(f"meeting:{m.id}")
                    continue
                if not dry_run:
                    m.status = "error"
                    m.error_reason = (
                        "处理超时且没有任何存活的后处理任务（收割器收尾；"
                        "会议自动恢复会按分类决定是否重跑）"
                    )[:500]
                report["reaped_meetings"].append(m.id)
                logger.warning(f"收割会议 {m.id}：processing 但无 running run / 无活任务 ⇒ error")

            await db.commit()
    finally:
        try:
            await engine.dispose()
        except Exception:  # noqa: BLE001
            pass

    return report


@celery_app.task(name="app.services.meeting_run_reaper.reap_stale_meeting_runs")
def reap_stale_meeting_runs(dry_run: bool = False):
    """Celery beat 调度：收尾超时且已无存活任务的 run / 阶段 / 会议。

    `dry_run=True` 只打印计划不写库（供运维手动核对；beat 永远用默认 False）。
    """
    import redis.asyncio as aioredis

    from app.config import settings

    logger.info(f"开始收割卡住的会议处理运行（dry_run={dry_run}）")

    async def _main():
        client = aioredis.from_url(settings.REDIS_URL, decode_responses=True)
        try:
            return await _reap_once(client, dry_run=dry_run)
        finally:
            await client.aclose()

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        report = loop.run_until_complete(_main())
        logger.info(f"收割完成: {report}")
        return report
    finally:
        loop.close()
