# 2026-12-03 ~ 12-04 底层重写记录

> 起因：会议 303 卡在 `recording`（分片完整落库却无人收尾）→ 逐层追查后发现
> **同类缺陷在多条路径重复出现**，且根因是「同一份状态由多个写入者各写子集」。
> 主指挥指示：不要再打补丁，从底层重写；项目近期无人使用，可放心改。
>
> 本文件记录**已改造**与**尚未改造**的内容，防止遗忘。
> 判据纪律：凡「改完一处」必须 `grep` 同判据的所有消费点（类 20.260）。
> **本文件由主会话维护**；并行会话请新建自己的说明文件，不要改本文件（避免互相覆盖）。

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

### 18. 删除 `meetings.processing_status` 死列（alembic 159，已应用）

**三条独立证据**：① 全库 44 场该列**全部为 NULL**；② `app/` 里除模型列定义外零读写，
`scripts/` 唯一的写点是 `recover_meeting_audio.py` 的 `= None`（写 NULL）；
③ 语义上进度走 Redis（实时 UI）+ `meeting_processing_runs/stages`（永久审计），
`meetings.status` 是生命周期、`quality_status` 是质量门 —— 四个状态字段里只有它从未被赋过值。

迁移幂等、前置条件 fail-loud（有非 NULL 就 raise）。执行输出
`[159] 已删 meetings.processing_status（0 行非 NULL，无数据损失）`；
`alembic current` = `159_drop_meeting_proc_status (head)`，单 head。

### 19. nginx 本地/云端配置物理分离（根因：一个目录同时承担两个角色）

**根因**：`nginx/conf.d/` 既是本机容器的 bind mount，又是云端配置的**来源**
（`scripts/deploy-auto.sh` 在云端 `cp` 它）。同一个目录里放两套互不相容的内容
⇒ 迟早被混用：本地容器一旦加载到云端配置就崩。

**改造**：

| 目录 | 角色 | 内容 |
|---|---|---|
| `nginx/cloud/` | 云端配置源（只有部署脚本读） | `tunnel.conf` / `releases.conf` |
| `nginx/conf.d/` | 仅本机容器挂载 | `default-http.conf` |

删掉两个死文件：`http-only.conf`（无人 include，且定义了重复的 `server_name localhost`）
与 `custom-mime.types`。`scripts/deploy-auto.sh` 改为从 `nginx/cloud/` 拷；
`.github/workflows/cert-expiry-check.yml` 的 push paths 从永不命中的
`scripts/ops/**` 改成 `nginx/cloud/**`。

**顺带修掉一个假的 healthcheck**：`/health` 原来落到 SPA fallback（返回 200 text/html），
而 compose 的 healthcheck 注释宣称它是「nginx→app 端到端探针」⇒ 探针在说谎。
现在 `location = /health` 真代理到 `app:8000`。`/webhook` 从代理到 MinIO 改成 404。

**验证**（本机 nginx）：`GET /` 200 text/html、`/health` 200 `{"status":"healthy"}`、
`/api/v1/auth/me` 401、`/sw.js` `/registerSW.js` `/manifest.webmanifest` 410、
`/webhook` 404、`/nope` 200 text/html（预期）。
新增结构守卫 `tests/test_nginx_local_conf.py`（6 例）：本地目录不含云端内容、
云端目录 == 部署脚本拷的内容、compose 只挂本地目录、workflow 的 paths 都对得上真文件。

### 20. 自动恢复的「网络状态」判定改成三态（根因：查询失败 ≠ 未挂载）

**根因**：`scripts/restart-recovery-after-gui-restart.sh` 用 `docker inspect` 判断
app 容器是否在 `microbubble-agent_default` 网络上，而**查询失败**（容器正在启动、
daemon 忙、输出被污染）与「确实没挂上」在旧判据下长得一样 ⇒ 误报「attach failed」。
同类病：`grep -c ... 2>/dev/null || true` 会把「查询失败」塌成 0。

