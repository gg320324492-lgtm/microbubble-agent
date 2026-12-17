# 声纹（说话人识别）现状与问题梳理 — 2026-12-17

> 范围：线上 3D-Speaker / ERes2Net 声纹链路（模型、数据、阈值、流水线接线），
> 结合 2026-10-31 Phase 0–1m 离线评测与 2026-12-17 线上数据快照。
> 所有"线上数据"为当日直接查库 / 读码实测，非文档转述。

## 0. 一句话结论

**声纹模型本身没有可替换的候选（ERes2NetV2 / CAM++ 实测全差，w24s4ep4 取不到），
线上仍是 3D-Speaker ERes2Net 192 维。当前真正的问题不是"模型旧"，而是：
覆盖不足（22 名活跃成员里只有 15 人有声纹）、匿名簇/短段损失、
多条候选池与阈值不统一、以及"命名"这一环的已验证方案（簇级命名 / 滑窗）
没有接进生产。**

---

## 1. 线上链路现状

### 1.1 模型

| 项 | 值 | 位置 |
|---|---|---|
| 模型 ID | `iic/speech_eres2net_sv_zh-cn_16k-common`（3D-Speaker ERes2Net） | `app/services/voiceprint_service.py:29` |
| 维度 | 192 | `voiceprint_service.py:24` |
| 加载 | ModelScope `pipeline(Tasks.speaker_verification, model=...)`，懒加载 | `voiceprint_service.py:60-80` |
| 单段匹配阈值 | `MATCH_THRESHOLD = 0.65` | `voiceprint_service.py:27` |
| margin | `VOICEPRINT_MIN_MARGIN = 0.05` | `config.py:254` |
| 模型可配置性 | 常量写死，无 env 覆盖、无备用模型 | — |

### 1.2 会议流水线「identifying_speakers」阶段（`app/services/post_meeting_tasks.py`）

| 步 | 做什么 | 关键参数 / 位置 |
|---|---|---|
| 1 | 按转录段切音频；`< 0.5s` 的段置 `None`（不提取） | 923 / 1014 / 1076 |
| 2 | `batch_extract_embeddings`：由于 ERes2Net `__extract_feature` 强制 squeeze(0)，只能单条推理 + 线程池 8 并行 | `voiceprint_service.py:114` |
| 3 | `smart_select_k(seg_embs, n_expected=3, min_k=2, max_k=8)` → KMeans | 941-948；`voiceprint_voting.py:62` |
| 4 | 逐段 `identify_speaker_anchored`（只比 8 个 anchor，`<0.65` 且过 margin） | 1017 / 1079；`voiceprint_service.py:464` |
| 5 | 簇代表 `identify_speaker_by_embedding`（比 enrolled 池） | 1103；`voiceprint_service.py:375` |
| 6 | 上下文过滤：`extract_context_speakers`（标题/描述/议程/摘要/presenter/creator 文本匹配）+ 近 10 场/90 天历史发言人 → 取并集，过滤 enrolled | 1113-1138 |
| 7 | `vote_with_quality_gates`：Hungarian 配对 + 4 道质量门 + sample_count 惩罚 + margin | 1144；`voiceprint_voting.py:285` |
| 8 | 人工裁决：段级 `meeting_speaker_adjudications` 优先；簇级 `meeting_cluster_adjudications`（**空表**，`CLUSTER_NAMING_ENABLED=False`） | 975-1000；1176-1205；`config.py:268` |
| 9 | `low_occupancy_filter`：单段最大时长 <1.5s，或总发言 <3s，或总时长占比 <5% → 回写 `发言人?` | `app/services/low_occupancy_filter.py` |

`vote_with_quality_gates` 默认门控（`voiceprint_voting.py:290-296`）：

| 门 | 默认值 | 备注 |
|---|---|---|
| `center_dist_threshold` | 0.75 | 簇中心 ↔ enrolled 距离上限 |
| `min_votes` | 3 | 段级票数下限 |
| `votes_ratio_threshold` | 0.30 | 投票占比下限 |
| `avg_conf_threshold` | 0.30 | 平均置信度下限 |
| `match_threshold` | 0.70 | 单段匹配上限（与 `MATCH_THRESHOLD=0.65` 不一致） |
| `sample_count_penalty` | `min(samples,3)/3` | 样本少的人距离被放大 |
| `min_margin` | 读 `settings.VOICEPRINT_MIN_MARGIN`（0.05） | 最近与次近差距不足 ⇒ 该段弃权 |

质量门（`app/services/meeting_quality_service.py:58-59`）：
`unknown_speaker_warn = 0.40`，`unknown_speaker_fail = 0.60`
（`发言人X` 与 `发言人?` 都计入 unknown）。

