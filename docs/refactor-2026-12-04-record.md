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

⚠️ 2026-12-04 补：删除后 **Playwright 两条基线没同步**，CI 红了两轮
（`7751d14bc` / `b2effb858`，均在本次转录修复之前就红）：

- a11y `render-evidence`：10 个桌面用例（5 页面 × 2 桌面 project）一致 **−26 字符 / −7 可见元素**
  = 侧栏印章卡；3 个移动 project 不受影响。已把 10 个基线文件改成实测值。
- `desktop-1280-01-list` 截图：差异是印章卡 + 评论框占位符（旧基线录在未登录态，
  其余 13 张是登录态）⇒ 直接用 **CI 钉死容器产出的 actual 图**替换基线，不在本机重录
  （本机 Windows 环境与钉死容器不同，重录必然再红）。
  其余视口之所以没红：印章的像素差（约 2329 px）只在 1280×800 下超过 0.2% 阈值。

### 8. 文档订正

- CLAUDE.md D2②「失败卡片含补救按钮 / 补救动作判定与后端守卫同源」——
  实测**三处与代码不符**，已就地订正（两端卡片零按钮且是刻意终态设计；
  `meetingFailure.js` 不算 `can_reprocess`；后端 `recovery` 字段前端从未消费）
- 新增铁律：类 20.257（探测顺序）、20.258（本地 blob 丢失不得静默放弃）、
  20.259（bind mount 改后端必须重启）、20.260（同族缺陷要 grep 全路径）

### 9. 删除 7 个死视图 + 连带孤儿（2026-12-04，用户看截图后确认全部不用）

删除前**逐个截图取证**（用户据截图判断），7 个视图全部零引用
（router 命中 0、全仓无 import、未作组件使用）：

| 文件 | 界面 |
|---|---|
| `admin/AuditLogView.vue` | 审计日志（唯一入口是已删的「项目动态」） |
| `admin/QaBenchR10Monitor.vue` | qa-bench 灰度监控（仍在 5min 轮询，但无入口） |
| `commercial/BillingView.vue` | 商业化订阅（支付全是 mock） |
| `commercial/PaymentMethodSelector.vue` | 选择支付方式（价格渲染成 ¥NaN） |
| `commercial/PaymentResultView.vue` | 支付成功 |
| `mobile/MobileTaskView.vue` | 移动端任务管理（已并入 Dashboard） |
| `mobile/commercial/MobileSubscriptionView.vue` | 订阅套餐 |

**连带孤儿**：`commercial/PlanSelector.vue` —— 其唯一引用者是被删的 `BillingView`。
两个 commercial 目录删空后一并移除。

**同步修**：`web/tests/e2e/mobile_dark_v33.spec.js` 移除已删的 MobileTaskView 条目
（否则读不到文件必失败），注释与 console.log 改为动态计数。

**同批删除（用户看截图后追加批准）**：`AnalyticsView.vue` + 14 个存量孤儿
+ 3 个专测它们的测试文件，见下方第 10 项。

### 16. speaker_stats 形状漂移导致分析端点 500（2026-12-04，用户批准「两者都做」）

**发现方式**：不靠「7 个写入方所以有风险」的理论推断，而是**验数据不变量** ——
从 transcript 重算说话人统计与库内值比对。首版脚本崩在 `KeyError: 'turn_count'`，
**崩溃本身就是发现**：同一个字段有多种形状。

**实测（44 场有 speaker_stats 的会议）**：
- **3 种形状**：完整形状 32 场 / 旧形状 `{char_count,name,turn_count}` 11 场 /
  第三种 `{dist,name,total_segments}` 1 场（会议 203）
- **13 场过不了 `List[SpeakerStatsItem]` 强类型校验** ⇒
  `GET /meetings/{id}/analytics`（`response_model=MeetingAnalyticsResponse`）**返回 500**
- 其中 1 场（273）形状完整但 `avg_turn_length=24.8` 是 float，schema 要 int