**改造**：新建 `scripts/lib/app-network-state.sh`：`app_network_probe` 返回
`attached / alias_missing / detached / stopped / absent / unknown` 六态；
`reconcile_app_network` 对 `unknown` / `stopped` **重试到预算用尽，绝不当成 detached**；
每次变更后**回读**；返回码区分 ok / unknown / stopped / absent / 动作失败 / 回读失败。
`scripts/auto-recovery-eventlog.ps1` 顺带修了编码：PS 5.1 按 GBK 解码 Git Bash 的 UTF-8
输出，日志里的中文全是乱码。

**验证**：`bash scripts/restart-recovery-after-gui-restart.sh` exit 0、`PASS 7/7`；
新增 `tests/test_app_network_state.py`（用 docker 桩驱动，断言「查询失败 ⇒ 零变更」）。

### 21. Docker 守护不再误杀其它 WSL 发行版（用户拍板「其他发行版在跑时不升级」）

**问题**：守护脚本的 L0/L3 会 `wsl --shutdown` / `--unregister`，而这两条命令
**作用于全部发行版** —— `E:\dft-service` 的工作跑在 `Ubuntu-24.04` 里，会被一起打断。

**改造**（`scripts/docker-guard.ps1` 保持纯 ASCII、无 BOM；中文告警文案放
`scripts/docker-guard.messages.json`）：新增 `Get-RunningWslDistros`
（读 `wsl --list --running --quiet` 的**原始 UTF-16LE 字节**；`--verbose` 组合形式实测报
`Wsl/E_INVALIDARG` 并打印帮助）、`Select-BlockingDistros`（排除 `docker-desktop*`）、
`Invoke-OtherDistroHold`（有外来发行版在跑、或**清单读不出来**时，本轮不升级；
连续 N 轮被拦后播一次语音告警；放行时清零计数）。L0 之前与抢到 L3 闸门之后各判一次。

**验证**：`scripts/ci/test-docker-guard.ps1` **77 项 0 失败**；用真实 `wsl.exe`
只读验证 `listing=[docker-desktop, Ubuntu-24.04]`、`blocking=[Ubuntu-24.04]`、
`would_hold=True`（即**现在就会拦**，符合预期）。

### 22. 三个「门禁/计数」缺陷（都是同一类：条件嵌套或过滤漏了）

| 文件 | 缺陷 | 修法 |
|---|---|---|
| `meeting_quality_service.py` | 「无时间戳」分支被嵌在 `if media_dur` 里 ⇒ 会议 12/137 这类没有媒体时长的会议**静默 pass**，质量门对它们形同不存在 | 条件去嵌套：没有时间戳一律记 `transcript_no_timestamps` warn + `ratio=None` |
| `paper_layout_service.py` | 版面扫描顺手写 `analysis_status = 'completed'` —— 该值**不在词汇表里**，且版面扫描 ≠ 内容分析 | 删掉这次写入 |
| `api/v1/ingest.py` | `_count()` 与近期失败查询不按 `storage_mode` 过滤 ⇒ drive 行被算进「待入库」 | 统一加 `INGESTABLE_STORAGE_MODE` 过滤 |

回归（容器内）：94 passed。

### 23. 音频状态：拒绝后清理孤儿、staging 合并补计数、**批量删除函数从未生效**

| 缺陷 | 根因 | 修法 |
|---|---|---|
| `upload_audio` 判 400 后对象仍留在 MinIO | 拒绝发生在写对象之后，且没有回滚 | 400 分支删除刚写入的对象；删不掉时 warning 写明需人工清理（用户仍拿到 400） |
| staging 整段重传合并后计数缺失 | staging 上传不碰 live 计数器，合并时也没补 ⇒ `completed` + `idx=-1/total=NULL`（会议 272/273） | 非保留分支里 `mark_oneshot_uploaded` + 显式 commit |
| `file_service.delete_objects_async` **从来没有删掉过任何对象** | 把字符串直接传给 `remove_objects`（要 `DeleteObject` 对象）+ 传了不存在的 `b_prefix` 参数 ⇒ 每次抛 `AttributeError`，而异常被 `except Exception: return 0` 吞掉 ⇒ 返回 0 与「删了 0 个」看起来一样 | 用 `DeleteObject` 包装、逐个统计服务端报错、**异常不再吞**；想知道真删掉没有必须 `object_exists` 回读 |

第三条是类 20.220「状态字段在说谎」的又一形态：返回 0 = 「删了 0 个」，而真相是「一个都没删」。
实测（两个临时对象）：`exists before=[True, True] | returned=2 | exists after=[False, False]`。

