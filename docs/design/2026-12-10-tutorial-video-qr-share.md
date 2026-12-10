# 教程视频 + 设备二维码：设计与实施计划（2026-12-10）

> **目标**：在网盘上传设备使用教程视频 → 生成二维码 → 打印贴在设备上 → 用户用微信/浏览器扫码直接观看。
>
> **结论**：可行。现有网盘分享链路已覆盖 70%，缺 4 处后端/前端改动 + 1 处 token 稳定性修复。
> **状态**：仅设计，未实施（用户 2026-12-10 选择"先出详细方案"）。

---

## 一、现状盘点（逐项实测，2026-12-10）

| 能力 | 位置 | 结论 |
|---|---|---|
| 单文件公开分享 | `POST /api/v1/drive/files/{id}/share-link` | ✅ 已存在，返回 `token` + `share_url` |
| 公开落地页（免登录） | 路由 `/drive/share/:token` → [ShareView.vue](../../web/src/views/ShareView.vue) | ✅ 已存在，`meta` 无 `requiresAuth`，实测生产返回 200 |
| 分享元信息 API | `GET /api/v1/drive/share/{token}/info` | ✅ 免 JWT，返回 `file_name` / `expires_at` / `password_required` |
| 公开下载 API | `GET /api/v1/drive/share/{token}` | ✅ 支持 Range（`206`） |
| 提取码 | `share_password`（SHA256 存储）+ `POST /verify-password` | ✅ |
| 永久有效 | `expires_hours: -1` | ✅ |
| 二维码生成 | [QrCode.vue](../../web/src/components/common/QrCode.vue)（`qrcode@1.5.4`，输出 SVG） | ✅ 已在文件请求面板使用 |
| 上传上限 | `DRIVE_MAX_FILE_SIZE_MB = 30720`（30 GB），分片 5 MB | ✅ |
| HTTPS | 生产 `https://agent.mnb-lab.cn`，HSTS 已开 | ✅ 微信要求 |

---

## 二、必须补的 4 处（缺任一处，微信里只会"下载"不会"播放"）

### 1. `Content-Disposition` 写死 `attachment`

| 文件 | 行 | 现状 |
|---|---|---|
| [drive_files.py](../../app/api/v1/drive_files.py) | 3609 | Range 分支 `build_content_disposition("attachment", filename)` |
| 同上 | 3615 | 全量分支同样 `attachment` |
| [drive_folders.py](../../app/api/v1/drive_folders.py) | 217 | 文件夹公开下载同样 `attachment` |

微信内置浏览器遇到 `attachment` 只会拉起下载器，不会内联播放。

**改法**：加 `disposition` query 参数（`attachment|inline`，默认 `attachment` 保持现有行为），
`ShareView` 在渲染 `<video>` 时显式传 `?disposition=inline`。

> 私有端点 `GET /files/{id}/download` 已有这个参数（[drive_files.py:1290](../../app/api/v1/drive_files.py:1290)），
> 公开端点只是漏了 —— 属于「同一族缺陷只修了一条路径」，与类 20.260 同型。

### 2. 公开端点的 MIME 是 `.mp4` 字面量（更隐蔽，且会直接失败）

[drive_files.py:3583](../../app/api/v1/drive_files.py:3583)：

```python
content_type = f.file_type or "application/octet-stream"
```

而库里 `knowledge.file_type` 存的是**扩展名**（实测 `select file_type from knowledge where file_name ilike '%.mp4'` → `.mp4`）。
`.mp4` 不是合法 MIME，配合全局 `X-Content-Type-Options: nosniff`（云端 nginx 已开，实测响应头存在），
浏览器会**拒绝内联播放**，`<video>` 报 `MEDIA_ERR_SRC_NOT_SUPPORTED`。

私有端点在 2026-07-02 就修过（[drive_files.py:1317](../../app/api/v1/drive_files.py:1317) 用 `mimetypes.guess_type`），
公开端点与文件夹端点都没跟上。