### 1.3 线上数据快照（2026-12-17）

**成员与声纹（37 人 / 活跃 22 人）**

| 类别 | 人数 | 名单 |
|---|---|---|
| anchor（`voice_confirmed_at IS NOT NULL`） | 8 | 王天志(59)、陈金薪(38)、蒋芦笛(27)、赵航佳(12)、张宏魁(11)、周之超(11)、宋洋(6)、杜同贺(4) |
| enrolled 非 anchor | 7 | 韩重阳(68)、耿嘉栋(60)、吴孟铨(56)、吴怡霏(20)、关小未(20)、刘莫菲(6)、王书馨(6) |
| 活跃但**无声纹** | 7（+1 测试账号） | 刘子煜、陈天祥、肖佐林、胡小琪、李胜景、贾琦、CI 冒烟 |
| 已停用/测试 | 15 | — |

注：贾琦的声纹于 2026-11-11 清掉（备份表 `members_backup_before_jiaqi_disable_20261111`），
当前 active 但无向量。韩重阳/吴孟铨的质心 10-30 重建，吴怡霏/关小未 11-11 从会议 275
簇重建，刘莫菲/王书馨 11-11 重建（`member_voice_history` 共 62 行）。

**人工裁决**

| 表 | 行数 | 覆盖 |
|---|---|---|
| `meeting_speaker_adjudications` | 5168 | 20 场（229…277），**没有** 307 / 319 |
| `meeting_cluster_adjudications` | 0 | 表存在但从未写入（开关默认关） |

**近期会议未识别比例**

| 会议 | 质量 | 未识别 / 总段 | 比例 |
|---|---|---|---|
| 319（12-10） | warn | 1592 / 3635 | **43.8%** |
| 307 | pass | 141 / 2252 | 6.3% |
| 283 | pass | 174 / 2963 | 5.9% |
| 280 | pass | 91 / 1104 | 8.2% |
| 320（12-17 测试，大部分静音） | fail | 4 / 6 | 66.7% |

**会议 319 的分布**：王天志 1390、`发言人D` 736、`发言人A` 515、吴怡霏 462、关小未 191、
`发言人?` 341（= 恰好 341 段 <0.5s，占 9.4%）。两个匿名大簇（A+D）合计 1251 段（34.4%）。
其 `ctx_names`（元数据）只有 `{关小未, 刘子煜, 吴怡霏, 王天志}`，
并上历史发言人后把 enrolled 从 15 人过滤到 11 人（移除 韩重阳、周之超、宋洋、王书馨）。
阶段耗时：downloading 65.9s / transcribing 783.7s / identifying_speakers 97.5s /
generating_analysis 804.3s。

---

## 2. 已被实测否掉的方向（不要重复尝试）

| 方向 | 结论 | 出处 |
|---|---|---|
| Enrollment 重建（官方 10s 窗 / 最长段 / 整段） | 不通过（配对差 −0.0002，统计无操作） | `docs/voiceprint-enrollment-rebuild-2026-10-31.md` |
| ERes2NetV2 换代 | 不通过：argmin −0.1~−1.0 点、EER +1.7~+2.4 点、净增益 −121~−402 | `docs/voiceprint-model-swap-2026-10-31.md` |
| FRCRN 降噪前端 | 不通过：跨场 EER 0.2375→0.3505，判别力崩 | `docs/voiceprint-phase1c-denoise-2026-10-31.md` |
| 命名改造（簇级弃权 / 融合投票 / k 自适应） | 不通过 | `docs/voiceprint-phase1d-naming-2026-10-31.md` |
| 扩池给 5 人建质心 | 不通过（选参集 +12.1 点、验证集 0.0 点） | `docs/voiceprint-phase1e-pool-and-abstain-2026-10-31.md` |
| 聚类算法 18 组 / 自动估人数 | 无一组超过 KMeans 固定 k=6；自动估人数段级 0.32–0.55 | `docs/voiceprint-phase1g-cluster-algos-2026-10-31.md` |
| CAM++ / ERes2NetV2_w24s4ep4 | CAM++ 更差（段级 −7.9 点）；w24s4ep4 三个 ID 全 404 | `docs/voiceprint-phase1i-embedding-candidates-2026-10-31.md` |
| 跨场多条采样 enrollment 加权 | 不通过（net +21/2866，波动大） | `docs/voiceprint-phase1m-cross-meeting-enrollment-2026-10-31.md` |
| 2026-11-11 模型调研 | 声纹无立即替换项（现有同代最优或已否掉） | `docs/research/2026-11-11-model-upgrade-research.md` |