### 24. 存量音频状态回填 + 质量状态重算 + 孤儿音频清理（已写库并回读）

- `scripts/backfill_meeting_audio_state.py`：按**不变量**选三类违反行
  （A 无音频却有时长 / B 无音频但计数未清 / C 有音频但计数缺失），
  改行只调用所有者的函数（`mark_*`），自己不写字段。**22 场已改**
  （17 场无音频 + 229/242/243/272/273 的计数），备份表
  `meetings_backup_pre_audio_state_20261204`（22 行，变更前快照）。
  回读：A=0、B=0、C=0、词汇表外 `upload_status`=0。
- `scripts/reeval_meeting_quality.py --write`：**4 场状态变化**
  （12 `pass→warn`、85 `fail→pass`、137 `pass→warn`、151 `pass→warn`），
  每场留带日期的备份表 `meeting_<id>_backup_pre_quality_reeval_20261204`。
  ⚠️ 脚本原先会 `DROP TABLE IF EXISTS` 同名备份表 ⇒ 第二次重算会静默覆盖第一次的前态；
  已改为带日期的表名且**绝不 DROP**（库里原有 22 张这种表，其中 3 张存着历史）。
- `scripts/cleanup_unreferenced_meeting_audio.py`：删除必须 `--key` 显式点名 +
  `--apply --confirm`，每个 key 都必须在孤儿集合里。已删
  `recordings/90fd805a61da435e8be637115ac9e357.webm`（16 MB，属于已删除的会议 285），
  存储 7380 → 7379 个对象、0 孤儿。
  ⚠️ 第一次运行失败（就是上面那个从未生效的删除函数）时，脚本把「计划」写成了
  「已删除清单」⇒ 那份说谎的记录已改名为
  `logs/unreferenced-audio-attempt-20261204-154047-FAILED.json` 并写明真实原因。
  现在记录先写 `outcome=pending`，删除并回读之后才更新为 `deleted`。

回归（容器内）：96 / 125 / 124 passed（回填+音频+恢复态 / 录音+音频 / 删除修复后）。

### 25. 全仓静态门（根因：项目此前**没有任何**静态分析）

容器 / 宿主 / requirements / CI 都没有 pyflakes/ruff/flake8/pylint ⇒ NameError 类缺陷可以存活数月
（缩略图链路自 2026-07-12 起就因 NameError 从未成功过，却没人发现）。

| 文件 | 作用 |
|---|---|
| `requirements-dev.txt` | 只钉 `ruff==0.8.4`（不 `-r requirements.txt`） |
| `ruff.toml` | `target-version=py311`；`select` 只含 11 条真会出事的规则（F821/W605/F632/F502/F901/F602/F621/F622/F631/E711/B006）；`exclude` 在**顶层** |
| `.github/workflows/static-guard.yml` | `ubuntu-24.04`；跑 `ruff check --no-cache --statistics .`；**另起一步证明门禁真会红**（造一个未定义名断言非零退出）；无 `continue-on-error` |
| `tests/test_static_guard.py` | 规则集 / workflow 的结构守卫 + `TestGateActuallyFails` |

实测：全仓 F821 **49 → 0**、W605 **5 → 0**；用宿主 ruff 0.16.10 与 **CI 实际会装的 0.8.4** 各跑一遍
全仓，均 exit 0。容器里没装 ruff ⇒ 4 个用例 skip（宿主已跑通）。

⚠️ 残留一条**警告**（不影响门禁结论）：`tests/test_session_context.py:374` 的 `# noqa:` 后没跟规则码。
⚠️ 本轮我自己也栽了一次：给 `meeting_processing_service.py` 的负值分支用了未定义的 `logger`，
是静态门当场抓出来的（不是测试）。

### 26. 缩略图链路重写（状态字段 + 单一所有者 + 真实生成）

