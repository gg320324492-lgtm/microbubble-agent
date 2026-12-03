# GitHub Actions 耗时审计（2026-12-03，playwright.yml 除外）

> 范围：`.github/workflows/` 下 11 个 workflow（`playwright.yml` 由另一会话做 vite 缓存实验，未触碰）。
> 数据：2026-12-03 用 `gh run list` + `gh api .../runs/<id>/jobs` 拉取每个 workflow 最近 5 次 run 的
> job/step 时间戳；逐文件耗时来自各 run 上传的 `baseline-merged-reports`（junit XML）artifact。
> 分支：`ci/workflow-audit`（基于 main `1f862c7ee`），未合并 main。

## 结论摘要

1. **最贵的单条链路是 server-tests-baseline（8 片硬门）**：典型墙钟 813s（5 run 中位），
   其中每片 `Install dependencies` 150~249s（8 片各付一次）、`Run shard` 452~662s。
   墙钟由最慢片决定，而原字母序分片实测负载差 270s 以上。
2. **image-scan 每次从零 `docker build`**：app 镜像 Build image 286~426s，而 build-image.yml
   用同一 Dockerfile + 同一 context 且已维护 GHA buildkit 缓存（命中时 72~160s）。
   只读复用该缓存后实测 **346/329s → 171s（−51%）**。
3. **image-scan 每个镜像扫两遍**（sarif + table/gate 各一次，各 113~159s），这是比构建缓存
   更大的重复开销，但两者语义不同（gate 带 `ignore-unfixed`），本次只记录、不改。
4. **门禁覆盖与 required checks 不一致**：main 的 9 个 required context 全来自
   server-tests-baseline，但该 workflow **没有 `pull_request` 触发**；实测 PR #12 只带了
   3 个检查（Alembic / secret-scan / qa-bench D7）就被管理员合并 ⇒ required 对 PR 实际是装饰。

## 一、审计表

| workflow | 触发 | 典型墙钟（证据 run） | 最大 step | 缓存 / 门禁 |
|---|---|---|---|---|
| server-tests-baseline | push main（app/tests/requirements/自身）+ dispatch；**无 PR** | **813s 中位**（802s `46628885103`，922s `46579397440`，719s `46552671913`） | `Run shard` 452~662s；`Install dependencies` 150~249s ×8 | pip cache **命中**（setup-python key 含 requirements 哈希）；9 个 required context |
| image-scan | PR（Dockerfile/docker/compose）+ push（requirements/.trivyignore/自身）+ 周一 05:00 UTC + dispatch | **761s 中位**（620s `46559134271`，903s `46528349838`） | `Build image` 286~426s；每镜像 2 次 Trivy 扫描各 113~159s | **无镜像构建缓存**（本次实验修复，见 §四） |
| build-image | push main（app/scripts/alembic/Dockerfile/requirements/自身）+ dispatch | 90~253s（`46628885077` 90s，`46579397405` 189s） | `Build and push` 72~221s | buildx **gha cache mode=max**；命中 73s vs 冷 221s |
| qa-bench-smoke | PR/push main（agent/chat/self_rag/reminder/config/alembic/tests）+ dispatch | **177s 中位**（`46549859234` 177s，`46528349691` 168s） | `Pull pre-built app-test image` **78~158s** | 拉 GHCR 预构建镜像；无 pip/npm 参与 |
| lint-css | PR/push main（web/src、tests、tokens 等 13 条）+ dispatch | **139s 中位**（`46933223486` 153s，`46918647208` 139s） | `Run unit tests` 111~141s | setup-node npm cache 命中（install 9~12s） |
| qa-bench-baseline | PR（全量）+ dispatch | **47s 中位**（`46628553232` 48s） | `Install baseline test runtime` 9~15s | 无重缓存需求 |
| secret-scan | PR/push main+dev + 周一 06:00 UTC | **26s 中位**（`46933223485` 20s） | `Checkout` 15~21s | action 驱动，成本已很低 |
| rag-framework-ci（Alembic Single-Head Guard） | push/PR main + dispatch | **20s 中位**（`46933223519` 20s） | `Install migration dependencies` 7~8s | 无 |
| cert-expiry-check | 每日 03:23 UTC + push paths + dispatch | 13~19s（`46751151501` 13s） | 单 step 12~17s | **每日 schedule 自 11-28 起连续失败**：`releases.mnb-lab.cn` 证书 12-18 到期（<21 天阈值）；12-02 dispatch 曾成功 |
| desktop-release | tag push + dispatch | 185~205s（`36609587227` 185s） | `Gates + native + package + smoke` 109~119s | 仅发版时跑 |
| upload-download-page | 仅 dispatch | 3s（`36459413554`，2026-09-28） | — | 长期未用，可视为休眠 |

## 二、问题分类与根因

### 2.1 缓存缺失 / 未复用

