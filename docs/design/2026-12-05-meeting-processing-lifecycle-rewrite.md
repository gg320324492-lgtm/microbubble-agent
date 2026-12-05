# 会议处理运行/阶段生命周期底层重写（2026-12-05）

> 范围：`meeting_processing_runs` / `meeting_processing_stages` 的写入归属、
> Celery 重试语义、卡住 run 的定时收割、历史归一与数据库约束。
> 主指挥拍板的设计：「历史归一 + 定时收割器 + 启用重试」。

## 1. 重写前的问题（全部实测，2026-12-05）

### 1.1 四个写入方各写子集

| 写入方 | 原来写什么 |
|---|---|
| `app/services/meeting_processing_service.py` | run/stage 全部字段（基准） |
| `app/services/meeting_reprocessing_service.py` | 自己造 `MeetingProcessingStage(...)`、自己写 `status/finished_at/latency_ms`、自己写 `run.overall_status/finished_at`、自己写 `meeting.last_processing_run_id` |
| `app/services/post_meeting_tasks.py` 失败路径 | 自己开 engine/session 裸写 `run.overall_status/finished_at/metrics` |
| `scripts/reeval_meeting_quality.py` | 裸写 `run.metrics`（第三个写 metrics 的地方） |

⇒ 同一个字段多种写法、同一个 metrics 键三种形状（类 20.250 ⑤）。

### 1.2 瞬时重试从未跑过

worker 日志关键字计数（`docker logs microbubble-agent-celery-meeting-worker-1`）：

| 关键字 | 次数 |
|---|---|
| `后处理瞬时错误` | **0** |
| `重试耗尽` | **0** |
| `后处理阶段失败（永久错误）` | 7 |
| `后处理失败` | 10 |

根因两层（读容器内 celery 5.3.6 源码确认）：

1. `_run()` 里 `raise self.retry(...)` 抛的 `Retry` 被**任务级** `except Exception`
   接住 ⇒ 推 error 进度 + `return {"status": "error"}` ⇒ **Celery 记 SUCCESS**、
   run 停在 `running`、会议停在 `processing`。
2. `except self.MaxRetriesExceededError` 是**死代码**：`Task.retry(exc=e)` 在次数用尽时
   走 `raise_with_context(exc)`，重抛**原始异常**，永远不抛 `MaxRetriesExceededError`
   （MRO 上 `MaxRetriesExceededError` 也不是 `Retry` 的子类）。

### 1.3 卡住的 run 的真实成因

5 行 `running` 且 `finished_at IS NULL`（run 60/117/118/122/123）**不是任务卡住**：

1. 第一次执行的 worker 进程死了；
2. `task_acks_late=True` ⇒ 消息留在 broker 的 `unacked` hash 里；
3. `visibility_timeout=21600` 到期后 kombu `restore_visible` 重新投递；
4. 第二次执行**另起了一条 run**（同 task_id）并成功；
5. 第一次那条 run 没人收尾。

证据：5 行都各有**同 task_id 的更晚且成功的 run**（60→62、117→129、118→130、
122→131、123→132），且它们的结果后端键早已过期（`found=False`）。

## 2. 设计

### 2.1 单一所有者

`app/services/meeting_processing_service.py` 成为唯一写入者，提供：

| 方法 | 用途 |
|---|---|
| `start_run` | 建 run（校验 `running`） |
| `finish_run` / `fail_run` | 收尾 run（`metrics` 合并语义；`finished_at` 可注入给历史归一） |
| `update_run_metrics` | 只合并 metrics，不动状态 |
| `attach_to_meeting` | 写 `meetings.last_processing_run_id` |
| `start_stage` / `finish_stage` | 阶段行（`finished_at` 可注入给历史归一） |

词汇表常量（`RUN_STATUSES` / `STAGE_STATUSES` / `MEETING_TO_RUN_STATUS`）也在这里。
`post_meeting_tasks` 仍 `from ... import MEETING_TO_RUN_STATUS` 再导出，既有调用方不受影响。

结构守卫：`tests/test_meeting_processing_single_owner.py`（AST 扫 `app/` + `scripts/`）。

### 2.2 启用重试