| 层 | 文件 | 关键点 |
|---|---|---|
| 状态所有者 | `app/services/thumbnail_state.py`（新） | 词汇表 `pending/ready/failed/skipped`（**没有** `processing`）；形状不变量 `ready ⇔ path ⇔ generated_at`；`mark_ready/failed/skipped/reset_to_pending` |
| 服务 | `app/services/thumbnail_service.py` | 不吞异常；上传后**回读**；视频走内部 presigned URL + ffmpeg seek（不整文件入内存） |
| 任务 | `app/services/thumbnail_tasks.py` | `dispatch_thumbnail` 唯一派发入口（Redis `SET NX` 去重，Redis 不可达照常派发）；失败显式 `self.retry()`；周期兜底 `thumbnail.sweep_pending`（beat 1800s） |
| 回收 | `app/services/drive_object_gc.py` | 缩略图键进待删列表（第四类漏项） |
| DB | alembic 161 | `ck_knowledge_thumbnail_status` + `ck_knowledge_thumbnail_artifact` |
| 回填 | `scripts/backfill_thumbnail_state.py` | 只动 `pending` + 不支持扩展名（106 行 → `skipped`）；**275 行 `failed` 一律不动** |

**实测副作用**（不是状态字段）：17 行 drive `pending` 全部生成成功 —— DB `ready`、
MinIO `thumbnails/{id}.jpg` 真实存在、下载回来是有效 JPEG（200x113 等）。这是自 2026-07-12 以来第一次成功。

### 27. 会议处理 run/stage 生命周期（归一 + 收割器 + 启用重试）

| 缺陷 | 修法 |
|---|---|
| 瞬时错误判据是 5 个**内置**类型，与本栈真实异常（asyncpg / SQLAlchemy / httpx / redis / minio）**零交集** ⇒ 重试这条路从未跑过（worker 日志 `后处理瞬时错误` 0 次） | `_build_transient_errors()` + `is_transient_error()`：按**类型**判；`ValueError` 刻意移出（内容性失败）；minio 只 5xx 算瞬时 |
| `Retry` 被任务级 `except Exception` 吞掉 ⇒ Celery 记 SUCCESS、run 永远 running | 任务级 `except Retry: raise` 先于 `except Exception`；不再 `return {"status":"error"}` |
| `except self.MaxRetriesExceededError` 是死代码（celery 5.3.6 实测） | 删除 |
| 重试期间那条 run 没人收尾 | `_retry_or_fail` 先把当前 run 收尾成 error 并标 `metrics.retry_scheduled` |
| 自动恢复数 run 行数 ⇒ 一次派发内重试 3 次就把上限烧掉 | `count_real_runs()` 跳过 `retry_scheduled` 的行 |
| 已完成的会议被翻成 error（提交后收尾步骤失败 / broker 重投递） | `_fail_run_and_meeting` 遇 `completed*` 不翻；`error_reason` 改为**追加**不覆盖 |
| **提交点之后失败会触发整条流水线重试**（我自己修 #1 时引入的风险） | `committed` 标记：提交点之后只把仍开着的 run 收成与会议一致的终态，然后 raise，**绝不 retry** |
| **broker 重投递会让已完成的会议整条重跑**（双倍 GPU + 覆盖已落库产物） | 开工时 `is_already_finished(status)` ⇒ 直接跳过，不建 run |
| 收割器阈值写死 21600（与配置同一个数写两遍） | 从 `celery_app.conf.broker_transport_options` 派生 |
| broker 消息解析失败仍 `ok=True` ⇒ 可能误判死 | 解析失败 ⇒ `ok=False`，整轮不收割 |
| 结果后端 `STARTED` 键只在开工时写一次、永不更新 ⇒ 判 alive 会让超时 run 永不收割 | `STARTED` 且不在 broker ⇒ `unknown`（不收割） |
| **会议级收割会把重试 countdown 期间的会议翻成 error ⇒ 自动恢复再派发一次（双流水线）** | 会议级判活与 run 级同源：读该会议最新 run 的 `task_id` 的结果后端 |
| `finish_stage` 负 delta 用 `max(0,…)` 静默归零 | 算不出真实耗时就写 `NULL` + warning |
| 回填脚本 `validate_after` 只校验等价关系，却打印「running 未收尾 0」 | 数量改由 `summarize_open()` 如实给；阶段行按**归一后**的父 run 状态收尾 |

写库（`scripts/backfill_meeting_processing_runs.py --write`）：21 条 run 归一
（15 `completed→success`、5 `running→error`、1 `cancelled→error`）、2 个卡住的阶段行、1 个会议指针；
回读 `running` 0 / `started` 0 / 词汇表外 0。alembic 160 四个 CHECK 约束。
测试：run-lifecycle 组 **123 passed**。