- **server-tests 的依赖安装在 8 个分片里各做一遍**。pip 下载缓存是命中的
  （`46628885103` shard 0 日志 `Cache restored from key: setup-python-...-<requirements hash>`），
  但 `pip install` 仍要逐包落盘、`apt-get install libsndfile1` 仍要每片跑一次；
  8 片合计 20~33 分钟 runner 时间，墙钟多付 ~3 分钟。
  不建议缓存整个 site-packages：requirements 含 torch/nvidia，缓存体积会挤占
  10GB 仓库配额（buildx 缓存共用同一配额）。**本次未动**。
- **image-scan 无构建缓存**：已实测修复（§四）。
- lint-css / build-image / qa-bench-smoke 的缓存都已生效，无需再动。

### 2.2 串行 / 重复工作

- **image-scan 每个镜像跑两次 Trivy**（sarif + table/gate），实测各 113~159s。
  两者语义不同：sarif 不带 `ignore-unfixed`（给 code scanning 全量留档），
  table/gate 带 `ignore-unfixed: true`（只对有修复版的漏洞硬失败）。
  合并需要改成"一次 JSON 扫描 + 两次 `trivy convert`"或接受语义变化，属中风险，**未做**。
- **server-tests 分片不均衡**：字母序 round-robin 不按耗时分配，六个样本的最慢片
  424~756s，而按文件字节加权重排后为 403~469s（§三）。
- qa-bench-smoke 的 78~158s 花在拉 4.24GB 预构建镜像上。runner 每次都是全新环境，
  Actions cache 存 tar 的恢复成本不优于直接 pull；**无低风险改法**。

### 2.3 触发面与门禁真相

- **server-tests-baseline 没有 `pull_request` 触发**，只在 push main 后跑。
  PR #12 的检查列表只有 `Alembic single-head guard` / `Scan for secrets` /
  `D7 baseline` 三个，`mergedBy` 是管理员账号 ⇒ 9 个 required context 在 PR 上没有报告，
  合并靠 `enforce_admins=false` 放行，8 片测试实际是**合入后**才跑。
  这不是耗时问题，但决定了"CI 红"对合并的约束力，建议单独立项核对预期。
- image-scan 的 push 触发故意只覆盖依赖文件；改 `Dockerfile*` 后必须手动
  `gh workflow run`（本仓已有纪律，本次实测再次确认：push 只跑 app 一个镜像）。
- **server-tests shard 1 当前在 main 内容上就会红**：`tests/a11y/test_authed_field.py`
  的 `EXPECTED_RENDER_EVIDENCE` 与 `web/tests/visual/a11y/__snapshots__/*.txt` 脱节
  （文件记 `121:86`，表期望 `129:108`，5 个文件）。本分支未改 `tests/**` / `web/**`，
  所以这是**既有漂移**，与分片实验无关；但它会让任何一次 server-tests run 变红，
  建议尽快同步标定表（属测试基线改动，本次未动）。

## 三、实验 A：server-tests 分片按耗时代理加权

**改动**：`Split test files into 8 shards` 从"字母序 NR%8"改为"按文件字节降序 + 贪心分给最轻片"，
并在步骤内新增守恒检查（`文件总数 == 各片之和`，不等则 fail）。job 名 `shard 0..7` 与
`Merge baseline summary` 全部未动。

**候选代理的比较**（用 6 次 run 的 junit 逐文件耗时，把每种分配应用到同一批耗时上，
取最慢片的秒数；不引入会过期的静态耗时清单）：

| 分配策略 | A `46628885103` | B `46579397440` | C `46552671913` | E1 `47011557739` | E2 `47013934891` | 同日对照 `47015798342` | 最差 / 均值 |
|---|---|---|---|---|---|---|---|
| 字母序 round-robin（原） | 550.7 | 647.2 | 430.1 | 424.4 | 442.0 | 756.4 | **756.4 / 541.8** |
| 文件行数 | 466.6 | 481.7 | 435.2 | 440.8 | 408.7 | 561.9 | 561.9 / 465.8 |
| 测试函数数 | 398.4 | 444.6 | 371.3 | 447.6 | 433.6 | 450.8 | 450.8 / 424.4 |
| **文件字节（采用）** | 419.5 | 431.9 | 405.8 | 403.2 | 467.9 | 469.2 | 469.2 / 432.9 |

⚠️ **同 run 反事实有偏**：分片内测试共享同一个 postgres/redis，顺序与组合会影响单文件耗时，
所以"把某片耗时套到另一种分配上"只能作方向参考，最终判据用**实际 run**。两种加权代理
（函数数 / 字节）六样本均值只差 8.5s，在噪声内；保留实现更简单的字节版。

**实际 run**：

| run | 分配 | 墙钟 | 最大 `Run shard` | 最慢片占总测试时间 | 结果 |
|---|---|---|---|---|---|
| `47011557739` | 测试函数数 | 772s | 460s | 447.6 / 2814.6 = **15.9%** | 7/8 片绿；shard 1 红是既有 a11y 漂移 |
| `47013934891` | 文件字节 | **739s** | **481s** | 467.9 / 2774.3 = **16.9%** | 7/8 片绿；shard 7 红是**同一** a11y 漂移 |
| `47015798342` | 字母序（main 原版，同日对照） | 1072s | **772s** | 756.4 / 3246.4 = **23.3%** | shard 1 红（同一 a11y） |

