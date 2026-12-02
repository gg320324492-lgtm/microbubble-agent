# Playwright CI 失败自动分诊 — 历史 run 回放报告

- 日期：2026年12月03日
- 分支：`ci/triage-script`
- 脚本：[`scripts/ci/triage-playwright-failure.mjs`](./triage-playwright-failure.mjs)
- 回放对象：`46918648211` / `46868216467` / `46717459192`（均为 `Playwright Tests` 在 `main` 的真实失败 run）

## 1. 交付与约束

**只读分诊脚本**（Node + 系统 `gh`，无第三方依赖）：

```bash
node scripts/ci/triage-playwright-failure.mjs <runId>
node scripts/ci/triage-playwright-failure.mjs            # main 最近一次失败 run
node scripts/ci/triage-playwright-failure.mjs <runId> --json
```

- 数据源：
  - `gh run view <id> --log-failed`：`✘` 行（project / spec / 用例 / 耗时 / retry）+ 失败详情块。
  - `gh api repos/{owner}/{repo}/actions/runs/<id>/artifacts` + `gh run download`：
    `playwright-visual-diff`（`error-context.md` 的 `N pixels (ratio 0.00X)`）、
    `playwright-a11y-report`（`*-actual.txt` / `*-expected.txt` 的 `render-evidence` 与 `violations`）、
    `a11y-snapshots`（仓库基线副本，只留档不参与判定）。