### 28. 知识入库管线（原子认领 / 降级守卫 / 存量回填）

- `knowledge_service._run_analyze_and_embed` 原子认领；`rag_auto_ingest_service.reset_to_pending(clear_analysis=)` 清空前把旧值存进
  `meta["ingest_prior_analysis"]`（**降级守卫**：LLM 失败时旧摘要不丢）；`reanalyze` 先重置再派发；
  `admin_kb_monitor` 失败列表含 `partial`；回填脚本补 `storage_mode='drive'` 过滤。
- 回填（`scripts/backfill_knowledge_ingest.py --write`，30 行真调 LLM）：kb 30 行、drive 缺向量 chunk 70 个、
  20 行 drive pending、278 行占位垃圾字段。**六个缺口从库中独立回读全部为 0**；
  备份表 `knowledge_backfill_20261205_backup`(328) / `knowledge_chunks_backfill_20261205_backup`(70)。

### 29. `pending` 只属于 drive 行（kb 行归一 —— 三层保证，不是只回填一次）

kb 行永远不会有缩略图（生成任务与周期任务都硬校验 `storage_mode == 'drive'`），
却靠列的 `server_default='pending'` 落成 `pending` ⇒ 状态字段在说谎（实测 564 行）。
只回填挡不住新行继续长出来，所以分三层：

| 层 | 位置 | 覆盖 |
|---|---|---|
| ORM | `Knowledge` 上的 `before_insert` / `before_update` 钩子（策略在 `thumbnail_state.enforce_pending_only_for_drive`） | 所有 ORM 写入，含 `extract_to_kb` 的 drive→kb 翻转 |
| DB | alembic 162 `BEFORE INSERT OR UPDATE` 触发器 | 绕过 ORM 的写入：Core `update()`、psql、`pg_restore --data-only`、迁移 141 的 downgrade |
| 存量 | `scripts/backfill_thumbnail_state.py --scope kb` | 564 行 → `skipped` |

- **钩子必须挂在模型上**：实测「只导入模型时监听器 0 个，只有导入所有者才注册」，而 API / Celery /
  测试库（`create_all`，无 DB 触发器）都不保证导入所有者。钩子内**延迟 import** 策略函数，
  模型层反向依赖服务层保持 0 例（`alembic/env.py` 会 `import app.models`）。
- **DB 层用触发器而不是 CHECK**：CHECK 会拒绝写入 ⇒ 旧 dump 的 data-only 恢复会整次失败；触发器是归一。
- 语义：只在 `pending` 时收敛成 `skipped`；`ready`（翻行带过来的真缩略图）与 `failed`（如实留痕）不动。
  UPDATE 路径只看**已加载**的值，字段未加载（defer / expire）时**不猜**。
- 回读：非 drive 行 `pending` **0**、形状违规 0、词汇表外 0；drive 行不受影响。
  生产触发器用「事务内置 pending 再 UPDATE，回滚」实证生效。

### 30. 知识删除收拢到 service（拒绝 drive 行 + purge 缩略图对象）

`DELETE /knowledge/{id}` 此前直接 `db.delete`，而 `KnowledgeService.delete_knowledge` **零调用方** ⇒
既不校验 `storage_mode`（drive 行能被知识端点硬删 ⇒ kb 孪生成 404 死链 + 对象泄漏），
也不做那套索引清理（BM25 / kg_entities / Neo4j 引用全部残留），更不碰 MinIO。
缩略图真能生成之后，「drive 行带着 `ready` 翻成 kb 再被删」会永久留下 `thumbnails/{id}.jpg`。

- 端点只做转发；service 里 **drive 行 raise `ValidationException`（422）**、不存在 raise 404；
  kb 行在 **commit 之后** purge `thumb_object_name(id)`（只 purge 缩略图，**不碰** `file_path` ——
  kb 孪生与网盘源共享同一对象）。
- 前端影响面已核对：两个删除入口的数据都来自 KB 列表端点（硬过滤 `storage_mode='kb'`）。
- 测试 `tests/test_knowledge_delete_thumbnail_purge.py`（11 例，含端到端 204/422）；
  与对象回收 / 缩略图 / 知识约束等五组回归 **119 passed**。