**两步修（用户批准「两者都做」）**：
1. **schema 止血**：`word_count` / `speaking_ratio` / `avg_turn_length` 改带默认值，
   `avg_turn_length` 改 `float`（接受 24.8）。校验失败 **13 → 1**（只剩 203 缺 `turn_count`）。
2. **数据回填**：13 场从 transcript 重算写回。**前置比对**（我承诺差异大先报）——
   12 场名字完全一致（纯形状升级）；仅 203 是**纯增量**（3 人 → 4 人，新增 `发言人?`，
   原有名字全保留，不丢人工裁决）。备份表 `meetings_backup_pre_speaker_stats_backfill_20261204`。

**验证**：校验通过 **44 / 44，失败 0**（回填前 43/1，再往前 31/13）。

⇒ **纪律**：**判「多写入方是否有害」不能靠推断，要验数据不变量**（从源头重算 vs 库内值）。
本次首版脚本的 `KeyError` 崩溃比任何静态分析都更早暴露了形状漂移 ——
**探针崩溃往往是发现的开始，不要当"脚本写错了"草草改掉**。

### 15. 修「删文件打红的 Python 测试」+ 记录我的第二个盲区（2026-12-04）

删了（用户批准）commercial views 目录 / `AuditLogView.vue` / `QaBenchR10Monitor.vue` 后，
Server Tests Baseline 出现 **5 个失败**，全部是 `tests/` 里的测试**硬断言这些文件存在**。

**我的盲区（同一类错误第二次）**：前一轮补查了前端 `web/src/**/__tests__`
（并因此发现 4 个测试引用被删文件），但**没有查 Python 的 `tests/` 目录** ——
那里同样有测试断言前端文件存在。

修法（三处都只测被删文件 ⇒ 删测试本身，并同步修连锁的「用例数守恒」断言）：

| 文件 | 处理 |
|---|---|
| `test_w78_saas_deployment_e2e.py` | 删 `test_07_commercial_views_exist`；summary print 里「4 commercial views」订正为已删除 |
| `test_w86_mini_13_d_audit_p0_e2e.py` | 删 `test_p3_audit_log_view_...`（26 行） |
| `test_qa_bench_240_questions_e2e.py` | 删 `TestDashboardIntegration`（35 行 / 3 case）+ `test_19_cases_summary` 断言 **19 → 16** 并改名（该类占 3 case，不改则修一处红一处） |

**系统清扫结论**：其余引用被删文件的 Python 测试**不会红** ——
`test_billing_payment_mock_e2e.py` 整文件已归档（`pytest.skip(allow_module_level=True)`）。

**另有一个既有 flaky（非本次引入）—— 已定位并修复**：
`tests/rag/test_rag_query_cache_e2e.py::test_e2e_03_ttl_set_correctly` 断言
`0 < ttl <= 60` 却拿到 `-2`（Redis 里 `-2` = key 不存在）。

**决定性证据（先证明与本轮改动无关）**：它只在 `d40910b7e` 那次 run 失败，
在 `7faee8759`（前一次）与 `090f5f88c`（后一次）都通过，而这三个 commit
都没碰 RAG 缓存任何文件 ⇒ 间歇性失败。

**真根因（跨实例取 key）**：`BaseSemanticCache._exact_cache_key` 的 key 里含
`self._kb_version_snapshot()`（知识库版本号），而
  * `set()` / `get()` 用**调用它的那个实例**算 key；
  * 模块级 `_exact_cache_key(...)` 委托给 `get_rag_query_cache()` **单例**算 key。

测试用「自建实例」写、用「单例」算 key 去读 ⇒ 两实例 KB 版本快照不同则 key 对不上。
两者版本恰好都是 0 时 key 相同 ⇒ **时过时不过**。

**修两处**（`dcf4ae4cb`）：
- `test_e2e_03`：key 改用 `cache._exact_cache_key(...)`（写它的实例）
- `test_e2e_17`：同样修 —— 它更隐蔽：写坏 JSON 后断言读到 None，
  而 key 对不上时「读不到 key」也返 None ⇒ **假通过**（测的不是坏 JSON 降级）

