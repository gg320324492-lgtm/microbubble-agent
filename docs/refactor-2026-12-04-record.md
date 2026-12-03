# 2026-12-03 ~ 12-04 底层重写记录

> 起因：会议 303 卡在 `recording`（分片完整落库却无人收尾）→ 逐层追查后发现
> **同类缺陷在多条路径重复出现**，且根因是「同一份状态由多个写入者各写子集」。
> 主指挥指示：不要再打补丁，从底层重写；项目近期无人使用，可放心改。
>
> 本文件记录**已改造**与**尚未改造**的内容，防止遗忘。
> 判据纪律：凡「改完一处」必须 `grep` 同判据的所有消费点（类 20.260）。

---

## 一、已改造

### 1. 会议音频四字段收敛到单一所有者（本轮核心）

**根因**：`audio_url` / `upload_status` / `media_duration_seconds` / `audio_duration`
这四个字段原本由 `upload_audio`、`merge_chunks_endpoint`、`stop_recording`
三个端点**各写自己记得的子集** ⇒ 字段必然漂移。

**改造**：新建 [`app/services/meeting_audio.py`](../app/services/meeting_audio.py)

| 函数 | 职责 |
|---|---|
| `probe_duration_after_remux()` | 探测的**唯一入口**。顺序固定 `remux → 下载 → ffprobe` |
| `apply_audio_ready()` | 四字段**一次性写全**，不存在「只写子集」的入口 |
| `clear_audio_state()` | 与 apply 对称的**唯一清空入口** |
| `recording_session_seconds()` | 录音会话墙钟的**唯一合法来源**（从时间戳算） |

端点不再直接碰这四个字段（`grep` 直写 = 0）。净删约 2400 字符的重复实现。

**语义变更（重要）**：`audio_duration` 从「录音会话墙钟差」改为**镜像**
`media_duration_seconds`。墙钟差这个说谎概念在音频时长上被彻底删除
（303 记 359s / 真实 5.8s；246 记 3356s / 真实 1705s）。

**测试分两层**：`tests/test_meeting_audio.py`（模块行为，11 例）+
端点测试只 patch `apply_audio_ready` 接缝（58 例）。69 例全过。

### 2. 录音收尾链路（前端）

| 缺陷 | 根因 | 修复 |
|---|---|---|
| 303 静默放弃收尾 | `doStop()` 在 `stop()` 返回 null 时只停心跳、不 emit `audio-ready` | 构造空 blob 触发父组件 finalize |
| 303 finalize 不查服务端 | 本地 stats 全 0 时跳过 `/upload-status` 查询 | 空 blob 时无条件查服务端 |
| 307 长会议收尾链断 | `await stop()` + `await chunkedRecorder.stop()` 串行阻塞十几秒，页面卸载打断 | 有实时分片时**立即** emit，本地清理转后台 |

验证：308（24.5min / 1447 片）、309（1h41m / 5954 片）自动收尾成功。

### 3. 历史数据回填

9 场会议时长字段说谎，已用 `download → ffmpeg -c copy remux → ffprobe` 回填真值。
备份表 `meetings_backup_pre_duration_backfill_20261204`。
回填后全库 28 场有音频会议 **0 个 NULL、0 个不一致**。

### 4. 失败会议自动恢复（新功能）

`app/services/meeting_auto_recovery.py`，15 分钟定时扫描：

- **内容失败永不重试**（无语音 / 全程静音 / 未采集到音频）—— 309 一次 GPU ASR
  跑 29 分钟，重试两次白烧 1 小时
- **重试上限 2 次**：数 `meeting_processing_runs`（1 初始 + 2 自动）+ Redis 派发计数
  双重把关，**零 schema 变更**
- **303/307 模式**（分片完整但从未 merge）先自动 merge 再判定
- 判据全部同源 `evaluate_recovery()`，不在任务里另写一套

自查修掉本模块自身两个缺陷：并发双派发（改条件 UPDATE 抢锁）、
`runs` 计数在 `start_run` 之前失败时不增长导致无限重试（加 Redis 派发计数）。

### 5. 质量门禁 `audio_drift` 恢复意义