**被实测支持、但尚未进生产的方向**：
- Phase 1b：diarization 聚类 → 簇质心命名（跨场 EER 20.7%→14.8%；
  验证集段级 0.5370→0.5970）。结论是**命名是瓶颈**（簇纯度 0.85 vs 簇命名正确率 0.64–0.71，
  命名天花板 0.83 ⇒ 24 个点丢在命名）。
- Phase 1h：1.5s / 50% 重叠滑窗作聚类输入单元（验证集段级 0.5970→0.6534，+5.6 点；
  主导簇纯度 0.7809→0.8190）——**代码里没有滑窗实现**（grep app/ 零命中）。
- Phase 1f/1j：产品形态「自动聚类 + 人工给簇命名」，簇级裁决表/接口已建，
  但 `CLUSTER_NAMING_ENABLED=False`、`meeting_cluster_adjudications` 0 行。

---

## 3. 当前问题清单（按优先级）

### P1-① 未被声纹覆盖的活跃成员永远不会被命名

- 7 名活跃成员无声纹：刘子煜、陈天祥、肖佐林、胡小琪、李胜景、贾琦（+CI 测试号）。
- 历史上已证明给短插话型成员补声纹会抢别人（类 20.243：留一 0/6 等），
  但"不覆盖"意味着他们发言一定变成 `发言人X` / 并进别人的簇。
- 关联：`extract_context_speakers` 若从摘要里识别出这些无向量的人名，
  还会触发 enrolled 池过滤后只剩极小候选集（319 的 ctx 只有 4 个人名）。

### P1-② 命名失败 / 匿名大簇（319：34.4% 的段落进匿名簇）

- 319 的 `发言人D`(736) + `发言人A`(515) 两个大簇未命名；`发言人?` 341。
- 原因只有两类：真实发言人无声纹（见 P1-①），或过不了 4 道质量门 / margin / 上下文池过滤。
- 已知命名瓶颈：簇纯度 0.85 但命名正确率 0.64–0.71（Phase 1b），
  **簇名错 ⇒ 整簇皆错**；已验证的"簇级人工命名 + 滑窗"没有上线。

### P1-③ 上下文过滤可能把真Speaker踢出候选池

- `post_meeting_tasks.py:1134-1137`：`enrolled_filtered = [e for e in enrolled if e[1] in ctx_names]`，
  非空就整体替换候选池。
- 319：ctx（元数据 4 人 ∪ 历史 16 人）把 15 名 enrolled 过滤到 11 名
  （周之超、宋洋、王书馨、韩重阳被移除）。若其中有人参会，其簇只能匿名。
- 历史教训（类 20.249 B1）：候选池不覆盖台账真值人物 ⇒ 直接兜底给池里最像的别人。

### P2-① 候选池与阈值不统一

| 位置 | 阈值 | 候选池 |
|---|---|---|
| `identify_speaker_anchored` | `MATCH_THRESHOLD=0.65` + margin 0.05 | **8 个 anchor** |
| `identify_speaker_by_embedding`（簇代表） | 0.65 | 15 名 enrolled |
| `vote_with_quality_gates` | `center_dist 0.75 / match 0.70 / avg_conf 0.30` | 15 (或 ctx 过滤后) enrolled |
| `low_occupancy_filter` | 1.5s / 3.0s / 5% | 命名改 `发言人?` |

- `match_threshold=0.70` 与 `MATCH_THRESHOLD=0.65` 是两套口径；
  同一个段在逐段路径与簇投票路径可以得出不同答案（最终以簇投票为准）。
- 阈值大部分写在函数默认值里（改要动代码），只有 margin 在 `config.py`。

### P2-② 短段损失与低占比过滤

- `<0.5s` 段直接跳过 embedding → 必为 `发言人?`：319 是 341/3635=9.4%，
  近期会议 5.9%–9.4%。
- 短插话成员（1.5–3s）embedding 不稳、margin 易弃权（类 20.243/20.245），
  簇内票数不够 ⇒ 整簇被质量门拒（`min_votes=3` 或 `votes_ratio<0.30`）。
- `low_occupancy_filter`（最大段<1.5s / 总时长<3s / 占比<5% 任一）进一步把已命名的人回写为 `发言人?`。

### P2-③ 声纹库质量与"永久 anchor"

- 8 个 anchor 中质量偏弱的（历史实测）：杜同贺 n=4（与王天志距离 0.6116，在 0.65 内）、
  宋洋 n=6（曾误抢）、陈金薪 n=38（历史 250 场冒名多）。