### 31. 前端 dist 重建（`DriveDetailRail` 缩略图提示 + `PaperHeader` ingesting 标签）

`npm run build` 两次连续构建 **335 个文件逐字节一致**（W100 确定性）。
字节级审计：306 个 assets 里 129 个同名文件逐字节相同、177 个换名（175 js + 2 css），
其中 **172 个纯引用级联**、真正内容变化只有 **5 个**（两处源码改动所在的
`DesktopDriveView` / `KnowledgeDetailView` 各一对 js+css，加入口 `index.js`）。
本机 nginx 已在提供新入口 `assets/index-CkK7pOgh.js`。

⚠️ 两个自检探针给过**假结论**，都已在源码注释/测试里订正：
① 用文本模式读产物会把 `\r\n` 悄悄翻成 `\n` ⇒ 误报「行尾被改写」；
② 按 8 位 hash 猜 chunk 基名，遇到哈希里带 `-` 的（`index-D-ly4NlY.js`）会拆错 ⇒ 误报「chunk 组成变了」。

---

## 二、尚未改造 / 待决

### A. 需要用户拍板（我不会自行决定）

| 事项 | 现状 | 说明 |
|---|---|---|
| **前端失败卡片补救入口** | 刻意零按钮（终态设计） | 303/307 证明用户无法自救，只能找运维。若放开必须**直接消费后端 `recovery`**，不要在前端另写判据 |

### B. 已拍板、已完成（2026-12-05 写库并回读）

| 维度 | 拍板方案 | 状态 |
|---|---|---|
| **会议处理运行生命周期** | 归一 + 收割器 + 启用重试 | ✅ 见 §27；写库 + alembic 160；测试 123 passed |
| **知识入库管线** | 合并为一条管线并回填 | ✅ 见 §28；30 行真调 LLM，六个缺口从库中独立回读归零 |
| **缩略图链路** | 单一所有者 + 真实生成 | ✅ 见 §26 / §29；17 行真生成，564 行 kb 归一 |
| **知识删除** | 收拢到 service + purge 缩略图对象 | ✅ 见 §30；五组回归 119 passed |

### C. 已识别但未改

| 事项 | 位置 | 说明 |
|---|---|---|
| 会议通知能力不存在 | `notification_service.py` | 2026-10-13 主指挥裁定不做；`FileMention.file_id` FK 指向 `knowledge.id`，会议进不去。自动恢复因此用**定时扫描**替代「失败通知触发」 |
| 其它界面已系统扫过一轮 | `web/src/views/**` | 已做全量孤儿扫描（views + composables/api/components/utils/stores）。**路由健康度已验证**：16 组 `resolveMobileComponent` + 8 个动态 import 全部能解析到文件，无白屏路由 |
| `ensure_faststart_async` 死函数 | `app/services/faststart.py` | 两条路径改用 `await run_faststart` 后已无生产调用方；定义保留（模块公开 API） |
| 会议 265 分片计数自相矛盾 | `meetings` | `last_chunk_index=5085` / `total_chunks=51`；回填脚本只报告不改（不能用「整段 1 块」去掩盖） |
| 23 行 run 指向已不存在的会议 | `meeting_processing_runs` | 库里没有这个外键；只报告不删 |
| 结果后端里滞留的 STARTED 键 | Redis `celery-task-meta-*` | 任务早已不在跑，`date_done=None` 的键会一直留着。收割器已把 `STARTED` 当 `unknown`（不收割），**滞留键本身没有清理** |
| 会议 252 / 85 的录音不在存储里 | MinIO `recordings/` | 全库唯一的无主对象属于已删除的会议 285 ⇒ 这两场的录音是真的丢了 |
| **65 行 drive `done` 却 0 chunk** | `knowledge`（`storage_mode='drive'`） | 按唯一判据 `finalize_drive_ingest_state`（0 chunk ⇒ `failed`）它们应是 `failed`。实测**改前就是这样**（本轮回填没动它们），其中 13 行有带 chunk 的 kb 孪生仍可检索、52 行两边都没有 ⇒ 状态字段在说谎，**未改**（要改得先决定这 52 行算什么） |
| **275 行缩略图 `failed` 全是 pptx** | `knowledge` | 2026-10-10 10:02:02–07 这 5 秒内被一次性写入（不是任务写的）；回填刻意不动它们。现在生成链路已修好，它们**本该能生成** ⇒ 要重试需人工显式 `reset_to_pending`（走所有者），再由周期任务接手 |
| **生产库已在 alembic 162，git 里最新只到 158** | `alembic/versions/159~162` | 四个迁移文件未入库 ⇒ 换机 / 重建环境会缺约束与触发器。**提交前不要删这四个文件** |
| **本轮全部改动尚未提交** | 工作区 | 含 dist 重建（`index-CkK7pOgh.js`）。提交顺序按 W100：先源码 → `npm run build` → 再提 dist（否则那次提交上重建不恒等，`BUILD_TIMESTAMP` 会滞后一个源码提交） |
| **一条无效 `# noqa` 指令** | `tests/test_session_context.py:374` | `# noqa:` 后没跟规则码 ⇒ ruff 0.16 报 warning（门禁仍 exit 0）。未改 |
| 2026-12-05 之前几轮的纪律尚未写进 CLAUDE.md | `CLAUDE.md` | 音频单一所有者 AST 守卫、nginx 云/本地分离、其它发行版保护、删除函数从未生效 —— 仍待补写。**本轮（2026-12-05）的六条已补**：类 20.271 静态门缺失 / 20.272 提交点之后不得重试 / 20.273 只写一次的键不可当活 / 20.274 `server_default` 也是写入者 / 20.275 钩子挂在必加载层 / 20.276 判据探针必须圈界 |
| 声纹 / 其它模块 | — | 本轮未审查 |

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