**改法**：抽一个 `_resolve_content_type(file_type)` 工具函数，三处（私有下载 / 公开下载 / 文件夹公开下载）统一调用。

### 3. `ShareView` 没有播放器

[ShareView.vue:76](../../web/src/views/ShareView.vue:76) 只有「下载文件」按钮，全文件 `<video>` 出现 **0 次**。

**改法**：
- 复用 [FilePreviewDialog.vue:259](../../web/src/components/drive/FilePreviewDialog.vue:259) 的 `VIDEO_EXTS` / `AUDIO_EXTS` 判定；
- 视频/音频 → 渲染 `<video controls playsinline preload="metadata">`（`playsinline` 是 iOS 必需，否则强制全屏）；
- 保留下载按钮作为兜底；
- 播放源直接用 `fileDlUrl + '?disposition=inline'`（浏览器原生 Range，不经过 axios 拉 blob）。

> ⚠️ 不要学 `FilePreviewDialog` 的 `axios.get` → `blob` → `createObjectURL` 路径：
> 那会把整段视频读进内存（实测现有 5.7 GB 的 mp4），必须让浏览器直接对 URL 发 Range 请求。

### 4. 分享对话框没有二维码

[ShareDialog.vue](../../web/src/components/drive/ShareDialog.vue) 生成后只有「复制链接」「复制提取码」。

**改法**：生成成功后展示 `<QrCode :value="shareUrl" :size="200" level="Q" fgColor="#000" bgColor="#fff" />`
+ 「保存二维码」按钮（SVG → canvas → PNG 下载，或直接 `download` 属性存 SVG）。

---

## 三、致命但隐蔽：`share_token` 每次生成都会覆盖

[drive_service.py:1303](../../app/services/drive_service.py:1303)：

```python
token = secrets.token_urlsafe(24)[:32]
f.share_token = token          # ← 无条件覆盖
```

**后果**：同一个视频再点一次「生成分享链接」，**设备上已经贴好的二维码立刻失效**。
对「贴设备长期使用」这个场景是硬伤。

**改法**：`create_share_link` 增加复用分支 —— 若 `share_token` 非空、未过期、
且本次请求的「过期时间 + 提取码」与现值一致，则直接返回现有 token，不重新生成。
否则（用户主动改配置）才换新 token，并提示「旧二维码将失效」。

---

## 四、性能陷阱（播放前必须解决，否则会 OOM）

### 4.1 Range 请求会把整段读进内存

[drive_files.py:1433](../../app/api/v1/drive_files.py:1433)：

```python
async def _download_range(object_name, start, length):
    def _sync_range():
        response = file_service.client.get_object(bucket, object_name, offset=start, length=length)
        return response.read()      # ← 一次性读完 length 字节
```

浏览器首播通常发 `Range: bytes=0-`（开放式），于是 `end = file_size - 1`、
`length = file_size` ⇒ **整个文件读进内存**。app 容器 `mem_limit: 8g`，
现有 5.7 GB 的 mp4 一次就能打满。

**改法**：`_download_range` 改为**分块生成器**（8 MB/块），返回 `AsyncIterator`，
`StreamingResponse` 直接消费。同时可对开放式 Range 做上限截断（如单次最多返回 32 MB，
让浏览器自行继续请求）。

### 4.2 下载计数被 Range 请求灌爆

[drive_files.py:3580](../../app/api/v1/drive_files.py:3580) 在判断 Range **之前**就 `increment_download_count`。
一次播放会产生几十上百个 Range 请求 ⇒ `download_count` 虚高。

**改法**：只在「非 Range 请求」或「Range 起始为 0」时计数，或改为独立的 `play_count` 字段。

### 4.3 大文件没有 faststart

`ensure_faststart`（[file_service.py:51](../../app/services/file_service.py:51)）目前**只用于会议录音**
（`meeting_audio.py` / `meeting_recording.py` 调用），网盘上传链路**没有调用**。
moov atom 在文件尾时，首播必须等整段缓冲完才能出画面。