- 缓存目录：默认 `<系统临时目录>/playwright-triage/<runId>/`，`--cache-dir` 可覆盖；
  运行时会打印实际路径。本次回放使用 `E:\_pw-triage\final\<runId>\`。
- **不修改任何 workflow / 测试 / 基线**；脚本只读日志与 artifact，不重录、不重跑、不评论。
- 分类不写死阈值：`30s`、`阈值 80`、`render-evidence` 数值全部从当次日志/artifact 读取
  （当前 `main` 的 spec 已改成 90s / 阈值 65，历史 run 仍是 30s / 80，脚本按实际值报告）。

## 2. 期望 vs 实际总表

| run | 任务期望 | 脚本实际输出 | 差异 / 结论 |
|---|---|---|---|
| `46918648211` | a11y 绿；visual 12 条 = 6 路由 ×（原始+retry）；分类为「超时」与「bodyText 文本守卫」混合，01-dashboard `Received 78` | a11y success；visual 原始 12 行 / unique 6 / retry 6 / 最终失败 6；bodyText 1（01-dashboard，阈值 80，`Received 78`）+ 超时 5 | **分类全对**。脚本额外给出超时位置：05/08/09/10 是 `page.goto`，06 是 `toHaveScreenshot`；01-dashboard 的 retry 也是 `toHaveScreenshot` 超时（主分类仍取原始 bodyText） |
| `46868216467` | a11y 6 例 01-chat/03-mobile-chat 的 render-evidence 漂移 + 1 例 02-drive color-contrast；visual 62 条，以 mobile_drive_comments(28)/secondary-routes(13)/visual-regression(14) 为主，主要分类「像素 diff」与「超时」 | a11y unique 7（6 render-evidence + 1 violations）；visual 原始 55 行 = 28/13/14，unique 28；全 run 原始 68 行 / unique 35 / 最终失败 33 / 转绿 2。分类：像素 diff 18、超时 7、unknown 3、render-evidence 6、violations 1 | **分类全对**。数量口径见 §4.1：55 visual 原始行 + 7 a11y unique = 62；按 attempt 计 68 行；按 unique 计 35 |
| `46717459192` | a11y 6 例 render-evidence 漂移（数值以日志为准） | a11y unique 6，全部 `expected 129:108 → actual 132:105`；另有 visual unique 5（03-chat 像素 4798 px / ratio 0.02，05/08/09/10 `page.goto` 超时）；全 run 原始 16 行 / unique 11 / retry 5 | **全对**。a11y 数值与日志逐条一致；visual 5 条未被任务点名，但脚本完整报出 |

## 3. run `46918648211`（visual 6 路由超时 + 01-dashboard 文本守卫）

| 用例 | 分类 | 关键数值 |
|---|---|---|
| 01-dashboard 截图对比 baseline | bodyText 文本守卫（另: 30 秒超时） | `01-dashboard` / 阈值 80 / `Received 78`；retry 在 `toHaveScreenshot` 超时 |
| 05-meetings 截图对比 baseline | 30 秒超时 | `page.goto` / 30000ms / 31.9s + 31.5s |
| 06-knowledge 截图对比 baseline | 30 秒超时 | `toHaveScreenshot` / 30000ms / 31.0s + 34.1s |
| 08-workspace-projects 截图对比 baseline | 30 秒超时 | `page.goto` / 30000ms / 31.1s + 31.4s |
| 09-workspace-members 截图对比 baseline | 30 秒超时 | `page.goto` / 30000ms / 32.1s + 30.9s |
| 10-project-stats 截图对比 baseline | 30 秒超时 | `page.goto` / 30000ms / 31.2s + 34.5s |

- 汇总：原始 12 / unique 6 / retry 6 / 最终失败 6 / 转绿 0。
- a11y job `success`，脚本未下载 `playwright-a11y-report`（本来也没有），只下载了 1.9 MB 的 `playwright-visual-diff`。
- 对账：与任务期望逐条一致；`01-dashboard` 的 `Received 78` 被正确读出（不是从测试源码里的字符串误判）。

## 4. run `46868216467`（最大样本：像素 diff + a11y 双类）

### 4.1 数量口径（解释「62 条」）

| 口径 | 数值 | 说明 |
|---|---|---|
| visual 原始 `✘` 行 | **55** = mobile_drive_comments 28 + secondary-routes 13 + visual-regression 14 | 含 retry attempt；与任务给出的三组数字逐项相同 |
| a11y unique 用例 | **7** = 6 render-evidence + 1 color-contrast | a11y 无 test retry；6 个渲染用例被 job 重跑一次，故原始 13 行 |
| visual unique 用例 | **28** = 14 + 7 + 7 | 27 个最终失败 + 1 个 retry 后转绿（03 meeting-room） |
| 全 run 原始 `✘` 行 | **68** = 55 + 13 | 含原始与 retry |
| 全 run unique 用例 | **35** = 28 + 7 | 最终失败 33，retry / job 重跑后转绿 2 |

⇒ 任务里的 **62** 对应「55 条 visual 原始失败行 + 7 条 a11y unique」；
若按 attempt 计是 **68**，按 unique 计是 **35**。分类没有差异，只是统计口径不同。

### 4.2 分类明细

| 分类 | 数量 | 代表数值 |
|---|---|---|
| 像素 diff | 18 | mobile_drive_comments 14 例：1519–1537 px / ratio 0.01；secondary-routes 4 例：1503 / 1537 / 2084 / **29756 px（ratio 0.10，01-home-bell）** |
| 30 秒超时 | 7 | 全部 visual-regression：03-chat 为 `toHaveScreenshot`，其余 6 条为 `page.goto`；耗时 30.9–33.1s |
| unknown（需人工） | 3 | secondary-routes 的 `toBeVisible` / `toHaveText` 断言（03 meeting-room、04 meeting-detail、07 file-detail），非 30s 超时也非 bodyText 守卫 |
| a11y render-evidence 漂移 | 6 | 01-chat / 03-mobile-chat × 3 projects：`expected 132:105 → actual 121:86` |
| a11y violations | 1 | 02-drive desktop-chrome：`violations 0→1`，`color-contrast ×3`，selectors `[".wb-total"] [".wb-lab:nth-child(1)"] [".wb-lab--gap"]`；该用例 job 重跑后转绿 |

- 重试合并：27 条 retry 行全部并入对应 unique 行；`03 meeting-room` 标「重跑后转绿」，
  `02-drive` 标「重跑后转绿」，其余 33 条为最终失败。
- a11y job 被重跑过一次：脚本按 `job+project+spec+title` 去重，未把两次 attempt 当成 14 条。
- 对账：主要分类「像素 diff + 超时」与期望一致；6 个 render-evidence 与 1 个 color-contrast 全部命中。

## 5. run `46717459192`（a11y render-evidence 6 例）

| job | 用例 | 分类 | 关键数值 |
|---|---|---|---|
| axe-core a11y | 01-chat baseline × harmonyos-arkweb / mobile-comments / mobile-iphone14 | a11y render-evidence 漂移 | `expected 129:108 → actual 132:105` |
| axe-core a11y | 03-mobile-chat baseline × harmonyos-arkweb / mobile-comments / mobile-iphone14 | a11y render-evidence 漂移 | `expected 129:108 → actual 132:105` |
| visual regression | 03-chat 截图对比 baseline | 像素 diff（另: 30 秒超时） | `4798 px` / ratio 0.02 / retry `page.goto` 超时 |
| visual regression | 05-meetings / 08-workspace-projects / 09-workspace-members / 10-project-stats | 30 秒超时 | `page.goto` / 30000ms / 31.7–33.3s |

- 汇总：原始 16 / unique 11 / retry 5 / 最终失败 11 / 转绿 0。
- 对账：6 例 render-evidence 的数值与日志逐条一致；visual 5 条是回放时额外发现的完整信息。

## 6. 逐项差异表

| 检查项 | 期望 | 实际 | 差异 |
|---|---|---|---|
| run1 a11y 结论 | 绿 | `success` | 无 |
| run1 visual 条数 | 12（6×原始+retry） | 12 原始 / 6 unique / 6 retry | 无 |
| run1 分类 | 超时 + bodyText（01-dashboard Received 78） | bodyText 1 + 超时 5；01-dashboard `阈值 80 / Received 78` | 无；补充超时位置 |
| run2 a11y | 6 render + 1 color-contrast | 6 render + 1 violations（`0→1`，color-contrast ×3） | 无 |
| run2 visual 各组条数 | 28 / 13 / 14 | 原始 28 / 13 / 14 | 无 |
| run2 visual 主要分类 | 像素 diff + 超时 | 像素 diff 18 + 超时 7（另 unknown 3） | 无；3 条元素/文本断言按设计归 unknown 需人工 |
| run2 汇总条数 | 「62 条」 | 原始 68 / unique 35 / 62 = 55 visual 原始 + 7 a11y unique | 口径差异，已说明 |
| run3 a11y | 6 render-evidence（数值以日志为准） | 6 render-evidence `129:108 → 132:105` | 无 |
| retry 合并 | 原始+retry 合并为一条并标注 | unique 行保留 `原始 + retry ×N` / `job 重跑 ×N` / `重跑后转绿` | 符合 |

## 7. 回放中发现并修正的问题（真实跑出来的，不是看代码）

1. **✓ 通过行被当成失败行**：首版把 `✓` 行也建成用例，run1 报出 48 个 unique（实际 6 个），
   且全部标成「重跑后转绿」。修正：`✓` 只用于给已失败的 key 记 pass，不创建新行。
2. **超时位置取错**：10-project-stats 原始 attempt 只有裸 `Test timeout`，retry 才有
   `page.goto` 栈帧；首版按出现顺序取了前者，显示「超时（other）」。修正：多条超时里优先
   取信息量最大的（`page.goto` > `toHaveScreenshot` > other）。
3. **a11y job 重跑被误标成 test retry**：a11y 配置 `retries: 0`，同一用例出现两次失败是
   job 重跑。首版标「原始 + retry ×1」，已改为「job 重跑 ×2」。
4. **artifact 缓存没有按 runId 隔离**：首版 `--cache-dir` 直接当运行目录，多 run 复用会互相覆盖；
   已改为 `<cache-dir>/<runId>/`。

## 8. 覆盖与限制

- 已实测分类：像素 diff、30 秒超时（`page.goto` / `toHaveScreenshot`）、bodyText 文本守卫、
  a11y violations、a11y render-evidence 漂移、unknown（元素/文本断言）。
- **基线缺失**（`A snapshot doesn't exist`）已实现但三个历史 run 都未出现，未拿到真实样本；
  若后续 run 出现会用同一错误块解析路径命中。