⇒ **纪律**：**凡「写入用 A 实例、读取用 B 实例算 key」的测试都不可信** ——
两处症状不同（一个 flaky、一个假通过），根因同一个。

⇒ **纪律**：**删除任何文件后必须同时扫三处测试**：
`web/src/**/__tests__` + `web/tests` + **`tests/`（Python）** ——
后两处都会断言前端文件存在。判据用「硬断言 vs skip 守卫」区分，不靠猜。

### 14. 上传状态三字段的写入权完整收拢（2026-12-04，用户批准「完整收拢」）

收拢前 `upload_status`(8 处) / `last_chunk_index`(4 处) / `total_chunks`(4 处)
散落在 4 个文件，其中**两条重置路径写出了不同的 `total_chunks`**
（`reset_chunks` 写 `0` / `cancel_recording` 写 `None`）—— 同一个「无分片」语义两种值。

**新增 7 个迁移函数**（`meeting_audio.py` 成为这三个字段的唯一写入者）：
`init_audio_state` / `mark_chunk_received` / `mark_oneshot_uploaded` /
`mark_upload_failed` / `mark_never_uploaded` / `mark_cancelled` /
`mark_audio_ready_as_is`；并扩展 `clear_audio_state` 一并管分片计数器。

**替换 9 个写入点**：`start_recording` / `upload_audio` / `upload_audio_chunk` /
`reset_chunks` / `merge_chunks`(失败) / `stop_recording`(never_uploaded + 自动 merge 失败) /
`cancel_recording` / `orphan_meeting_cleanup`(auto_finalize)。

**已核实**：没有任何代码靠 `total_chunks is None` 区分语义（唯一读取点
`meeting.py:132` 把 None 与 0 同等对待）⇒ 统一成 0 安全。

**验证**：AST 扫描确认三字段在 `meeting_audio` 之外**零直接写入**；
4 个相关测试文件 **82 passed**（2 个 `FileNotFoundError` 是容器缺仓库文件的既有问题）。

⚠️ **过程中我自己踩的坑**：第一版脚本断言「两处 merge-failed」但只匹配到 1 处 ——
两处**缩进不同**（`merge_chunks_endpoint` 里 8 空格 / `stop_recording` 自动 merge 里
12 空格）。脚本是分步写文件的，失败时 `meeting_audio.py` 已改而调用点未改，
仓库一度处于「函数已加、无人调用」的半完成状态。**教训：分步写文件的脚本失败后
必须先确认每个文件的实际状态，不能假设「失败就等于没改」。**

### 12. 删除 speaker-map 端点 + 危险函数（2026-12-04，用户批准）

`POST /meetings/{id}/speaker-map` 调用的 `reanalyze_with_speakers` 会把 transcript
重建成**只含 `{"speaker","text"}`**，丢掉 `start` / `end` / `speaker_label`
（CLAUDE.md H.9 明确「别用它」）。

**取证**：唯一调用方是该端点；**无前端调用**（grep 命中的 3 处全是
`SpeakerMappingPanel.vue` 的 CSS 类名，属「提及 vs 用法」的区分）；
无测试调用；任何登录用户可对任意会议调用（`meeting.py` 全文件 0 处归属守卫）。

**删除**：端点 + `reanalyze_with_speakers`（55 行）+ 随之变成死代码的
`SpeakerMapRequest`（schema 类 + import）。正确路径
`transcript_editor.update_transcript_speaker` 已存在。
`meeting_speaker_adjudication.py` 的注释订正为「已删除 + 教训仍成立」。

### 13. 删除 9 张遗留表（2026-12-04，用户批准「全删 9 张」）

迁移 `158_drop_legacy_tables`（幂等，先查存在性）。共同特征：
**有数据、无 ORM 模型、无主键**。

| 表 | 行数 | 性质 |
|---|---|---|
| `t_a` / `t_a3` / `t_b` / `t_b3` | 1~2 | 测试残留 |
| `knowledge_formulas` / `formula_categories` | 229 / 24 | 公式功能（2026-09-13 下线） |
| `meeting_templates` | 4 | 模板管理已并入 /meetings 的 TemplatesPanel |
| `member_enrollment_candidates_*` ×2 | 各 201 | 声纹实验产物 |