```
瞬时错误（TRANSIENT_ERRORS 按类型判）
  └─ _retry_or_fail()
       ├─ 收尾当前 run → error（原因写明第几次重试）；会议**保持 processing**
       ├─ 次数没用尽 → raise task.retry(exc, countdown=60) → Retry 穿到任务级
       │     `except Retry: raise`（必须先于 `except Exception`）
       └─ 次数用尽   → task.retry 抛原始异常 → 永久错误路径
```

永久错误路径 `_fail_run_and_meeting()`：收尾 run（含卡在 `started` 的阶段行）→
`meetings.status='error'` + `error_reason` → 推 `DONE/error` 进度 → raise（Celery 记 FAILURE）。

任务级 handler **不再** `return {"status": "error"}` —— 那会把 FAILURE 伪装成 SUCCESS。

### 2.3 定时收割器

`app/services/meeting_run_reaper.py`，beat 每 30 分钟，**三态判活**：

| 证据 | 判据 |
|---|---|
| 结果后端 `celery-task-meta-<task_id>` | `STARTED`/`RETRY` ⇒ 活；`SUCCESS`/`FAILURE`/`REVOKED` ⇒ 死 |
| broker `unacked` hash + 队列 list | 含该 task_id ⇒ 活 |
| 队列消息 `args[0]`（仅 `post_meeting_process`） | 该会议还有排队消息 ⇒ 活 |
| **查询失败** | `unknown` ⇒ **不收割** |

阈值 = `visibility_timeout`（21600s，从 `celery_app.conf` 读，不写死）。

另外收尾两类：父 run 已终态却卡在 `started` 的阶段行；`processing` 但既无 running run
也无活任务的会议（写 `error_reason` 让 `meeting_auto_recovery` 接手）。

`dry_run=True` 只报告不写库（供运维核对）。

### 2.4 历史归一 + 数据库约束

`scripts/backfill_meeting_processing_runs.py`（默认 dry-run，`--write` 才写）：

* 15 行 `completed` → `success`；1 行 `cancelled`（run 127）→ `error`；
* 5 行超时 `running` → `error`（`metrics.superseded_by_run_id` 记证据）；
* 2 个卡住的阶段行（330/331）→ `success`，`finished_at` 取父 run 的结束时刻；
* 会议 255 指针 84 → 106；
* 23 行孤儿 run **只报告不删**。

安全：同一事务里**先建备份表再改 ORM 对象**（否则 autoflush 会把改后行刷进备份）；
备份表已存在且仍有行要改 ⇒ 拒绝执行；写后回读四条判据，不满足非零退出。

`alembic/versions/160_meeting_proc_status_checks.py`（接 159）：
`overall_status` / `status` 的词汇表 CHECK + `running ⇔ finished_at IS NULL`、
`started ⇔ finished_at IS NULL` 两条不变量。前置条件不满足就 raise 并提示先跑回填。

## 3. 实测验证（2026-12-05，只读 / dry-run）

* 回填 dry-run：`run_status=21 stage_finish=2 pointer_fix=1`，与上面逐条对上。
* 收割器 dry-run：`reaped_runs=[60,117,118,122,123]`、`reaped_stages=[330,331]`、
  `reaped_meetings=[]`、`broker_ok=True`。
* 迁移前置条件：`run 词汇表外: completed 15 / cancelled 1`（正是回填要清的那批）、
  `stage 词汇表外: []`、两条不变量违规均为 0。
* `alembic heads` = `160_meeting_proc_status_checks`（单 head）。

## 4. 需要主会话执行的写库动作

见交付报告（顺序：先回填 `--write`，再 `alembic upgrade head`，最后重启 worker）。

## 5. 已知未处置（只报告）

* 23 行孤儿 run（`meeting_id` 指向不存在的会议）—— 库里没有这个外键，删不删由主会话定。
* `task_acks_late=True` + `--pool=solo` 的组合本身仍是"worker 死后 6h 才重投递"的根因；
  收割器只是让状态不再说谎，不改变这个重投递延迟。
* 会议 worker 是 `--pool=solo --concurrency=1`：长会议跑着时它不接任何别的消息；
  收割器因此路由到默认队列 `celery`（通用 worker 的 threads 池执行）。