`recording_duration_seconds` 全仓无写入方 ⇒ 门禁靠回退 `audio_duration` 才偶然生效；
`audio_duration` 变镜像后 drift 恒为 0，**门禁形同虚设**。

修法：墙钟改从时间戳算（`recording_session_seconds`），两个写入方共用同一函数；
算不出来记 `None`（类 20.250 ②：算不出来 ≠ 0）；
**物理约束**：只在「媒体 ≤ 墙钟」时判 drift —— 真实录音不可能在 33 秒会话里
产出 2.5 小时音频，导入会议（283 媒体 9216s / 墙钟 33s）的时间戳记的是导入窗口。

### 6. 孤儿清理提示同源

`audio_url` 为空时（303/307 模式）原提示「可用 POST /reprocess」会返 400。
改为读 `evaluate_recovery` 的 `can_reprocess` 生成提示。

### 7. 删除「项目动态」死代码（用户确认不再使用）

净删 2585 行：路由 + 侧栏印章入口 + `isoWeek` + `.stamp` 样式 +
`ProjectStatsView.vue`(929) + `MobileProjectStatsView.vue`(295) +
`changelog.json`(1103) + 冗余视觉测试 + 基线截图 + `route-warm` 条目。

保留 `useKbMonitor.js`（`KbMonitorView` 自有路由 `admin/kb-monitor` 仍在用）。

### 8. 文档订正

- CLAUDE.md D2②「失败卡片含补救按钮 / 补救动作判定与后端守卫同源」——
  实测**三处与代码不符**，已就地订正（两端卡片零按钮且是刻意终态设计；
  `meetingFailure.js` 不算 `can_reprocess`；后端 `recovery` 字段前端从未消费）
- 新增铁律：类 20.257（探测顺序）、20.258（本地 blob 丢失不得静默放弃）、
  20.259（bind mount 改后端必须重启）、20.260（同族缺陷要 grep 全路径）

---

## 二、尚未改造 / 待决

### A. 需要用户拍板（我不会自行决定）

| 事项 | 现状 | 说明 |
|---|---|---|
| **`AuditLogView.vue` / `AnalyticsView.vue` 孤儿** | 唯一入口是已删的「项目动态」 | 注释写「admin/audit 路由已删，改用 `/project-stats?tab=audit`」。删除后无入口。是否一并删除？ |
| **前端失败卡片补救入口** | 刻意零按钮（终态设计） | 303/307 证明用户无法自救，只能找运维。若放开必须**直接消费后端 `recovery`**，不要在前端另写判据 |
| **存量会议 `quality_status` 是否重算** | drift 门禁恢复后，307 会从 pass 变 warn | 需 `scripts/reeval_meeting_quality.py --write`；属数据操作 |

### B. 已识别但未改

| 事项 | 位置 | 说明 |
|---|---|---|
| 会议通知能力不存在 | `notification_service.py` | 2026-10-13 主指挥裁定不做；`FileMention.file_id` FK 指向 `knowledge.id`，会议进不去。自动恢复因此用**定时扫描**替代「失败通知触发」 |
| `upload_status` 仍有端点直写 | `meeting_recording.py` | `uploading` / `failed` / `never_uploaded` / `cancelled` 四种状态迁移未收敛进 `meeting_audio`（`apply_audio_ready` 只管 `completed`） |
| 其它界面未系统排查 | `web/src/views/**` | 本轮只按用户指出的「项目动态」删了死代码，未做全量 UI 审查 |
| `ensure_faststart_async` 死函数 | `app/services/faststart.py` | 两条路径改用 `await run_faststart` 后已无生产调用方；定义保留（模块公开 API） |
| 声纹 / RAG / 其它模块 | — | 本轮未审查 |

---

## 三、验证方式（可复跑）

容器缺 `pytest-asyncio` 时用 `-c /app/pytest.ini` 指定配置（否则 rootdir 探测失败
导致 async 用例全红）：

```bash
MSYS_NO_PATHCONV=1 docker exec -w /app microbubble-agent-app-1 \
  python -m pytest /tmp/test_meeting_audio.py -q -p no:cacheprovider -c /app/pytest.ini
```

**改后端代码必须重启容器**（类 20.259）：`app/` 是 bind mount，磁盘文件立即更新
但运行中的 Python 进程仍持有旧模块。