**建议**：教程视频**在上传前本地压好**（见第五节），不要指望服务端转码 —— 本项目**没有视频转码能力**
（`video_proxy_key` 只有读取方 [drive_files.py:1311](../../app/api/v1/drive_files.py:1311)，**没有任何写入方**，
`grep -rn "video_proxy_key" app/` 除注释外零命中）。

### 4.4 nginx 代理缓冲

云端 [tunnel.conf:144-148](../../nginx/cloud/tunnel.conf:144) 是 `proxy_buffering on` +
`proxy_max_temp_file_size 128m`。响应超过 128 MB 时 nginx 转直通，不会爆磁盘，但**首字节延迟会变高**。
小体积教程视频（< 50 MB）不受影响。

---

## 五、视频规格建议（这是能不能扫得动、播得顺的关键）

| 项 | 建议 | 原因 |
|---|---|---|
| 容器 | **mp4** | 微信对 `.mov` / `.mkv` 支持差；iOS 的 HEVC 在安卓微信里常黑屏 |
| 编码 | **H.264 (Baseline/Main) + AAC** | 兼容性最好；H.265 在部分安卓微信内置浏览器不支持 |
| 分辨率 | **720p** | 手机看足够；1080p 体积翻 2–3 倍 |
| 码率 | 1–2 Mbps | 3 分钟教程 ≈ 25–45 MB |
| 时长 | 建议 ≤ 5 分钟 | 长教程拆成多条，或首条只讲关键步骤 |
| faststart | **`ffmpeg -movflags +faststart`** | 边下边播，首帧不用等整段 |

压缩命令（本机已有 ffmpeg）：

```bash
ffmpeg -i 原始视频.mov -c:v libx264 -profile:v main -level 4.0 -vf "scale=-2:720" \
       -b:v 1500k -c:a aac -b:a 96k -movflags +faststart 教程_720p.mp4
```

**为什么强调体积**：播放链路是
`手机 → 云端 nginx → SSH 反向隧道 → 本机 PC → MinIO`。
隧道带宽有限，5.7 GB 的视频在手机侧基本等于「转圈到放弃」。

---

## 六、二维码的可扫性（贴设备场景的硬要求）

| 项 | 要求 | 说明 |
|---|---|---|
| 配色 | **白底 + 纯黑码** | `QrCode.vue` 默认 `fgColor: currentColor` + `bgColor: transparent`；贴在深色外壳上、或暗色模式下会直接扫不出来。必须显式传 `fgColor="#000"` / `bgColor="#fff"` |
| 静区 | `margin: 4` | 组件默认 `2`，贴纸裁剪后容易把静区切掉 |
| 纠错等级 | **`level: "Q"`（25%）或 `"H"`（30%）** | 设备上会沾油污/磨损，H 更稳但码点更密；A4 打印建议 Q |
| 物理尺寸 | **≥ 3 cm × 3 cm** | 手机 20–30 cm 距离可扫 |
| 内容 | **短链接** | `https://agent.mnb-lab.cn/drive/share/<32字符>` ≈ 70 字符，QR 版本约 5–6，密度可接受。**不要**把文件名/说明塞进二维码 |
| 打印 | 矢量 SVG 直接打印 | `QrCode.vue` 输出 SVG，放大不失真 |

---

## 七、实施清单（按依赖顺序）

### 后端（改完必须 `docker restart app`）

| # | 文件 | 改动 | 行数 |
|---|---|---|---|
| B1 | `app/api/v1/drive_files.py` | 抽 `_resolve_content_type()`，私有/公开/文件夹三处统一 | ~15 |
| B2 | `app/api/v1/drive_files.py` | 公开下载端点加 `disposition` 参数（默认 `attachment`） | ~10 |
| B3 | `app/api/v1/drive_folders.py` | 文件夹公开下载加 `disposition` + MIME 推断 | ~10 |
| B4 | `app/api/v1/drive_files.py` | `_download_range` 改分块流式；开放式 Range 截断 | ~25 |
| B5 | `app/api/v1/drive_files.py` | 下载计数只在非 Range / Range 起始 0 时 +1 | ~5 |
| B6 | `app/services/drive_service.py` | `create_share_link` 复用未过期且配置一致的 token | ~20 |
| B7 | `app/schemas` / 响应体 | `/share/{token}/info` 增加 `file_type`（前端判播放器要用） | ~3 |

