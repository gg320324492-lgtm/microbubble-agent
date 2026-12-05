# MicroBubble Agent — 瑞士网格重设计稿 v1

> **状态：设计稿。未合并、未发布、未改动任何现有产品代码。**
> 本目录是独立于 `web/src` 的静态原型，用于确认信息层级、栅格与视觉语言。
> 确认后再由你决定是否合并进 `web/src` 并上线。

### 交付验收（1440px 桌面 + 390px 移动端，逐页实测）

| 检查项 | 结果 |
|---|---|
| 横向溢出（`scrollWidth == innerWidth`） | 9 / 9 页通过 |
| 图片 404 | 0 |
| 骨架占位符残留 | 0 |
| JS 运行时异常 | 0 |
| 窄屏栅格降级 | 已修：12 栏 → 6 栏，跨栏块整行堆叠，指标块与人物卡保持两列 |
| 交互实测 | Hero 轮播（上下张 / 自动播放 / 进度条）、移动端全屏菜单（开合 + body 锁滚动）、方案页签切换，均通过 |

---

## 1. 这份稿要解决什么

现有界面是一套**功能面板**:Element Plus + NutUI 叠在一起，珊瑚橙（`#FF7A5C`）作为主色，
玻璃拟态与圆角卡片，信息密度高但缺少秩序。课题组每天在仪表盘、对话、知识库、会议、
文件空间之间来回切换，每一屏都像一张 Excel 截图。

重设计把它改成**科研仪器**：冷灰骨架、纯白工作面、单一自然赭木色承担全部强调，
发丝线代替阴影，12 栏栅格约束每一块内容，中文与英文共用一套节奏。

设计原则见 `index.html` 的 01 区（五条硬规则）。

---

## 2. 文件结构

```
web/design-showcase/swiss-bauhaus/
├── README.md              ← 本文件
├── index.html             设计系统总览（色彩/字体/栅格/组件/界面清单）
├── login.html             登录
├── dashboard.html         仪表盘
├── chat.html              Agent 对话
├── knowledge.html         知识库
├── meetings.html          会议（实时声纹识别室 + 纪要）
├── tasks.html             任务（含回收站与权限说明）
├── drive.html             文件空间（含共享申请/链接/版本）
├── workspace.html         研究项目（含里程碑与统计）
└── assets/
    ├── css/tokens.css     全部设计令牌（唯一真源）
    ├── css/base.css       重置 · 字体 · 12 栏栅格 · 应用外壳
    ├── css/components.css 组件层（按钮/卡片/表格/标签/聊天/波形…）
    └── js/showcase.js     原型行为（栅格叠加、主题切换、页签、滚动淡入）
```

### 本地预览

```powershell
python -m http.server 8124 --bind 127.0.0.1 --directory "E:\microbubble-agent\web\design-showcase\swiss-bauhaus"
# 打开 http://127.0.0.1:8124/index.html
```

也可以直接双击 `index.html`（全部使用相对路径，`file://` 下同样可用）。

每页页脚的「显示网格 Show grid」会叠加真实的 12 栏栅格，便于核对对齐。

---

## 3. 设计系统摘要

| 维度 | 规格 |
|---|---|
| 字体 | `"Helvetica Neue", Helvetica, Inter, "PingFang SC", "Microsoft YaHei", system-ui` |
| 数字 | `font-variant-numeric: tabular-nums`，指标用等宽数字 |
| 栅格 | 12 栏；沟槽 `clamp(14px,1.5vw,26px)`；页边距 `clamp(18px,3vw,52px)`；最大宽 1680px |
| 形状 | 方角（2–3px），**不用圆角卡片、不用渐变、不用玻璃拟态** |
| 分隔 | 1px 发丝线（`--rule` / `--rule-soft`），投影仅留给浮层 |
| 强调色 | 单一自然赭木 `--accent: #B1834F`，只用于「当前 / 新增 / 可操作」 |
| 状态色 | 仅语义用途（成功/警告/危险/信息），不再参与装饰 |
| 中文行长 | 用 `em` 不用 `ch`（`ch` 取自「0」字宽，中文语境下会把行压得过窄） |

### 令牌映射（旧 → 新）

现有令牌定义在 `web/src/assets/variables.css`，是**全仓唯一真源**，不能另起一套。
重设计对应关系：

| 旧 token | 旧值 | 新 token | 新值 | 说明 |
|---|---|---|---|---|
| `--color-primary` | `#FF7A5C` | `--accent` | `#B1834F` | 珊瑚橙 → 自然赭木，同属暖色家族但降饱和以适配冷灰骨架 |
| `--color-accent` | `#FFB347` | `--accent-soft` | `#D3B28A` | 金橙 → 浅赭，用于底纹与次级强调 |
| `--color-text-primary` | `#2D2D2D` | `--ink` | `#101010` | 正文更黑一档，与发丝线拉开层级 |
| `--color-bg-page` | `#F3F1ED` | `--paper` | `#F6F6F3` | 页面底色由暖米转中性冷灰 |
| `--color-danger` | `#F56C6C` | `--danger` | `#A8452F` | 语义色保留品牌暖调但压暗，不再与主色争抢 |

> 完整对照表见 `index.html` 02 区。

---

## 4. 与现有路由的对应