**安全性已核实**：全库 6 个 FK 无一指向/来自这些表 ⇒ `DROP TABLE` 不需要 CASCADE。
执行：已删 9 张、跳过 0 张；库表数 226 → 217。

⚠️ **遗留**：`member_enrollment_candidates_*` 两张由
`scripts/voiceprint/enroll_phase*.py` 用 `CREATE TABLE IF NOT EXISTS` 创建 ——
**重跑那两个脚本会重建**。彻底移除需同时处理那两个脚本（未获授权，未动）。

### 11. 补齐数据库主键约束（2026-12-04）

**根因**：生产库 226 张表只有 11 张有主键，而 ORM 模型声明了主键 ——
「ORM 声明 `primary_key=True` 但数据库没有任何主键约束」。后果：id 可能重复
（无唯一性保证）、外键无法引用（全库仅 6 个 FK）、ORM identity map 语义不可靠、
`INSERT ... ON CONFLICT` 无法使用。源头是 `scripts/dump_prod_to_fixture.sh`
用 `pg_dump --data-only`（**不含 schema**）恢复 ⇒ 约束全丢（类 20.256）。

**两批迁移**（按类 20.256 ②③：幂等 alembic 迁移、清单硬编码、前置条件不满足就 raise）：

| 迁移 | 表数 | 说明 |
|---|---|---|
| `156_add_missing_pks` | 57 | 首次枚举（**不完整**，见下） |
| `157_add_remaining_pks` | 7 | 补 156 漏掉的活跃表 |

**⚠️ 我犯的错（已写成类 20.261）**：156 枚举 ORM 时用了 `import app.models`，
而 `app/models/__init__.py` **并未导入全部模型模块** —— 只注册 65 张表，
逐个导入 46 个模型模块后是 **72 张** ⇒ 漏了 7 张活跃表
（`meeting_chunks` 995 行 / `meeting_processing_stages` 649 行 /
`meeting_processing_runs` 150 行 / `member_voice_history` 62 行 /
`rag_eval_reports` 49 行 / 2 张 research 空表）。
其中 `meeting_processing_stages.run_id` 引用 `meeting_processing_runs.id` ——
后者无主键 ⇒ **该外键在数据库里根本建不出来**。

**发现方式**：靠**矛盾交叉核对** —— 「有数据的表却没有 ORM 模型」这个矛盾
（与类 20.229「未命中类判据先假设探针错了」同一纪律）。

**验证（完整枚举）**：ORM 声明主键 72 | DB 有主键 75 | **缺口 0**。

**仍无主键的 158 张表**（已刻画，**不需要补**）：
- **126 张**是备份/快照表（`*_backup_*` / `*_removed_*`）—— 快照本就不需要主键
- **32 张**非备份表：全部**没有 ORM 模型**，其中 13 张 `research_*` 与
  `dft_jobs` / `inference_audit_log` / `project_memory_entries` 均 **0 行**（已下线功能），
  `t_a` / `t_a3` / `t_b` / `t_b3` 是 1~2 行的**测试残留表**
  ⚠️ 有数据的 6 张（`knowledge_formulas` 229 / `formula_categories` 24 /
  `meeting_templates` 4 等）属已下线功能，是否清理待用户决定

### 10. 删除 AnalyticsView + 14 个存量孤儿（2026-12-04，用户追加批准）

删除前补查了前一轮扫描的**盲区**（孤儿扫描排除了 `__tests__` 目录），
发现 4 个文件有测试引用，逐一核实性质后处理：

| 类别 | 文件 | 处理 |
|---|---|---|
| 专测被删文件 | `components/__tests__/UploadStatusBadge.test.js`、`components/paper/__tests__/ParagraphActions.test.js`、`__tests__/textSanitize.test.js` | 随被测文件一起删（否则 CI 必红） |
| 只做「反向断言」 | `components/drive/__tests__/quotaDisplayRemoved.test.js` | **不动** —— 它只读 `DesktopDriveView.vue` 源码并断言其中**不含** `StorageQuotaBadge`，并不 import 该组件，删除后仍通过 |