### 前端（改完 `npm run build`，W100 两段式提交）

| # | 文件 | 改动 | 行数 |
|---|---|---|---|
| F1 | `web/src/views/ShareView.vue` | 按 `file_type` 渲染 `<video>` / `<audio>`，保留下载按钮 | ~60 |
| F2 | `web/src/components/drive/ShareDialog.vue` | 生成后展示二维码 + 保存 PNG/SVG | ~40 |
| F3 | `web/src/components/common/QrCode.vue` | 增加 `download()` 方法（导出 PNG） | ~15 |
| F4 | `web/src/views/ShareView.vue` | 移动端样式（当前 `.share-page` 已响应式，需实测） | ~10 |

### 测试

- `tests/test_drive_public_share_media.py`（新增）
  - `disposition=inline` 返回 `Content-Disposition: inline`
  - `.mp4` → `video/mp4`，`.mov` → `video/quicktime`
  - `Range: bytes=0-` 不会一次性读全文件（用 mock 断言 `read()` 调用次数 / 分块大小）
  - Range 请求不增加 `download_count`
  - 重复调用 `create_share_link` 且配置不变 → token 相同
- `web/src/views/__tests__/ShareView.test.js`（新增）：mp4 → 渲染 `<video>`，pdf → 只显示下载

---

## 八、验证清单（上线后逐条打生产域名）

```bash
# 1) 免登录可访问分享页
curl -sk -o /dev/null -w "%{http_code}\n" https://agent.mnb-lab.cn/drive/share/<token>

# 2) 元信息含 file_type
curl -sk https://agent.mnb-lab.cn/api/v1/drive/share/<token>/info

# 3) inline 播放：Content-Type 必须是 video/mp4，Disposition 必须是 inline
curl -skI "https://agent.mnb-lab.cn/api/v1/drive/share/<token>?disposition=inline" \
  | grep -iE "content-type|content-disposition|accept-ranges"

# 4) Range 生效
curl -sk -o /dev/null -w "%{http_code} %{size_download}\n" -H "Range: bytes=0-1048575" \
  "https://agent.mnb-lab.cn/api/v1/drive/share/<token>?disposition=inline"
# 期望 206，下载 1048576 字节

# 5) 内存不爆：播放一次后看 app 容器 RSS 是否稳定
docker stats --no-stream microbubble-agent-app-1
```

**真机验收**：微信扫二维码 → 应直接出现播放器（不是下载提示）→ 拖动进度条能秒跳（Range 生效）→
iOS Safari 不全屏（`playsinline` 生效）。

---

## 九、部署注意

1. **后端改动必须 `docker restart app`**（bind mount 只更新文件，进程仍持旧模块 —— 类 20.259）。
   ⚠️ **重启会中断正在进行的录音上传**，必须在没有会议录音时做。
2. 前端改动走 W100 两段式：源提交 → `npm run build` → dist 提交。
3. 生产验证用**资源指纹比对**（类 20.238），不能只看 push 成功 + CI 绿。

---

## 十、可选增强（本次不做，留作后续）

| 项 | 价值 | 成本 |
|---|---|---|
| 文件夹级分享（一个二维码含多个教程） | 设备有多条教程时省事 | 中（ShareView 已有 folder 模式，但只有下载链接，需加列表播放） |
| 访问统计（谁扫了、看了多久） | 知道哪些教程没人看 | 中（需新增播放埋点表） |
| 二维码短链（`/t/abc123`） | 码点更稀疏、更好扫 | 低（需新增短链表 + 跳转） |
| 视频自动转 720p | 上传即用 | **高**（本项目无转码能力，需新建 ffmpeg 任务链 + 存储成本） |
| 离线下载提示 | 弱网体验 | 低 |

---