**容器内跑测试的三个已知环境缺口**（不是代码缺陷，别当回归）：

| 现象 | 原因 | 处置 |
|---|---|---|
| `tests/test_drive_to_kb_e2e.py` 全 file error | 它的 fixture 硬编码 `localhost:5433`（docstring 自述「本地测试栈」），容器里只有 `db:5432` | 用 `-e TEST_DATABASE_URL=<可达的测试库地址>` 且**不带** `SKIP_DB_SETUP`（让 conftest 建表）⇒ 实测 15 passed |
| `test_static_guard.py` 4 例 skip | 容器里没装 ruff | 宿主 ruff 0.16.10 / CI 钉的 0.8.4 均已跑通全仓 |
| 21 例 MinIO 集成用例 skip | 容器内无 `localhost:9000` | 需要时单独起环境 |

**回归报告纪律**（本轮踩过）：`pytest … | tail -N` 会把 `SKIPPED` 行截掉，
而退出码在管道截断时仍可能是 0 ⇒ 报告前必须落盘完整输出并读计数行 + `-rs` 的 skip 原因。

**本轮可复跑的验证命令**：

```bash
# 静态门（CI 钉的版本）
pip install --target /tmp/ruff084 ruff==0.8.4 && PYTHONPATH=/tmp/ruff084 python -m ruff check --no-cache --statistics .

# 缩略图 / kb 归一状态（只读）
MSYS_NO_PATHCONV=1 docker exec -w /app -e PYTHONPATH=/app microbubble-agent-app-1 \
  python scripts/backfill_thumbnail_state.py --scope all

# 收割器 dry-run（只读，不写库）
MSYS_NO_PATHCONV=1 docker exec -w /app -e PYTHONPATH=/app microbubble-agent-app-1 \
  python -c "from app.services.meeting_run_reaper import reap_stale_meeting_runs; print(reap_stale_meeting_runs(dry_run=True))"

# run-lifecycle 测试组
MSYS_NO_PATHCONV=1 docker exec -w /app -e PYTHONPATH=/app -e SKIP_DB_SETUP=1 microbubble-agent-app-1 \
  python -m pytest tests/test_meeting_run_reaper.py tests/test_meeting_retry_passthrough.py \
  tests/test_meeting_processing_backfill.py tests/test_meeting_processing_single_owner.py \
  tests/test_meeting_processing_latency.py tests/test_meeting_pipeline_status_mapping.py \
  tests/test_meeting_quality_gate_regressions.py -q -p no:cacheprovider
```