删除清单：`AnalyticsView` / `UploadStatusBadge` / `StorageQuotaBadge` /
`BillingChip` / `MobileLongPressUpgradeAction` / `MobilePushPermissionDialog` /
`MobileResponsiveGrid` / `MobileSettingsUpgradeEntry` / `ParagraphActions` /
`TranslationPanel` / `ConfidenceChart` / `useDarkMode.ts` /
`useNotificationPrefs` / `researchAreaSkills` / `textSanitize`（共 15 个源文件）。

同步清理 6 处指向已删文件的**过时注释**（避免「文档描述不存在的东西」）。

**验证**：15 个被删文件名在 `web/src` + `web/tests` 内无任何功能引用残留；
构建通过；`mobile_dark_v33.spec.js` 单独跑 47/47。
（`MeetingView.delete.test.js` 全量跑失败、单独跑 3/3 ⇒ **既有并发 flaky**，
非本次改动引入。）

### 17. 转录条目形状漂移毁掉纪要 → 单一形状权威 + 覆盖守卫（2026-12-04）

**事故**：用户批准「重新生成 3 场纪要」（12 / 85 / 246），结果 **12 与 85 的纪要被毁**：

| 会议 | 改前 | 改后 |
|---|---|---|
| 12 | 120 字 / 7 要点 / 5 决议 | 44 / 3 / **0** |
| 85 | 657 / 19 / 6 | 202 / 3 / **0** |
| 246 | 468 / 8 / 4 | 578 / 8 / 10（变好，保留） |

**根因（两层，都不是模型的问题）**：

1. `transcript` / `transcript_polished` 是 JSON 列、**无 schema**，历史写入方各写各的形状。
   全库普查 44 场：raw **7 种**形状、polished **4 种**。会议 85 的 polished 条目
   **只有 `text_polished` 键** ⇒ `_stage_analysis` 写死 `seg.get('text', '')`
   ⇒ **111 段全读成空串** ⇒ LLM 收到「徐佳乐: \n徐佳乐: \n…」，
   产出「转录里没有可识别的发言正文」。
2. 重跑 `analysis` **无条件覆盖**已有纪要：LLM 失败写空、结果退化也照写。

会议 12 是另一回事：它的 `transcript` 只剩 1 段 `{"text":"测试","speaker":"系统"}`，
真实内容早已不在库里（旧纪要是唯一记录）⇒ 任何重生成都只会更差。

**数据处置**：

- 从 `meetings_backup_pre_minutes_regen_20261204` 恢复 12 / 85 的纪要
  （逐字段 `IS NOT DISTINCT FROM` 验证为真）；退化值另存
  `meetings_backup_post_minutes_regen_degraded_20261204`（可逆）。
- 246 保留新纪要。

**改造（从底层，不是补丁）**：

| 层 | 改动 |
|---|---|
| 形状权威 | 新建 `app/services/meeting_transcript.py`：`entry_text` / `polished_entry_text`（**raw 与 polished 的正文优先级相反**）/ `entry_start`（`start` 回退 `ts`）/ `entry_end` / `entry_speaker` / `normalize_raw_transcript` / `normalize_polished_transcript` / `display_entries`（polished 优先、回退 raw）/ `format_for_prompt` / `content_chars` / `build_polished_entries`（唯一合法 polished 写入形状）/ `to_polish_segments`（润色服务另一个形状契约的唯一入口） |
| 覆盖守卫 | 新建 `app/services/meeting_minutes.py::degraded_reason`：决议 / 要点 / 摘要任一整类归零，或总字数低于旧值 50% ⇒ 判定退化 |
| 重跑路径 | `_stage_analysis` **三道拒写**（正文为空 / LLM 失败 / 实质性退化）—— 任一命中都**不动旧纪要**并让 stage 失败；`ReprocessRequest.allow_degraded` 显式放行。`meeting_service.process_meeting_transcript` 共用同一道守卫 |
| 消费方 | 重跑服务（title / polish / analysis / speaker）、`compute_speaker_stats`、质量门禁、chunk 索引、裁决写回、低占用过滤、簇命名、Agent 工具、原始流水线落库 —— 全部改走读取器 |
| API 边界 | `MeetingResponse` 加 `field_validator`：转录条目出 API 前一律归一 ⇒ 前端只见到规范形状；前端 3 处 `entry.ts` 改读 `entry.start` |
| 质量门禁 | 时间戳必须 `start`/`end` **成对**才算有数（原来缺的键当 0 ⇒ 「有 start 无 end」会算出假空档） |
| 存量回填 | `scripts/normalize_transcripts.py`：dry-run 逐场核对正文总字数无损后写库，备份表 `meetings_backup_pre_transcript_normalize_20261204` |
| 测试 | `tests/test_meeting_transcript.py`（含 AST 结构守卫：消费方**零**处直接读历史别名键） |