## 十一、风险登记

| 风险 | 等级 | 缓解 |
|---|---|---|
| 微信内置浏览器拦截非备案域名 | 低 | 现域名已在用（会议、网盘均正常），无需处理 |
| 大视频播放打满 app 内存 | **高**（若不改 B4） | B4 必做；并限制教程视频 ≤ 100 MB |
| 二维码被重生成导致设备失效 | **高**（若不改 B6） | B6 必做 |
| 深色模式下二维码扫不出 | 中 | F2 显式指定黑白配色 |
| 隧道带宽不足导致卡顿 | 中 | 压到 720p / 1.5 Mbps |

---

# 十二、扩展需求：扫码登记使用人 + 使用记录列表

> 用户 2026-12-10 追加：「扫完二维码会填写使用人，然后前端有一个记录的列表，谁使用了哪些」。
>
> **结论**：可行，且本项目已有**完全同构的现成模式**可照抄 —— 文件请求（File Request）的
> 「公开 token → 免登录填写 → 后台私有列表」链路。不需要发明新架构。

## 12.1 为什么不能直接复用 `file_requests`

| 维度 | `file_requests` | 本需求 |
|---|---|---|
| 语义 | **收件**（外部人上传文件给我） | **登记**（外部人记录"我看过"） |
| 数据方向 | 对方 → 我方存储 | 我方 → 对方展示 |
| 关联 | `Knowledge.file_request_id` | 需要指向 `share_token` / 教程视频 |

硬套会把「上传」和「查看」混在一张表里，语义漂移（类 20.220：状态字段说谎）。
**正确做法是新建一张独立表，但照抄它的公开端点 + 私有列表这套骨架。**

## 12.2 数据模型（新增表）

```python
# app/models/share_usage.py（新增）
class ShareUsageRecord(Base):
    """教程分享的「谁看过/用过」登记。

    与 FileRequestUpload 的关系：同构不同物 —— 那个是"匿名上传会话"，
    这个是"匿名浏览登记"。两者都不带 JWT，靠 token 定位资源。
    """
    __tablename__ = "share_usage_records"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    share_token = Column(String(64), nullable=False, index=True)   # 对应 Knowledge.share_token
    knowledge_id = Column(Integer, ForeignKey("knowledge.id", ondelete="SET NULL"),
                          nullable=True, index=True)                # 冗余，便于按文件统计
    viewer_name = Column(String(100), nullable=False)               # 使用人（必填）
    viewer_contact = Column(String(100), nullable=True)             # 电话/部门（选填）
    note = Column(Text, nullable=True)                              # 备注（选填）
    client_ip = Column(String(45), nullable=True)                   # 与 audit_log 同口径
    user_agent = Column(Text, nullable=True)                        # 设备型号，排障用
    view_seconds = Column(Integer, nullable=False, server_default="0")   # 观看时长（心跳累加）
    created_at = Column(DateTime, nullable=False, server_default="now()")
```

**索引**：`share_token`、`knowledge_id`、`created_at`（列表按时间倒序分页）。

**alembic 迁移**：当前 head 是 `163_retrieval_trgm_indexes`（实测），新迁移编号 **`164_share_usage_records`**，
`down_revision = "163_retrieval_trgm_indexes"`。⚠️ revision id 必须 ≤ 32 字符（类 20.227 ③）。

## 12.3 API 设计

### 公开端点（免 JWT，与 `/drive/share/{token}` 同族）

| 方法 | 路径 | 说明 |
|---|---|---|
| `POST` | `/api/v1/drive/share/{token}/usage` | 提交使用登记，返回 `record_id` |
| `POST` | `/api/v1/drive/share/usage/{record_id}/heartbeat` | 累加观看时长（前端每 30s 一次） |

请求体：

```json
{ "viewer_name": "张三", "viewer_contact": "138****1234", "note": "3 号设备" }
```

**关键约束**（照抄 `file_requests` 的既有纪律）：

