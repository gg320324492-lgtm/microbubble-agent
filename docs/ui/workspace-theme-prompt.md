# 通用提示词：按「课题组网盘」工作台主题改造任意页面

> 用法：新会话里把本文件路径交给模型（或直接粘贴下方「提示词正文」），
> 把 `<目标页面>` 换成要改的页面即可。
> 本主题已在仪表盘（`Dashboard.vue`）与任务区（`TaskView.vue`）落地，可作为参照实现。

---

## 提示词正文

请把 `<目标页面>` 的 UI 从底层按「课题组网盘」工作台语言重建，**不要写覆盖层、不要在旧皮肤上打补丁**。

### 一、先读基准，再动手

1. 以 `web/src/views/DesktopDriveView.vue` 的 `.drive-workbench` 令牌块与 `web/src/views/drive/drive-view.css` 为视觉基准。
2. 参照实现：`web/src/views/Dashboard.vue`（整页改造）、`web/src/views/TaskView.vue`（表格/列表改造）。
3. 先量出基准页实际生效的令牌（用浏览器读 computed style），**不要凭记忆或文档写色值**。

### 二、令牌（在页面根节点原生定义，不依赖外部覆盖）

浅色：

| 用途 | 值 |
|---|---|
| 页面底色 | `#f4f2ea` |
| 卡片 | `#fbf9f3` |
| 描边 | `#e5e1d8` |
| 浅分隔线 | `#ece9e0` |
| 主墨色（标题） | `#151e28` |
| 正文 | `#333d49` |
| 次要文字 | `#4a5563` |
| 主色（墨绿） | `#0e766e` |
| 主色深（hover） | `#0b5d56` |
| 主色浅底 | `rgba(14, 118, 110, .09)` |
| 主色描边 | `rgba(14, 118, 110, .35)` |
| 主按钮渐变 | `linear-gradient(135deg, #0e766e 0%, #12897c 100%)` |
| 主按钮阴影 | `0 4px 20px rgba(14, 118, 110, .24)` |
| 危险 / 逾期 | `#c0562f` |
| 圆角 | `3px` |
| 数字等宽 | `ui-monospace, 'SF Mono', 'Cascadia Mono', Consolas, monospace` |
| 正文字体 | `-apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif` |

暗色（`[data-theme="dark"]`）：底 `#12191d`、卡 `#172126`、线 `#263740`、墨 `#e2ecea`、主色 `#35c2a4`、危险 `#ff8a6b`。

在根节点同时**作用域重映射**通用变量，使嵌入的子组件与 Element Plus 一次同肤：
`--color-primary`、`--color-primary-dark/-bg/-border`、`--el-color-primary`、`--color-bg-page`、`--color-bg-card`、`--color-border`、`--color-border-light`、`--color-text-primary/-regular/-secondary`。

### 三、结构语言

- **一个页面只有一层标题**。全局顶部栏已有位置信息，页内不要再出现同义标题；若需要，用一行「问候 + 时间 + 快捷入口」轻量信息条代替。
- **不要面包屑**：侧边栏已是唯一导航。
- **卡片 = 白底 + 1px 描边 + 3px 圆角 + 无阴影**。不要硬阴影、不要草线装饰。
- **表格/列表**：粘性表头；每行统一列网格（如 `[状态 28px] [标题 1fr] [标签 72px] [日期 96px] [操作 64px]`）；左右两栏共用同一套列定义保证逐行对齐；分组头部也套同一网格；分组间实线、行间浅线分隔。
- **操作按钮默认隐藏，行 hover / focus-within 时出现**（触屏常显）。
- 状态用**语义色小标签**（高=红、中=琥珀、低=灰；进行中=墨绿），逾期用 CSS 画的小圆点，**不要 emoji、不要 ⚠ 等特殊字符**。

### 四、文案与视觉克制（重要）

用户明确反感的几类，必须清除：

1. 特殊符号：`§`、`01/02` 之类编号前缀、`⌄`、箭头字符、emoji。
2. 全大写斜体英文标签：`TASKS`、`IN PROGRESS`、`DONE`、`ITEMS`。
3. 重复信息：
   - 页内标题与顶部栏重复；
   - 同一统计数字在两处出现；
   - 每行重复标注列标题已表达的语义（如「进行中」列里每行再写「进行中」）。
4. 衬线字体（Georgia / Songti / serif）——统一系统无衬线。
5. 大号装饰性圆圈按钮——改为平时淡描边、hover 才明显。

### 五、实现纪律

1. **原生重写**：删除旧皮肤对应的模板结构与样式块，不在其上叠加覆盖规则。
2. **脚本逻辑零改动**：`<script setup>` 一个字符都不改（如需删死代码，单独说明并给出 diff 证据）。
3. **只做页面级作用域**：若某条全局规则会波及全站（如全局按钮色），先回滚，再在页面根节点作用域内重写。
4. **样式检查必须通过**：`npm --prefix web run lint:css`（0 error）。项目规则禁止在 `color` / `background-color` 写死颜色值，全部走 CSS 变量；`#fff` 也不允许，用 `var(--el-color-white, #fff)` 或自定义 `--*-on-primary`。
5. **改前后行尾一致**：仓库存在 CRLF 与 LF 混合文件，用 Python 以字节处理，改完用 `git diff --stat` 确认改动规模合理。
6. **验收**：浏览器实测令牌值、旧类名已从 DOM 消失、控制台零报错，并截图核对首屏与滚动区。
7. **提交**：W100 两段式 —— 先提交源码，再 `npm --prefix web run build`，再单独提交 `web/dist`；两次构建须逐字节一致。

### 六、交付说明需包含

- 删掉了哪些旧结构（逐条）
- 新结构与令牌来源
- 保留了哪些功能（逐条核对，确认零丢失）
- 验证证据：令牌实测值、构建/检查结果、截图位置

---

## 附：参照实现的令牌命名

- 仪表盘：`--dash-paper / --dash-card / --dash-line / --dash-ink / --dash-primary / --dash-cta ...`（`web/src/views/Dashboard.vue`）
- 任务区：`--tv-*`（`web/src/views/TaskView.vue`）
- 网盘（基准）：`--color-*` 重映射（`web/src/views/DesktopDriveView.vue` 的 `.drive-workbench`）

新页面可沿用 `--tv-*` 或自定前缀，但**取值必须与上表一致**。