新增铁律 **类 20.262**（无 schema 的 JSON 列必须有唯一形状权威；覆盖式重跑必须过退化守卫）。

**验证（实测，容器内）**：

- 回填后形状：raw 4 种 / polished 3 种，**全部是规范形状 + 各自保留的额外键**
  （`speaker_label` / `time_precision` / `cluster_id`）；`text_polished` / `ts` 键 **0** 处残留。
- 正文总字数逐场比对（当前 vs 备份表）**0 场不一致**；备份表 44 行。
- 会议 85：polished 111 段**全部**有 `text`（改前 0 段）。
- API 边界：`MeetingResponse` 对 85 / 246 输出 `speaker/text/start/end`（+ 额外键）。
- 回归：12 / 85 纪要恢复为 **120/7/5** 与 **657/19/6**（逐字段 `IS NOT DISTINCT FROM` 为真）。
- 测试：`tests/test_meeting_transcript.py` **56 例全过**；相关既有测试 199 passed / 7 skipped，
  其中修掉 1 个把实现细节焊死的静态断言
  （`test_upload_audio_authorization_and_metadata_in_source` 写死 `meeting.last_chunk_index = 0`
  在端点源码里 —— 收敛到单一所有者后该字面量已不在端点，改为行为断言）。
- 同族：CI 基线 shard 1 另有 4 个用例红在**同一种病**上，已一并修掉 ——
  `test_meeting_recording_cancel.py` 3 处写死 `total_chunks is None`
  （「无分片」已统一为 0）、`test_meeting_recording_user_agent.py` 写死
  `captured["upload_status"]`（初值已改由 `init_audio_state` 给出，不在构造参数里）。

---

## 二、尚未改造 / 待决

### A. 需要用户拍板（我不会自行决定）

| 事项 | 现状 | 说明 |
|---|---|---|
| **前端失败卡片补救入口** | 刻意零按钮（终态设计） | 303/307 证明用户无法自救，只能找运维。若放开必须**直接消费后端 `recovery`**，不要在前端另写判据 |
| **存量会议 `quality_status` 是否重算** | **dry-run 已出结论：44 场仅 1 场会变**（307 `pass → warn`） | 需 `scripts/reeval_meeting_quality.py --write` 才真写库；属数据操作，等用户决定 |

### B. 已识别但未改

| 事项 | 位置 | 说明 |
|---|---|---|
| 会议通知能力不存在 | `notification_service.py` | 2026-10-13 主指挥裁定不做；`FileMention.file_id` FK 指向 `knowledge.id`，会议进不去。自动恢复因此用**定时扫描**替代「失败通知触发」 |
| `upload_status` 仍有端点直写 | `meeting_recording.py` | `uploading` / `failed` / `never_uploaded` / `cancelled` 四种状态迁移未收敛进 `meeting_audio`（`apply_audio_ready` 只管 `completed`） |
| 其它界面已系统扫过一轮 | `web/src/views/**` | 已做全量孤儿扫描（views + composables/api/components/utils/stores）。**路由健康度已验证**：16 组 `resolveMobileComponent` + 8 个动态 import 全部能解析到文件，无白屏路由 |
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