对照 run 的整体测试总量比 E2 高 15%（3246 vs 2774 秒），所以墙钟差（1072 vs 739）不能直接
全归功于分片；**归一到"最慢片占比"**后：加权 15.9% / 16.9%，字母序四个样本 15.6% / 19.0% /
21.1% / 23.3%。加权两次都低于字母序均值（19.8%），与最好的字母序 run（15.6%）相当。

**a11y 失败的归因证据**：同一测试在 E1 落在 shard 1、在 E2 落在 shard 7，失败内容完全相同
（5 个基线文件记 `121:86`、标定表期望 `129:108`）⇒ 跟着测试文件走，与分片无关。
本分支未改 `tests/**` / `web/**`，main 内容上同样会红。

**结论**：加权分片在 6 个样本上把最差情况从 756s 压到 469s，建议灰度采纳并观察一周
`Run shard` 最大值中位数；若一周内没有稳定优势，回退成本只是一行 `git revert`。

## 四、实验 B：image-scan 只读复用 buildkit 缓存

**改动**：`scan` / `scan-deps` 的 `docker build` 换成 `docker/setup-buildx-action@v3` +
`docker/build-push-action@v5`（`load: true`），只加 `cache-from: type=gha`，**不写 cache-to**。
理由：build-image.yml 每次 push main 用同一 Dockerfile + 同一 context 维护默认 scope 的缓存；
只读复用不新增配额、不会与 build-image 的缓存互踢（其注释已说明 scope 共享风险）。

**实测（push run `47011542195`，app 镜像）**：

| 指标 | 改动前 `44764633212`（11-20） | 改动前 `42366476056`（11-07） | 改动后 `47011542195` |
|---|---|---|---|
| `Build image` | 346s | 329s | **171s** |
| job 总时长 | 678s | 521s | **463s** |
| Trivy sarif / table | 142s / 146s | 144s / — | 126s / 114s |

日志有 8 处 `CACHED`，且 buildx 打印
`refs/heads/main: read` ⇒ 确实读到了默认分支的缓存。**结论：采纳**。
该 run 最终红是 push 硬门的真实命中：`Total: 44 (HIGH: 44)`，例如
`libcups2 CVE-2026-34980`（有修复版），与缓存改动无关。

## 五、采纳清单（按预期收益排序）

| 项 | 预期节省 | 风险 | 状态 |
|---|---|---|---|
| server-tests 字节加权分片 | 最慢片 756→469s（六样本最差），占比 23.3%→16.9%（同日对照）；实际墙钟 1072→739s（总量差 15%，不宜直接比） | 低：所有测试仍恰好跑一次，job 名不变；已加守恒检查 | 已实测，建议灰度采纳一周 |
| image-scan 只读 buildkit 缓存 | app 镜像构建 −158~175s/次；job −58~215s | 低：只读、不写缓存；miss 时等价于原行为 | 已实测，建议采纳 |
| image-scan 合并两次 Trivy 扫描 | 每次 job −113~159s | 中：需保持 `ignore-unfixed` 语义，改扫描协议 | 仅建议，未实测 |
| server-tests 复用 app-test 镜像跑 pytest | 每片省 150~250s 安装，墙钟 ~2min | 高：硬门依赖镜像新鲜度，requirements 变更路径复杂 | 仅建议，未实测 |
| 修正 a11y 标定表漂移 | 解除当前 server-tests 必红 | 属测试基线改动 | 仅建议（本任务禁止改基线） |

## 六、未实测项与原因

- **qa-bench-smoke 的 78~158s 镜像拉取**：runner 无持久磁盘，Actions cache 存 4.24GB tar
  的恢复成本不低于直接 pull，未找到低风险改法。
- **server-tests 依赖安装缓存**：site-packages 体积（torch/nvidia）会挤占 10GB 缓存配额，
  可能反向拖慢 build-image，未做。
- **PR 门禁语义**：需要主指挥确认"PR 是否必须走 required checks"，本次只取证不改配置。

## 附：证据 run 清单

- server-tests：`46628885103`、`46579397440`、`46552671913`、`46549859265`、`46249071731`；
  实验 `47011557739`（函数数权重）、`47013934891`（字节权重）、
  同日对照 `47015798342`（main 原版，分支 `ci/workflow-audit-control`）
- image-scan：`46559134271`、`46528349838`、`46521878464`、`46516352155`、`46464639272`（schedule 红）、
  实验 `47011542195`
- build-image：`46628885077`、`46579397405`、`46549859218`、`46249071699`、`46247647897`
- qa-bench-smoke：`46549859234`、`46528349691`、`46521878389`、`46516352029`、`46461475642`
- lint-css：`46933223486`、`46918647208`、`46868216425`、`46847312134`、`46731753016`
- 其余见 `.audit/runs.json`（未入库，仅本机过程数据）。