- `unknown` 是刻意保留的兜底：元素不可见、文本不匹配等不属于目标类别，脚本只给
  Expected/Received 摘要并标注「需人工」，不猜。
- a11y 的 `retries: 0` 与 visual 的 `retries: 1` 均按日志实际行为处理；
  不假定所有 job 都有 retry。
- 依赖 `gh` 登录态（`repo` 权限）与 artifact 未过期；artifact 过期时脚本降级为纯日志分诊并告警。

## 9. 真实耗时（单 run 分诊）

| run | 冷启动（含 artifact 下载） | 缓存命中 | 原人工排查（按任务背景） |
|---|---|---|---|
| `46918648211` | **13.4s**（下载 1.9 MB） | **7.9s** | 30–60 分钟 |
| `46868216467` | **22.4s**（下载 13.6 + 7.1 MB + 基线快照） | **8.6s** | 30–60 分钟 |
| `46717459192` | **21.6s**（下载 1.9 + 12.7 MB + 基线快照） | **7.6s** | 30–60 分钟 |

纯日志模式（`--no-artifacts`）run2 实测 **6.9s**。
⇒ 单 run 分诊从 30–60 分钟降到 **8–22 秒**（约 100–400 倍），且输出可直接决策的分类表。

## 10. 复现命令

```bash
node scripts/ci/triage-playwright-failure.mjs 46918648211
node scripts/ci/triage-playwright-failure.mjs 46868216467
node scripts/ci/triage-playwright-failure.mjs 46717459192
```

只读校验：脚本不会写 `web/tests/**`、不会改 `web/dist`、不会调用 `--update-snapshots`、
不会触发任何 workflow。

## 11. 结论

三个历史 run 的分类结果与任务期望逐条对账通过；run2 的「62」是统计口径差异
（55 visual 原始行 + 7 a11y unique），不是分类错误。脚本对 retry / job 重跑的合并、
像素数值、超时位置、a11y 两侧值均按真实日志与 artifact 输出，可直接用于 CI 失败分诊。