1. **token 必须真实存在且未过期** —— 复用 `DriveService.get_by_share_token()`，不存在返回 404。
2. **不返回任何私有信息** —— 响应只给 `{record_id, ok: true}`，绝不回传其他使用人的记录
   （否则 token 一外泄就成了「谁用过这台设备」的查询接口）。
3. **字段长度上限 + 内容清洗** —— `viewer_name` 1–100 字符，去掉首尾空白；
   空名拒绝 422（这是记录的核心字段，不允许「(匿名)」）。
4. **限流**：路径以 `/api/v1/drive/` 开头 ⇒ 会命中现有 `drive_upload` tier（POST 50/min）。
   ⚠️ **匿名 key 是 `{ip}:anon`**，会议现场多人同一 WiFi 会共享 50/min 配额。
   建议**新增独立 tier `share_usage`（60/min）**，理由与 `recording_heartbeat` 同：
   匿名共享 IP 场景下通用桶会被别人挤掉。⚠️ 改 `rate_limit.py` 属老基础设施，
   按项目惯例需主拍书面批准（CLAUDE.md W68 §3）。
5. **审计**：与匿名提交一致，`audit_log.user_id = NULL`、IP 必填（`get_client_ip`）。

### 私有端点（需登录）

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/api/v1/drive/share-usage` | 分页列表，支持 `token` / `knowledge_id` / `viewer_name` / 时间范围过滤 |
| `GET` | `/api/v1/drive/share-usage/stats` | 按文件聚合：每个教程被多少人看过、总时长 |
| `DELETE` | `/api/v1/drive/share-usage/{id}` | 删除单条（管理员清理误填） |

⚠️ **权限**：按项目现状「2026-09 单一团队空间，所有登录成员等权」，列表对全体登录成员可读。
若将来要收窄，判据应复用 `get_current_admin`，**不要在前端另写一套**（类 20.220）。

## 12.4 前端流程

### 扫码后的落地页（改造 `ShareView.vue`）

```
扫码 → /drive/share/{token}
        ├─ 视频/音频 → ① 使用登记卡片（名字必填、电话选填）
        │              ② 提交成功后 → 播放器 + 「已登记：张三」
        │              ③ localStorage 记住上次名字，下次扫码预填
        └─ 其他文件 → 保持现状（下载按钮），不强制登记