| 现有路由 | 组件 | 本稿 |
|---|---|---|
| `/login` | `LoginView` | `login.html` |
| `/dashboard` | `Dashboard` | `dashboard.html` |
| `/chat` | `chat/ChatViewSSE` | `chat.html` |
| `/knowledge` | `KnowledgeView` | `knowledge.html` |
| `/knowledge/:id` | `KnowledgeDetailView` | `knowledge.html`（右栏详情） |
| `/knowledge/graph` | `KnowledgeGraphView` | `knowledge.html`（图谱入口） |
| `/meetings` | `MeetingView` | `meetings.html` |
| `/meetings/room` | `MeetingRoomView` | `meetings.html`（实时识别室） |
| `/meetings/:id` | `MeetingDetailView` | `meetings.html`（纪要面板） |
| `/tasks` | `TaskView` | `tasks.html` |
| `/drive` | `DesktopDriveView` | `drive.html` |
| `/drive/file/:id` | `DesktopFileDetailView` | `drive.html`（版本/评论面板） |
| `/drive/share/:token` | `ShareView` | **本轮未出稿** |
| `/workspace` | `WorkspaceView` | `workspace.html` |
| `/project-stats` | `ProjectStatsView` | `workspace.html`（统计面板） |
| `/settings` | `SettingsView` | **本轮未出稿** |
| `/memory`、`/admin/*` | 各 admin 视图 | **本轮未出稿** |
| 移动端 `resolveMobileComponent` | 全部移动端视图 | **本轮未出稿**（见 §6 待确认） |

---

## 5. 合并落地方案（确认后执行）

### 阶段 0 — 令牌层
在 `web/src/assets/variables.css` 内**扩展**现有令牌（不要新建第二套变量文件）：
把新色值写进现有 `--color-*` 变量，并补 `--accent-*`、`--rule-*`、`--fs-*`、`--ls-*` 等新令牌。
**注意**：现有 variables.css 有 6 套主题（`--color-primary-rgb` 等派生），新令牌必须在全部主题里给值，
暗色主题已在 `tokens.css` 里给了对应的一套（`[data-theme="dark"]`），可作为暗色换算参考。

### 阶段 1 — 应用外壳
改 `web/src/layouts/MainLayout.vue`：左侧固定 rail（编号 + 中文两级标签 + 计数）替代现有 Element Plus 侧边栏，
顶部 topbar（面包屑 + 工具区）替代现有 header。移动端 rail 转底部导航条（≤720px）。

> 移动端当前是**独立组件**（MobileDashboard / MobileChatView / …），不走 MainLayout。
> 移动端需要单独出稿，不能直接缩放桌面稿。

### 阶段 2 — 组件层
把本稿的组件包成 Vue 组件，作为 Element Plus / NutUI 的**外观外壳**：
`BaseButton` `BaseTag` `BasePanel` `BaseCard` `DataTable` `StatBlock` `Field` `SearchBar` `Tabs` `Toolbar` `Meter` `Empty` `Notice` `Avatar`。

样式通过 `web/src/assets/element-plus-overrides.css` 收敛，而不是在每个 .vue 里写样式。

### 阶段 3 — 逐页迁移
按 `§4` 表格逐页替换，每迁一页跑一次：
- `npm run lint:css`
- `npm run test:unit`
- `npm run test:playwright:a11y`
- `npm run test:visual`（视觉回归快照需要 `--update` 重新基线）

### 阶段 4 — 打包纪律（**硬约束，勿踩**）
`web/dist` 是**入库产物**，且有 pre-commit 两段式硬校验（BUILD_ID 由源输入内容哈希派生）。
合并落地时必须遵守仓库既有纪律：

> **源输入改动先提交 → 再 `npm run build` → 再提交 dist。**

否则入库 dist 与源输入对不上，pre-commit 会直接拒绝提交。详见 `web/vite.config.js` 顶部注释与
`web/scripts/build-id.mjs`。

> 本设计稿目录**不在** `SOURCE_INPUTS` 清单内，因此新增/修改它**不会**改变 BUILD_ID，不会影响现有构建契约。

---

## 6. 需要你拍板的问题

1. **主色是否真的换掉？**
   现稿把珊瑚橙 `#FF7A5C` 换成了赭木 `#B1834F`。这是「你认可的那套风格」与「现有品牌色」的取舍点。
   若要保留珊瑚橙：改 `tokens.css` 一行 `--accent: #FF7A5C`，其余结构完全不变。

2. **中文正文 15px 是否偏小？**
   现稿沿用 15px（与旧稿一致）。中文长段落若觉得紧，建议提到 15.5–16px。

3. **Element Plus 是「覆盖」还是「替换」？**
   现稿假定用 CSS 覆盖层改 Element Plus 外观（成本低），而非整体换掉组件库（成本高、回归风险大）。

4. **移动端是否同一套视觉语言？**
   移动端是独立组件树，需要单独出稿再定。

5. **暗色主题怎么办？**
   仓库有 6 套主题。`tokens.css` 里已给出一套暗色换算，可作参考，但需要确认 6 套主题是否都要按新语言重做。

6. **本轮未出稿的页面**（设置、管理后台、记忆、公开分享页、移动端）是否需要补稿？

---

## 7. 与建筑事务所作品集的关系

这套设计语言来自另一件独立作品（建筑事务所作品集，宽幅室内视频轮播 + 瑞士网格 + 包豪斯）。
两者的共同底层是：`Helvetica` 字体栈、12 栏栅格、发丝线、单一暖色强调、大量留白、滚动淡入。
那件作品目前**只存在于本机**，尚未发布；若你需要，我可以把它的源目录一并整理出来。