- `voice_confirmed_at` 非空 = **永不再修改**（无自动纠错）；一旦污染是永久的。
- 非 anchor enrolled（7 人）参与 `vote_with_quality_gates`，其质心多为**单场素材重建**
  （11-11 的 275 簇：关小未/吴怡霏；11-11：王书馨/刘莫菲；10-30：韩重阳/吴孟铨）——
  单场过拟合风险（类 20.243 ②：单场样本会吸走他人语音）。

### P3-① 流水线效率与工程健壮性

- 逐段循环里调 `identify_speaker_anchored(db, seg_audio)`：
  - 内部每次 `extract_embedding(audio)` **重新跑一遍模型**（2.2 已批量算过 seg_embeddings）
  - 内部每次 `get_anchor_members(db)` 发一次 DB 查询（N 段 ⇒ N 次 SELECT）
  - 319：identifying_speakers 97.5s（3635 段）
- `extract_context_speakers`（`voiceprint_voting.py:688-696`）在 async 函数里
  `create_engine(settings.DATABASE_URL)` 做**同步**查询 —— 阻塞事件循环；每次调用新建连接。
- 流水线里取 enrolled 的查询 `select(Member).where(Member.voice_embedding.isnot(None))`
  **没有 `is_active` 过滤**（1127 行），与 `get_enrolled_members`（427 行有过滤）不一致；
  当前 15 名有向量的人恰好都 active 所以没暴露，但一旦停用成员仍留向量就会进候选池。
- `_load_pipeline` 捕获所有异常后 `self._pipeline=None`，后续 `extract_embedding` 返回全零向量
  ⇒ **整场全部变成 `发言人?`，无异常、无告警**（静默降级）。且 workers 启动时 modelscope
  会联网检查/下载模型文件（320 日志：`Downloading 9 files from iic/speech_eres2net...`）
  ⇒ 模型仓不可达且缓存缺失时静默全空。
- 声纹质量三件套（`voiceprint_quality_gate.py` / `voiceprint_cross_meeting_regression.py` /
  `voiceprint_quality_monitor.py`）2026-12-10 已删除（从未接线）⇒ 现在没有任何自动监控
  盯 unknown_speaker_ratio / anchor 漂移。
- 手工裁决（`meeting_speaker_adjudications`）只覆盖到 277 场，307/319 没有裁决。

### P3-② 其他

- 319 另有 `audio_drift_high`（墙钟差 6.6% > 5%）warn，与声纹无关但同场触发。
- 320 质量 fail 是测试音频几乎全静音（覆盖率 0.6%），不是声纹问题。
- `identify_speaker_anchored` docstring 里写的 "默认 0.10" 已过时（实际 0.05）。

---

## 4. 建议下一步（按投入/收益排序）

1. **开簇级人工命名闭环**：把 `CLUSTER_NAMING_ENABLED` 打开 + 给界面/接口让主指挥给
   匿名簇听样本命名；`meeting_cluster_adjudications` 表已存在，`build_combined_resolver` 已接线。
   （对应 319 的两个大匿名簇，人工命名可一次消掉 1251 段 34.4% 的未识别）
2. **补名字库覆盖面**：7 名活跃成员无声纹；尤其 319 的匿名大簇先要靠人听辨确认是谁，
   评估是否用**多场素材**建质心（单场已证会过拟合）。
3. **滑窗（Phase 1h）上线评估**：+5.6 点段级、主导簇纯度 +3.8 点在离线验证集成立，
   代码尚未落地；先做 shadow 对照再切。
4. **修工程性缺陷（低风险）**：
   - 逐段识别复用已算的 `seg_embeddings`（避免重复推理 + 每段查库一次）
   - `extract_context_speakers` 改异步查询 / 或预加载人名
   - enrolled 查询加 `is_active == True`
   - `_load_pipeline` 失败要 fail-loud（写告警/指标，不只返回零向量）
   - 统一阈值口径（0.65/0.70/0.75 的差异写清各自语义）
5. **恢复质量监控**：定期统计 unknown_speaker_ratio、anchor 互距、每场来源分布。

## 5. 一句话回答"现在到底哪些问题"

1. 模型不可换（已验否），只能从**覆盖/命名/阈值/接线**上改；
2. 最大头是**命名失败 + 无声纹成员**（319 的 43.8% 未识别里，两个匿名簇占 34.4%，短段占 9.4%）；
3. 多套候选池/阈值并存 + 上下文过滤会缩池，存在把真发言人踢出候选的风险；
4. 簇级人工命名与滑窗这两个已验证的正向方案**还没进生产**；
5. 若干工程缺陷（重复推理/逐段查库、同步 DB 阻塞、enrolled 未滤 is_active、
   模型加载失败静默降级、无质量监控）。