```

**为什么「先填后看」**：登记是这次需求的目的；如果先播后填，绝大多数人看完就关掉了。
但**必须给「跳过」的余地**——填表卡死会直接损失观看量。建议：
- 首次扫码：表单前置，但底部有「直接观看」小字链接（点了也播，只是不记录）；
- 同一设备（`localStorage` 命中）第二次扫码：**预填 + 一键确认**，不打断。

⚠️ **微信内置浏览器对 `localStorage` 是正常的**（不是无痕模式），可以放心用；
但**不要**用 `sessionStorage`（微信切后台再回来可能丢）。

### 后台记录列表

新增路由 `/drive/usage`，或在现有「分享中」面板（[DriveSharesPanel.vue](../../web/src/components/drive/DriveSharesPanel.vue)）旁加一个 tab。

建议**独立路由**，因为它和「分享链接管理」是两件事：

| 视图 | 内容 |
|---|---|
| 列表 | 时间 / 使用人 / 联系方式 / 哪个教程（文件名）/ 观看时长 / IP / 设备 |
| 筛选 | 按教程文件、按使用人、按时间段 |
| 汇总 | 顶部卡片：总登记数、今日新增、覆盖设备数（按 note 分组） |
| 导出 | CSV 下载（复用现有导出工具，若无则 `Blob` + `a[download]`） |

移动端：路由已用 `resolveMobileComponent` 模式，需同步提供 `MobileUsageView`（或先只做桌面端 + 移动端隐藏入口）。

## 12.5 观看时长（可选，但建议一起做）

单靠「登记了」无法区分「真看了」和「扫码填完就走」。做法：

- 播放器 `timeupdate` 每 30 秒调一次 heartbeat，服务端 `view_seconds = max(view_seconds, 上报值)`（取 max 而非累加，防重复上报刷时长）；
- 播放结束（`ended`）上报最终时长。

⚠️ **不要**用 `Date.now()` 差值上报（用户切后台会算进去），用 `<video>.currentTime`。

## 12.6 隐私与合规提示

- 收集「姓名 + 电话」属于个人信息，页面上**必须**有一行说明：
  「登记信息仅用于设备使用记录，不会公开」。
- **不要**在二维码 URL 里带任何个人信息（二维码是公开张贴的）。
- IP / UA 记录与现有 `audit_log` 口径一致，属既有实践，无需额外授权。
- **不记录**浏览者的微信 openid / 手机号（做不到，也不需要）。

## 12.7 实施清单（在第七节基础上追加）

### 后端（改完必须 `docker restart app`）

| # | 文件 | 改动 | 行数 |
|---|---|---|---|
| B8 | `app/models/share_usage.py`（新） | `ShareUsageRecord` 模型 | ~35 |
| B9 | `alembic/versions/164_share_usage_records.py`（新） | 建表 + 3 个索引 | ~45 |
| B10 | `app/api/v1/drive_share_usage.py`（新） | 2 个公开端点 + 3 个私有端点 | ~150 |
| B11 | `app/services/share_usage_service.py`（新） | 校验 token、写记录、聚合统计 | ~90 |
| B12 | `app/main.py` | 注册新 router | 1 |
| B13 | `app/core/rate_limit.py` | 新增 `share_usage` tier（**需主拍批准**） | ~5 |

### 前端

| # | 文件 | 改动 | 行数 |
|---|---|---|---|
| F5 | `web/src/views/ShareView.vue` | 使用登记表单 + 提交 + localStorage 预填 | ~90 |
| F6 | `web/src/views/desktop/UsageRecordsView.vue`（新） | 列表 + 筛选 + 汇总 + 导出 | ~220 |
| F7 | `web/src/router/index.js` | 新增 `/drive/usage` 路由 | ~6 |
| F8 | `web/src/views/DesktopDriveView.vue` | 侧栏/工具区加入口 | ~10 |

### 测试

- `tests/test_share_usage.py`（新增）
  - 无效 token → 404
  - 空 `viewer_name` → 422
  - 超长名字 → 422
  - 提交成功 → DB 有行、`audit_log` 有 `user_id=NULL` 记录
  - 公开端点**不泄露**其他记录（响应体只有 `record_id`）
  - 列表端点未登录 → 401
- `web/src/views/__tests__/ShareView.usage.test.js`（新增）：填名 → 提交 → 播放器出现；localStorage 预填生效

## 12.8 工作量与顺序

| 阶段 | 内容 | 预估 |
|---|---|---|
| 1 | 第七节 B1–B7 + F1–F4（播放 + 二维码） | 后端 ~90 行 / 前端 ~125 行 |
| 2 | 第十二节 B8–B13 + F5–F8（登记 + 列表） | 后端 ~320 行 / 前端 ~330 行 |
| 3 | 测试 + 真机验收 | — |

**两阶段可独立上线**：阶段 1 完成后就能「扫码看视频」；阶段 2 再加登记。
如果设备马上要贴码、但登记表还没定稿，**先上阶段 1 不影响后续**——
`share_token` 复用（B6）保证码不会因为阶段 2 上线而失效。

## 12.9 新增风险

| 风险 | 等级 | 缓解 |
|---|---|---|
| 匿名端点被刷（伪造使用记录） | 中 | 独立限流 tier + IP 审计 + 长度校验；不提供匿名读取接口 |
| 同一 WiFi 多人共享 50/min 配额 | 中 | 新增 `share_usage` tier（B13） |
| 表单摩擦导致观看量下降 | 中 | 提供「直接观看」跳过；localStorage 预填 |
| 记录含个人信息，被非授权人看到 | 中 | 列表需登录；页面加用途说明；不提供匿名读取 |
| `view_seconds` 被前端伪造 | 低 | 取 max 不累加；仅作参考指标，不作考核依据 |
