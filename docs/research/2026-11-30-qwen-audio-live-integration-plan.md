# Qwen-Audio-3.1-Live 接入调研与升级规划

> 日期：2026-11-30
> 范围：**只做调研与规划，不改任何生产配置、不新增依赖、不动 `app/` `web/src/` 代码。**
> 依据：本仓实测代码（文件:行号）+ 千问AI平台公开文档（模型页 / Realtime API 文档）。
> 目标：回答「这个实时双工语音模型能怎样接进本项目、能带来哪些新功能、按什么顺序做」。

---

## 一句话结论

**它值得接入，但接入点不是「替换会议转写」，而是新增一条「实时语音前台」通道。**
**本项目实际规模：单场组会 ≈ 2.5 小时，每周 1 次（月约 10.8 小时）。**

最稳的切入顺序是：**先做语音对话基建 → 再做会中语音助手（「随叫随到」，主目标）→ 最后才考虑会议实时字幕（可选）**。
会议正式转写、声纹聚类、纪要生成**保持现状不动**——它解决不了那三块的痛点，硬换只会更差。

**「随叫随到」的正解不是全时连流，而是「本地唤醒词 + 按需唤起云端会话」**：
- 全时连流 2.5 小时 = ¥30/场 ≈ ¥129/月，**且**音频上下文只留 300 秒（越跑越"失忆"）、会议室里会不停误触发
- **唤醒词**（sherpa-onnx KWS，38MB 模型跑在浏览器 WASM）= 零操作、零误触发、本地免费
  - 唤醒后走本地链路（`/ws/voice`，已实现）⇒ **¥0**
  - 唤醒后走 Qwen Live ⇒ ¥0.1–0.4/次 × 5 次 ≈ **¥0.5–2/场 ≈ ¥2–9/月**（按 30 秒–2 分钟真实交互算）
- 按住说话 = 唤醒词不可用时的兜底

---

## 一、模型能力边界（先把话说清楚）

### 1.1 平台给的能力

| 项 | 值 |
|---|---|
| 模型 ID | `qwen-audio-3.1-live` |
| 架构 | **前台语音模型 + 后台推理模型协同**；前台负责听/说/把握发声时机，后台负责推理/规划/工具调用 |
| 两种协作模式 | **Client 模式**（应用自己组织上下文、调自有 Agent，把结果交回前台）/ **Responses 模式**（平台调后台模型） |
| 输入 / 输出 | 音频 + 文本 / 音频 + 文本 |
| 输入音频 | PCM、**16kHz / 16bit / 单声道**，建议每 20–40ms 一帧 |
| 输出音频 | PCM、**24kHz / 16bit / 单声道** |
| 上下文（文本） | 最大输入 64K token |
| **上下文（音频）** | **最多 50 轮 / 累计音频 300 秒（5 分钟）**；超限自动丢弃更早历史，**不报错** |
| 限流 | RPM 60 / TPM 100,000 |
| 价格 | **¥0.00333/秒 ≈ ¥0.20/分钟 ≈ ¥12/小时** |
| 免费额度 | 36,000 秒（10 小时）—— **一次性**，且有「**用尽即停**」开关（默认开，不会意外扣费）（详见 §3.3） |
| 关键能力 | 双工（边听边说）、打断（barge-in）、**Function Calling（已验证，可接 RAG）**、`voiceprint_audio_urls` 声纹门控（最多 5 个） |
| 实测限制 | `smart_turn_v2` 静默失效（只能用 `server_vad`）；按**连接墙钟**计费 |

### 1.2 双工与打断的真实语义（决定架构）

- **服务端 VAD 检测到用户开口 → 自动取消当前回复**，返回 `response.done` 且状态 `cancelled`；客户端也可主动 `response.cancel`。
- `turn_detection` 三种：`server_vad`（按静音时长）/ `smart_turn` / `smart_turn_v2`（推荐，语义判断"说完了没有"）/ `null`（按住说话）。
- **`turn_detection` 与 `input_audio_format` 只能在「首次发送音频前」的 IDLE 状态修改**——这一条直接决定了会话生命周期设计（见 §5.3）。
- `smart_turn` 的 `voiceprint_audio_urls`：给最多 5 段参考音频，**只对这几个人声触发**。对"会议室里别人说话不该响应"这个场景，这是平台级解法。

### 1.3 ✅ 协议代次已实测确认（2026-11-30 Phase 0）

**结论：这是「新 URL + 旧事件名」的混合形态**，两套文档都不完全对。实测确认：

```
URL            : wss://maas.qianwenaiapi.com/api-ws/v1/realtime?model=qwen-audio-3.1-live
session.model  : qwen-audio-3.1-realtime-flash     ← 与 URL 的 model 不是同一个！
turn_detection : server_vad                        ← smart_turn_v2 静默失效
delegation     : {"type": "client"}                ← 必须显式传
```

| 事件 | 实测 |
|---|---|
| `session.update` | ✅ 唯一可用的配置事件 |
| `session.input_audio.append` | ✅ **唯一可用的推音频事件** |
| `session.item.create` | ✅ **函数结果回传用这个**（`item.type="function_call_output"`） |
| `input_audio_buffer.append` | ❌ unsupported_event（官方 Realtime API 文档写的那个） |
| `response.create` | ❌ `conversation has no messages` |
| `conversation.item.create` | ❌ Invalid client event |

服务端下行：`session.created` / `session.updated` / `session.usage.updated` /
`session.input_transcript.delta` / `session.output_transcript.delta` / `session.output_audio.delta` /
**`session.event`（函数调用等内层事件都包在这里）**

**完整实测报告见 `data/tmp/qwen-live-probe/PHASE0_RESULT.md`。**

#### ⭐ 1.3.1 Function Calling 已验证可用（实时 RAG 的基础）

这是「能不能语音调咱们的 RAG 库」这个问题的答案：**能，已验证。**

**回传工具结果用 `session.item.create`**，不是文档里说的 `conversation.item.create`：

```json
{
  "type": "session.item.create",
  "event_id": "<uuid>",
  "item": {
    "type": "function_call_output",
    "call_id": "<收到的 call_id>",
    "output": "{\"tasks\": [...]}"
  }
}
```

⚠️ **踩过的坑（8 个候选全被拒）**：
`session.function_call_output` / `function_call_output` / `session.input_function_call_output` /
`session.input_tool_output` / `session.tool_result` / `session.input_function_result` /
`session.function_result` —— **全部 Invalid client event**。

⚠️ **最危险的假阳性**：模型在等待工具结果时会说填充语「我来帮您查询…」并生成音频。
**这段音频不能当成"回传成功"的证据** —— 必须用「只有回传数据里才有的暗号」来判定。

**对照实验结果（真实会议 283 数据）**：

| | 不给工具 | 给工具 + 回传真实数据 |
|---|---|---|
| 工具调用 | ❌ 无 | ✅ `query_recent_meetings({"days": 7})` |
| 回答 | 「正在为您查询…请稍候」（纯填充语） | 完整复述会议内容 |
| 特征词命中 | **0/4** | **4/4**（韩重阳 / 树莓派5 / 无人水面艇 / 阶段评审） |

⇒ **模型没有内部知识，完全依赖回传数据**，这正是 RAG 想要的行为。
它还诚实报告「记录在此处被截断」——没有编造。

#### 1.3.2 下行事件有两层嵌套

函数调用相关的内层事件都包在 `session.event` 里：

```json
{"type": "session.event",
 "event": {"type": "response.function_call_arguments.done",
           "name": "query_member_tasks",
           "arguments": "{\"member_name\": \"杜同贺\"}",
           "call_id": "f0:call_xxx",
           "item_id": "f0:item_xxx"}}
```

⇒ 解析时必须 `msg.get("event")` 再取内层 `type`，直接匹配外层 `type` 会漏掉所有函数调用。

#### 1.3.3 ⚠️ 同音字问题必须处理

实测 3 次里 2 次把「杜同贺」听成「杜桐鹤」「杜同鹤」。

⇒ **工具层必须做姓名模糊匹配**（拼音 + 编辑距离），不能直接拿 `member_name` 去 SQL 精确查。
项目里已有 `member_service` 的姓名查询，需要加一层同音容错。

---|---|---|
| WS 地址 | `wss://{WORKSPACE_ID}.{region}.maas.aliyuncs.com/api-ws/v1/live?model=...` | `wss://maas.qianwenaiapi.com/api-ws/v1/realtime?model=...` |
| 推音频 | `session.input_audio.append` | `input_audio_buffer.append` |
| 收音频 | `session.output_audio.delta` | `response.audio.delta` |
| 收字幕 | `session.output_transcript.delta` | `response.audio_transcript.delta` |
| 断句 | `turn_detection: {"type":"duplex"}` | `turn_detection: {"type":"smart_turn_v2"}` |
| 委派 | `delegation: {"type":"client"}` | 文档未列（可能仅 Responses 模式） |
| 结束 | `session.closed` | `response.done` / `session.updated` |

**⇒ Phase 0 第一件事就是用一个 30 行脚本打两条 URL，确定账号实际能用哪一套。**
这不能靠猜：两套事件名不兼容，写错就是全链路重写。

---

## 二、本项目现状盘点（分层，带文件位置）

### 2.1 传输层

| 事实 | 位置 | 对本次的影响 |
|---|---|---|
| app 是**单 uvicorn worker**（无 `--workers`） | `Dockerfile:192` | 进程内会话注册表可用，不需要 Redis 广播 |
| nginx 已代理 `/api/v1/ws/`，`proxy_read_timeout 86400s` | `nginx/conf.d/tunnel.conf:97-108`、`:376-387` | 长连接天然支持；但**没有 `proxy_buffering off`**，音频帧要显式关掉 |
| 已有 6 个 WS 端点 | `chat.py:577`、`voice.py:165/230`、`meeting_progress.py:18`、`drive_collab.py:98`、`ws_notifications.py:127` | 有现成模式可抄 |
| Redis pub/sub 已用于会议进度与网盘协同 | `app/services/progress_service.py:120`、`drive_collab_service.py:321` | 若将来要多 worker，有现成广播机制 |
| 前端有 `wsClient.js` 单例 | `web/src/utils/wsClient.js:73` | **只做通知、无二进制收发**，不能直接复用 |
| 前端 WebSocket 直连只有两处 | `wsClient.js:73`、`useMeetingProgress.js:20` | 实时语音需要新的二进制 WS 客户端 |

### 2.2 ASR 层（三套并存，各有各的用途）

| 链路 | 实现 | 用途 | 是否真流式 |
|---|---|---|---|
| MiniMax `asr-1.0` | `app/services/minimax_asr_service.py:49/273` | **会议正式转写**（`MEETING_ASR_BACKEND=minimax`，`config.py:173`） | ❌ 批量 HTTP |
| VibeVoice-ASR 7B | `app/services/gpu_asr_client.py` → host:8005 | 会议转写**回退**（`GPU_ASR_ENABLED`） | ❌ 整段 |
| VibeVoice Streaming 7B | `app/gpu_worker/streaming_server.py:213` → host:8006 | `asr.transcribe_stream`（`app/voice/asr.py:182`） | ⚠️ 半流式（2.9s 增量块），**但占 ~16GB 显存** |
| SenseVoice-Small | `app/voice/asr.py:35` → 容器 :8003 | 通用 `/voice/asr`、声纹录入、drive 入库 | ❌ 按块 |
| **实时字幕（现役）** | `meeting_recording.py:535` | 前端每 5s 切窗 → MiniMax，**不落库** | ❌ 5s 硬切，已因体验问题关闭 |

**⇒ 关键判断：项目里"实时"这件事一直没有真正解决。** 现在的实时字幕是"5 秒硬切 + 无上下文"，这正是它被关掉（`AudioRecorder.vue:83` `LIVE_CAPTION_ENABLED=false`）的原因。

### 2.3 Agent 层（本次最大的可复用资产，也是最大的改造点）

| 事实 | 位置 | 影响 |
|---|---|---|
| 32 个 `@tool`，15 个模块 | `app/agent/tools/` | **接入后可以直接语音调用**：建任务、查会议、查知识库、联网搜索 |
| 注册表与传输层解耦 | `tool_registry.py:135-179` / `dispatch_tool:295` | 语音链路可直接复用，不必重写业务 |
| `ToolContext` 注入 db/redis/llm | `tool_registry.py:38-87` | 跨 event loop 安全铁律已定，照做即可 |
| **主循环是请求-响应式单轮生成器** | `agentic_loop.py:795` `run()` | ❌ **没有"边生成边插话"的通道**；barge-in 只能靠取消（`CancelledError` → `_sanitize_pending_tool_uses:73`） |
| 工具调用是"一轮取完再统一执行" | `agentic_loop.py:1259-1334` | 后台长任务（如 `auto_research`）期间前台无法播报进度 |
| SSE 事件协议可扩展 | `protocol.py:55-79`（17 种事件） | 加"音频 delta / 打断"事件只需加枚举分支 |

### 2.4 前端语音现状

| 事实 | 位置 |
|---|---|
| 全站录音单例，**唯一暴露 MediaStream** | `useGlobalRecorder.js:365` `getMediaStream()` |
| 实时字幕用 **ScriptProcessor**（已废弃） | `useLiveTranscription.js:121` |
| **前端零 AudioWorklet** | 全仓 grep 无命中 |
| 语音入口全是手动触发（按住/点击），无自动 VAD | `MobileVoiceInputButton.vue`、`VoiceRecorder.vue`、`VoiceTestDialog.vue` 等 6 个组件 |
| 后端 `/ws/voice/{user_id}` 已实现完整"ASR→Agent→TTS"闭环 | `app/api/v1/voice.py:165` |
| **但前端从未连接过 `/ws/voice`** | 全仓 grep 零命中 |
| 桌面端"语音对话"是占位 | `useChatViewComposer.ts:285` 弹"功能开发中" |
| TTS 用 Edge-TTS 17 个中文音色 | `app/voice/tts.py:20-36` |
| 前端已有 MSE 渐进播放 | `useChatStream.ts:1335` |

**⇒ 这是一个明确的缺口：后端做完了、前端没接。** 也就是说"实时语音对话"这个产品形态，本项目差的是最后一公里，而不是从零开始。

### 2.5 声纹与会议流水线（本次**不动**）

| 事实 | 位置 |
|---|---|
| 会议转写 → 声纹 → 纪要全在 Celery | `post_meeting_tasks.py:119` |
| 声纹 ERes2Net 192 维，`MATCH_THRESHOLD=0.65`，`VOICEPRINT_MIN_MARGIN=0.05` | `config.py:227`、`voiceprint_service.py:27` |
| 聚类投票是最终标签来源 | `voiceprint_voting.py:285` |
| 已知痛点：短插话型说话人之间 embedding 不可分、anchor 污染会吞整场 | CLAUDE.md 类 20.243 / 20.247 / 20.249 |

**Qwen-Audio-Live 不解决上述任何一条。** 它是"单人 ↔ 模型"的双工模型，不是多人 diarization 模型。

---

## 三、能力映射：能带来什么 / 带不来什么

### 3.1 ✅ 能带来（按价值排序）

| # | 新能力 | 现状 | 接入后 |
|---|---|---|---|
| 1 | **真正的实时语音对话** | 后端有 `/ws/voice`，前端没接；ASR 按块、TTS 整段、无打断 | 边说边听、可随时打断、延迟 1s 内 |
| 2 | **语音调工具（会中办事）** | 只能打字问"小气" | 说"记一下周五前把方案发给张老师"→ 直接建任务 |
| 3 | **会议实时字幕**（替代 5s 硬切） | 已关闭 | 连续流 + 上下文 + 语义断句 |
| 4 | **声纹门控**（只响应指定人） | 无 | `voiceprint_audio_urls` 平台级实现 |
| 5 | **语义断句** | 靠静音 1.5s（`segmenter.py:22`） | `smart_turn_v2` 判断"真说完了" |
| 6 | **语音情绪/语气** | 无 | `enable_speech_emotion` 默认开 |

### 3.2 ❌ 带不来（别指望）

| 问题 | 为什么不行 |
|---|---|
| 多人会议说话人分离 | 它是双工对话模型，假设"用户 ↔ 模型"轮流说话；直接用于多人会把对话压扁 |
| 长会议正式转写精度 | 官方优化目标是实时交互，不是 2.5 小时多人会议 CER |
| 静音录音 / 麦克风电平过低 | 换任何 ASR 都救不了（这是 284–294 连续质量 fail 的根因） |
| 纪要事实准确性 | 依赖转写正确 + 声纹正确 + 上下文压缩，模型层换不掉 |
| 替代 VibeVoice 省显存 | 它是云服务，本来就不占本地显存；但**也不会帮你释放 8006 那 16GB**（除非你顺手关掉它） |

### 3.3 💰 成本口径（按本项目实际会议规模修正）

**单价：¥0.00333/秒 = ¥0.20/分钟 = ¥12/小时。**（模型页标价）

**先纠正一个我此前算错的地方：¥1/次 = 5 分钟音频，这对唤醒交互是高估。**

| 交互时长 | 成本 |
|---|---|
| 30 秒（问一句、答一句） | **¥0.10** |
| 1 分钟（简短问答） | **¥0.20** |
| 2 分钟（多轮追问） | **¥0.40** |
| 5 分钟（此前我用的假设） | ¥1.00 |

唤醒词场景的真实交互通常是 **30 秒–2 分钟**，不是 5 分钟。所以单次成本是 **¥0.1–0.4**，不是 ¥1。

**实际会议规模（2026-11-30 主指挥确认）：单场 ≈ 2.5 小时，每周 1 次。**
⇒ 月频次 ≈ 4.3 场/月，月时长 ≈ **10.8 小时**。

| 场景 | 单场用量 | 单场成本 | 月成本（4.3 场） | 判断 |
|---|---|---|---|---|
| **全时连流**（会议全程挂着） | 150 分钟 | **¥30** | **¥129** | ⚠️ 见下方两条硬约束 |
| **唤醒交互 ×5 次**（每次 1 分钟） | 5 分钟 | **¥1** | **¥4.3** | ✅ 可忽略 |
| **唤醒交互 ×5 次**（每次 30 秒） | 2.5 分钟 | **¥0.5** | **¥2.2** | ✅ 可忽略 |
| 本地链路（`/ws/voice` + Edge-TTS） | — | **¥0** | **¥0** | ✅ 免费 |

#### ✅ 计费口径已实测确认：**按连接墙钟时间计费**

模型页只写「音频时长 ¥0.00333/秒」，没说是哪种时长。Phase 0 用三组对照实测：

| 用例 | 推音频 | 挂起 | 墙钟 | **计费** |
|---|---|---|---|---|
| A | **0 秒** | 15s | 16.7s | **15.001s** |
| B | 10s | 0 | 11.2s | 0.0（5s 心跳前断开） |
| C | 10s | 15s | 26.6s | **25.001s** |

**用例 A 是决定性证据：零音频、只建连挂着，照样扣 15 秒。**

⇒ **这是连接时长计费，不是音频计费。** 静音等待也在烧钱。

**对设计的硬约束**：
1. 唤醒 → 对话 → **必须立刻 `close()`**，不能挂着等下一条指令
2. 前端要做"说完 3 秒无后续 → 主动断开"
3. 服务端代理层要有**单会话硬超时**（建议 60–90 秒），超时强制断
4. 不能用"保持长连接 + 按需推音频"的省事写法

**好消息**：正因为按墙钟计费，唤醒交互的真实成本是**连接时长**而非对话轮数：

| 用法 | 单次连接 | 单场（5 次） | 月成本 |
|---|---|---|---|
| 问一句就走 | 30s | ¥0.5 | **¥2.2** |
| 多轮追问 | 60s | ¥1.0 | **¥4.3** |
| 挂着等下一句 | 150s（会议全程） | ¥30 | ¥129 |

✅ 「用尽即停」默认开启 ⇒ 实测不产生费用，本次探测消耗约 **4 分钟**免费额度。

#### 免费额度：**一次性 10 小时，且有「用尽即停」开关兜底**

控制台实测截图（2026-11-30）确认：

| 项 | 值 |
|---|---|
| 免费额度 | **剩余 36K 秒 / 100%** = 36,000 秒 = 10 小时 |
| **用尽即停** | **开关存在，且默认开启**（截图显示为开启态） |
| 有效期 | **页面未显示到期日** |

**「用尽即停」是这个模型最重要的安全设计**：开关开启时，额度用尽后**直接停服，不会自动转按量付费**。
⇒ **默认配置下不会有意外扣费**。要开始付费必须手动关掉这个开关。

关于周期，查证结论：
- 千问AI平台（qianwenai.com）的额度页面**只显示剩余量与百分比，不显示到期时间**。
- 阿里云百炼（同源平台）的新人额度政策是「一次性发放、有效期约 90 天、不重置」，
  但**不能直接套用到 qianwenai.com** —— 两者是不同控制台，需以本账号实际页面为准。
- ⇒ **按最保守理解：总共 10 小时，用完即停，不重置。** 若发现是月度重置，那是额外红利。

**10 小时免费额度能撑多久（按最保守理解）：**

| 用法 | 单场消耗 | 10 小时能用 |
|---|---|---|
| 全时连流 | 2.5 小时 | **4 场**（约 1 个月） |
| 唤醒交互 ×5 次（每次 1 分钟） | 5 分钟 | **120 场**（约 2 年） |
| 本地链路 | 0 | 不消耗 |

⇒ **这进一步支持"唤醒 + 本地链路优先"**：本地链路完全不碰这个额度，额度只留给真正需要自然人声的场合。

#### ⚠️ 口径修正：2.5 小时虽然"不算贵"，但仍然不能全时连流

原文档按「1 小时 / 5 小时」两档估算，与实际规模不符。改成 2.5 小时后，**成本从"需要产品决策"降为"可接受"（¥129/月）**，但另外两条硬约束**与成本无关、依然成立**：

1. **上下文只保留 300 秒音频（5 分钟）**——官方文档明确：音频最大 **50 轮 / 累计 300 秒**，超限**自动丢弃更早的历史**（不报错、不断流）。也就是说模型对**5 分钟之前说过的话**是"记不住"的。这与 `max_history_turns`（默认 20 轮，控制推理时参考几轮 QA）是两个不同参数。
   ⇒ 全时连流能一直跑下去，但**越跑越"失忆"**；要让它在 2.5 小时里持续有效，必须每 5–10 分钟把已确认内容压成摘要，通过 `session.update` 的 `instructions` 重新注入。
2. **多人会议室全时监听会不停误触发**——它是"用户↔模型"双工模型，会把 6 个人的讨论都当输入。

⇒ **结论：不是"付不起"，是"形态不对"。** ¥129/月完全在可接受范围，但花的钱买不到好体验——全时连流换来的是"不停插话 + 会话中途失效"。

#### 推荐形态与对应成本

| 形态 | 单场成本 | 月成本 | 体验 |
|---|---|---|---|
| **按住说话**（推荐先做） | ¥1 | ¥4.3 | 明确意图、零误触发、上下文永远够用 |
| 免提 + 本地唤醒词 | ¥5–10（只算命中唤醒后的会话） | ¥21–43 | 需要新增本地唤醒模型（约 50MB，不占 GPU） |
| 全时连流 | ¥30 | ¥129 | ❌ 不停插话 + 会话中途失效 |
| 全时连流 + 分段接力 | ¥30 | ¥129 | ⚠️ 能跑通但复杂，且误触发问题仍在 |

**注意 `voiceprint_audio_urls` 只能减少"别人说话"的误触发，不减少计费时长**——只要连着 WS 就在计费。所以省钱手段是**断流**，不是门控。

**⇒ 成本不是本场景的决策变量，形态才是。** 2.5 小时 × 每周 1 次的规模，¥129/月的全时连流也付得起；真正该选的是「按住说话」，因为它同时解决了成本、误触发、上下文三个问题。

---

## 四、三种接入形态与推荐

### 形态 1：替换现有 `/ws/voice/{user_id}`（推荐先做）

```
浏览器 ──WS(二进制 PCM)──> app 代理 ──WS──> Qwen Live
                                  ↑
                        本地 Agent（工具层不变）
```

- 前端从 `getMediaStream()` 取流 → AudioWorklet 切 20–40ms 帧 → 上行
- 下行：24kHz PCM 直接 `AudioBufferSourceNode` 排队播放
- 工具：Client 模式 → `function_call_output` 回传 → 复用 `dispatch_tool`
- 打断：服务端自动取消；前端收到 `response.done(cancelled)` 立即清空播放队列

**优点**：单人场景，冲突面最小，后端已有骨架。
**风险**：Agent 主循环没有插话通道——但**在这个形态下不需要**，因为"前台模型"本身就是那个插话通道，Agent 只负责执行工具。

### 形态 2：会中语音助手（「随叫随到」，本项目主目标）

这是用户真正想要的形态。核心设计是**本地门控 + 云端按需唤起**：

```
本地常驻（免费，零 API 调用）        云端（按需，按秒计费）
┌──────────────────┐              ┌──────────────────┐
│ 麦克风            │              │                  │
│   ↓              │              │  Qwen Live 会话  │
│ LiveSegmenter    │──命中───────>│  ≤5 分钟/次      │
│ （纯字节级 VAD）  │              │                  │
│   ↓              │<──24k 音频───│  带会议上下文     │
│ 按住说话 / 唤醒词 │              │                  │
│   ↓              │              └──────────────────┘
│ 会议录音（现有）  │
└──────────────────┘
```

**两种触发方式（按优先级）：**

| 方式 | 误触发 | 成本 | 实现难度 |
|---|---|---|---|
| **按住说话**（兜底） | 0 | ¥0.1–0.4/次 | 低——`turn_detection: null` 即 push-to-talk |
| 本地唤醒词 + 免提 | 极低 | ¥5–10/场 | 中——需新增本地唤醒模型（约 50MB，不占 GPU） |
| 全时连流 | 高 | ¥30/场 | 低但体验差 |

**为什么按住说话优先（作为兜底，而非终态）**：2.5 小时的组会里，用户真正需要问助手的时间加起来通常不到 5 分钟。按住说话把成本从 ¥30/场压到 ¥1/场，同时天然解决了"会议室里别人说话被当成指令"的误触发问题。
⇒ 但它需要人为操作。**主指挥已明确要求免操作**，故终态是唤醒词（见下节）；按住说话降级为"唤醒词不可用时的兜底"（模型加载失败 / iOS 后台 / 静音环境）。

#### ⭐ 唤醒词方案（2026-11-30 主指挥要求「不希望人为操作」）

**结论：可以做，且推荐做。** 技术选型如下：

| 项 | 值 |
|---|---|
| 引擎 | **sherpa-onnx KWS**（Apache-2.0，纯本地，零 API 调用） |
| 模型 | `sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20`，**约 38 MB** |
| 运行位置 | **浏览器 WASM**（onnxruntime-web），不占服务器 CPU、不占 GPU、不上传音频 |
| 支持语言 | 中英混说（拼音声母/韵母 + 英文音素） |
| 延迟 | chunk_size=8 约 **160 ms**；chunk_size=16 约 320 ms |
| 自定义唤醒词 | `keywords.txt` 每行「音素序列 @唤醒词」，用 `sherpa-onnx-cli text2token` 生成 |
| 前端增量 | **约 50 MB 首次下载**（38MB 模型 + ~12MB onnxruntime-web wasm），之后走缓存 |

**唤醒词建议：「小气同学」**（4 音节，比「小气」误触发率低一个量级）。
这与项目历史规划一致——`docs/archived/2026-07-12-root-snapshots/phase8-voice-assistant.md:15`
早已定下验收标准「说"小气同学"后 AI 响应"在的，请说"」。

**⚠️ 关键：唤醒词之后走哪条链路，有两种选择，成本差 100 倍**

| 链路 | 延迟 | 音质 | 成本 | 现状 |
|---|---|---|---|---|
| **A. 本地免费链路** | 3–5 s | Edge-TTS 机械音 | **¥0** | **已实现**（`app/api/v1/voice.py:165` `/ws/voice`：SenseVoice → Agent → Edge-TTS） |
| **B. Qwen Live 链路** | 1.5–2 s | 自然人声 + 可打断 | ¥0.1–0.4/次 | 需新建 |

⇒ **建议先做 A，验证唤醒体验；再按需升级到 B。** 唤醒词是两者共用的基础设施，不浪费。

**⚠️ 唤醒瞬间的音频不能丢**——用户说的是「小气同学，记一下周五交方案」，
如果检测到唤醒词才开始推流，「小气同学」这四个字就丢了。
⇒ 前端必须维护**3 秒环形缓冲区**，命中唤醒词时把缓冲 + 后续实时流一起送出。

**⚠️ 三个必须处理的坑**：

1. **误触发**——2.5 小时会议里大家会频繁说话，「小气」这种双音节词容易被撞上。
   ⇒ 用 4 音节唤醒词；命中后先播「在的，请说」再听指令（二次确认）。
2. **iOS 后台挂起**——Safari 切后台会冻结 WebAudio，唤醒词失效。
   ⇒ 会议期间页面本就前台，可接受；但要明确告知"切后台会失效"。
3. **首次加载 50 MB**——首次进入会议页会明显变慢。
   ⇒ 模型放 `web/public/`，用 `<link rel="prefetch">` 在登录后预取；加载完成前降级为按住说话。

**替代方案（若不想让浏览器背 50MB）**：服务端 KWS。
会议音频本来就每秒上传一次分片（`useChunkedRecorder` → `/audio-chunk`），
可以在服务端旁路跑 sherpa-onnx Python 版，零额外带宽。
代价：多 ~1s 网络延迟 + 服务端 CPU，且分片是 webm/opus 需要解码。
⇒ **推荐浏览器 WASM**，因为唤醒检测应当即时且离线可用。

**会议上下文注入**：唤起时把「当前会议已转写的内容摘要 + 上次组会结论」塞进 `instructions`，这样问"刚才说到哪了"能答得上来。

**工具白名单**（语音场景只给这几个）：
`create_task` / `update_task` / `query_tasks` / `query_meetings` / `get_recent_meeting_conclusions` / `search_knowledge`
**不给** `auto_research`（跑几分钟）、`generate_project_plan`（长任务）、`enroll_voice`（需多轮音频交互）。

### 形态 3：会议实时字幕（可选，评测通过才做）

- 复用会议录音流（`useGlobalRecorder.getMediaStream()`）
- 后端新增 `/ws/meetings/{id}/live-caption`，代理到 Qwen，**只取 transcript，丢弃音频**
- 不写库（与现有 `live-transcribe` 语义一致），结束仍走正式流水线

**关键取舍**：这条链路**只买"字幕质量"，不买"交互"**。2.5 小时全时连流 = **¥30/场 ≈ ¥129/月**。
⚠️ **即便成本可接受，音频上下文只保留 300 秒**——全时连流不会报错，但模型对 5 分钟前的内容已经"忘了"。做字幕本身没问题（字幕只要当下的音频），但要让它"记得会议上下文"就必须每 5 分钟重注入摘要。
如果 Phase 0 实测 CER 不比 MiniMax 好，就直接放弃——不值得为它付 ¥129/月。

### 推荐路线（按本项目实际规模修正）

**形态 1（语音对话基建）→ 形态 2（唤醒词 + 会中助手，主目标）→ 形态 3（字幕，可选）**

理由：
1. 形态 1 是基础设施（AudioWorklet + WS 代理 + 打断），形态 2 直接复用
2. 形态 2 是「随叫随到」诉求的正解：**唤醒词做到零操作**，成本 ¥0（本地链路）～¥2–9/月（Qwen Live）
3. 形态 3 是纯质量替换，收益可量化但成本最高（¥129/月），放最后且可砍

⚠️ **主指挥 2026-11-30 明确要求「不希望人为操作」** ⇒ 按住说话从"推荐先做"降级为"兜底"，
唤醒词升为终态。这也意味着 Phase 2 内部顺序是 **2A（唤醒词 + 本地免费链路）先落地**，
2B（切 Qwen Live）再升级——因为唤醒词是两条链路共用的基础设施，先做不浪费。

---

## 五、技术设计要点（给实现阶段用）

### 5.1 音频采集：必须换 AudioWorklet

现状 `useLiveTranscription.js:121` 用 `createScriptProcessor(4096,1,1)`：
- 主线程执行，会议页有渲染压力时会丢帧
- 已废弃，Safari 上行为不稳定
- 4096 帧 @48kHz ≈ 85ms，对双工偏大

**方案**：新增 `web/src/audio/pcm-worklet.js`，用 `AudioWorkletProcessor` 按 20ms 出帧，重采样 48k→16k，输出 Int16。采样率转换放 worker 里做，主线程零负担。

### 5.2 后端代理是必需的，不能让浏览器直连

三个理由：
1. **API Key 不能进浏览器**（项目铁律：密钥不出服务端）
2. 需要在服务端做**鉴权 + 限流**（现有 tier 体系 `app/core/rate_limit.py` 需新增 `realtime_voice` tier）
3. 需要在服务端做**计费熔断**（单会话最长 N 分钟、单用户每日上限）

代理实现要点：
- `websockets` 已在 `requirements.txt:33`（`>=12.0,<16.0`），**不需要新增依赖**
- 双向 `asyncio.Queue` 桥接，上下行各一个 task
- **上下行都要有背压**：`maxsize` 限制队列，满了就丢最旧的音频帧（宁可丢帧不可堆积）
- 会话注册表放进程内存（单 worker），key = `(user_id, session_id)`，带 TTL

### 5.3 会话生命周期（受 `turn_detection` 限制约束）

```
建连 → session.update(IDLE 态设 turn_detection/instructions/voice/tools)
     → 推音频 → 收 transcript/audio delta
     → [可选] 收到 function_call → 本地 dispatch_tool → function_call_output
     → 结束 session.close
```

⚠️ **`turn_detection` 只能在 IDLE 改** ⇒ 会话中途想从"按住说话"切"免提"必须**重建会话**。
⇒ 设计上：**一次会话一种模式**，切换时前端提示"正在重连"。

### 5.4 事件映射到现有 SSE 协议

新增 `StreamEventType`（`protocol.py:55`）：

| 新事件 | 语义 | 标注 |
|---|---|---|
| `voice_transcript_delta` | 用户说话的字幕 | `[increment]` |
| `voice_assistant_delta` | 助手回复文本 | `[increment]` |
| `voice_audio_delta` | 助手音频帧（base64 或走二进制通道） | `[increment]` |
| `voice_barge_in` | 被打断，前端清空播放队列 | `[snapshot]` |
| `voice_tool_call` | 语音触发的工具调用（复用 `tool_use` 也可） | `[snapshot]` |

⚠️ **`[increment]` / `[snapshot]` 必须逐个标**（CLAUDE.md 方案 C 铁律 3），混用会复现重复输出 bug。

### 5.5 工具桥接（Client 模式）

```
Qwen 发 function_call
  → 代理层转成 dispatch_tool(name, args, ctx)   # ctx 复用现有构造
  → 结果转 function_call_output 回传
  → 前台模型自然播报"已经帮你建好了"
```

要点：
- **只暴露白名单工具**。语音场景下建议只给：`create_task` / `update_task` / `query_tasks` / `query_meetings` / `get_recent_meeting_conclusions` / `search_knowledge`。
  **不要给** `auto_research`（会跑几分钟）、`generate_project_plan`（长任务）、`enroll_voice`（需要多轮音频交互）。
- 长任务工具必须改成"先回 accepted，再异步播报"——否则前台模型会干等。
- 写工具仍走 `WRITE_TOOL_NAMES` 白名单与反谎报 guard（`tool_registry.py:210`）。

### 5.6 nginx 需要改的地方

```nginx
location /api/v1/ws/voice-live {
    proxy_pass http://127.0.0.1:8000;
    proxy_http_version 1.1;
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection "upgrade";
    proxy_buffering off;          # ← 新增，音频帧不能被缓冲
    proxy_send_timeout 86400s;    # ← 现有 120s 偏短，长静音期会被断
    proxy_read_timeout 86400s;
}
```
⚠️ **`tunnel.conf` 是云端配置源**（CLAUDE.md 类 20.214 ⑤），改仓库文件才会在下次部署生效；只改云端会被冲回。

### 5.7 声纹门控（`voiceprint_audio_urls`）的可行性

- 平台要的是**音频 URL**（16k PCM/WAV），不是 embedding
- 本项目有 MinIO 里的会议音频，**可以从已确认的会议片段导出 3–5 秒 WAV**
- ⚠️ 但项目声纹有已知污染（CLAUDE.md 类 20.241：蒋芦笛 anchor 吸走他人语音）⇒ **参考音频必须来自人工确认过的片段**，不能直接取"标签是某人"的段
- 平台要求**公网可访问 URL** ⇒ 需要临时签名 URL，且**用完即失效**（隐私）

**⇒ 建议放到 Phase 3 再做，且先用"按住说话"绕开这个问题。**

---

## 六、分阶段规划

### Phase 0：可行性探测 ✅ **已完成（2026-11-30 实测）**

| 任务 | 结果 |
|---|---|
| 0.1 探测协议代次 | ✅ 确定：新 URL + 旧事件名（`session.input_audio.append`）；完整事件表见 §1.3 |
| 0.2 单段音频回环 | ✅ 端到端跑通：输入转写 → 文本回复 → 15.68s 语音回复（24kHz wav 可播放） |
| 0.3 网络质量 | ✅ 建连 **78–109ms**；真实响应延迟（说完→开口）约 **1.2–1.5s** |
| 0.4 中文质量抽样 | ✅ 会议 280 真实音频转写**几乎逐字正确**；回复专业准确 |
| 0.5 成本核算 | ✅ **按连接墙钟计费**（零音频挂 15s 也扣 15s） |

**关键实测数据**：

| 指标 | 实测值 |
|---|---|
| 建连延迟 | 78–109 ms |
| 响应延迟（VAD 判定说完 → 首个回复） | ~1.2–1.5 s |
| 输入转写质量 | 「请用一句话介绍微纳米气泡在污水处理中的应用」→ **100% 正确** |
| 回复音频 | 24kHz/16bit/mono，15.68s，rms 4302（正常音量） |
| 本次探测消耗免费额度 | 约 **4 分钟**（含所有试错） |

**踩到的 5 个坑（详见 `data/tmp/qwen-live-probe/PHASE0_RESULT.md`）**：

1. `input_audio_buffer.append` 不可用，必须用 `session.input_audio.append`
2. URL 的 `model` 与 `session.model` 是**两个不同的名字**
3. `turn_detection` 只能用 `server_vad`；`smart_turn_v2` **静默失效**（不报错但不工作）
4. 音频**必须有尾部静音**，否则 VAD 判不出"说完了"——前端必须补推 800ms–1.5s 静音
5. `conversation.item.create` / `response.create` 不可用 ⇒ 会议上下文只能走 `instructions`

**决策结论**：✅ 全部通过，可进入 Phase 1。
**遗留**：CER 尚未与 MiniMax 做严格对比（本次只做了定性抽样），若要上形态 3（会议字幕）需补此项。

### Phase 1：语音对话 + 实时 RAG（4–6 天）

| 子项 | 文件 | 说明 |
|---|---|---|
| 1.1 后端 WS 代理 | 新增 `app/api/v1/voice_live.py` | 双向桥接 + 会话注册表 + **单连接硬超时**（按墙钟计费，初版 90s → 多轮改造 300s → 与上游 180s 空闲超时对齐后定为 180s） |
| 1.2 上游客户端 | 新增 `app/services/qwen_live_client.py` | 封装实测协议（见 §1.3）；解析 `session.event` 两层嵌套 |
| 1.3 **工具桥接** | 同上 | 收 `response.function_call_arguments.done` → `dispatch_tool` → **`session.item.create`** 回传 |
| 1.4 **姓名模糊匹配** | `app/services/member_service.py` | 同音字容错（实测「杜同贺」→「杜桐鹤」），拼音 + 编辑距离 |
| 1.5 限流 tier | `app/core/rate_limit.py` | 新增 `realtime_voice`：10 次/分（实际实现放在 WS 路由内，见下方差异表） |
| 1.6 音频采集 | 新增 `web/src/audio/pcm-worklet.js` | AudioWorklet，20ms 帧，48k→16k，**停嘴后补推 1s 静音** |
| 1.7 WS 客户端 | 新增 `web/src/utils/voiceWsClient.js` | 支持二进制；复用 `wsClient.js` 的重连/鉴权思路 |
| 1.8 播放器 | 新增 `web/src/composables/usePcmPlayer.js` | 24k PCM 队列播放，支持立即清空（打断） |
| 1.9 UI | `ChatViewSSE.vue` 的 `voiceMode` | 把占位（`useChatViewComposer.ts:285`）换成真入口 |
| 1.10 降级 | 同上 | 连不上/超时 → 自动回退现有 `/voice/asr` + `/voice/tts` |

**语音可调用的工具白名单**（复用现有 `TOOL_REGISTRY`，无需重写业务）：

| 工具 | 对应你的问题 |
|---|---|
| `query_tasks` / `query_all_member_tasks` | 「每个人的任务」 |
| `get_task_stats` | 「任务统计」 |
| `query_meetings` / `get_recent_meeting_conclusions` | 「本周会议 / 上周会议内容」 |
| `get_meeting_detail` / `get_meeting_transcript` | 「某次会议具体讲了什么」 |
| `search_knowledge` | 「知识库里关于 X 的内容」 |
| `query_members` / `get_member_profile` | 「某人是谁 / 做什么的」 |
| `create_task` / `update_task` | 「记一下…」（写操作，需二次确认） |

**不给**：`auto_research`（跑几分钟）、`generate_project_plan`（长任务）、`enroll_voice`（需多轮音频交互）。

**验收**：
- 说一句 → 1.5s 内开始播报
- 问「杜同贺有什么任务」→ 真的查到并复述
- 问「上周组会讲了什么」→ 复述真实内容（不是编的）
- 中途打断能立刻停；断网重连后不重复播报
- **达到墙钟上限后强制断开**（计费保护；现为 180s，与上游空闲超时对齐；单轮空闲 30s 只收尾不断连）

#### Phase 1 落地记录（2026-11-30 实装，与上表的差异在此对账）

上表是规划稿，实际落地时**文件划分与三处技术路线都变了**，以本小节为准：

| 规划 | 实际 | 为什么改 |
|---|---|---|
| `web/src/audio/pcm-worklet.js` | **`web/public/pcm-worklet.js`** | Vite 会把 <4KB 的 worklet 内联成 `data:` URL，浏览器无法缓存且断点调试困难；放 `public/` 按绝对路径 `/pcm-worklet.js` 加载 |
| `voiceWsClient.js` + `usePcmPlayer.js` 两个文件 | 合并为 **`web/src/composables/useRealtimeVoice.js`** | 采集/WS/播放的状态强耦合（同一 `state` 机、同一 `close` 时机），拆开反而要互相传 8 个状态 |
| 1.4 拼音 + 编辑距离做同音字容错 | **改在 instructions 里注入成员名单** | 加拼音依赖要重建镜像；实测把 roster 写进 instructions 后「杜同贺」不再被听成「杜桐鹤」，零依赖 |
| 1.5 限流写在 `app/core/rate_limit.py` | **写在 `app/api/v1/voice_live.py` 内** | `rate_limit.py` 是 HTTP middleware，**覆盖不到 WebSocket 握手**；WS 必须自己查 |
| 1.10 连不上回退 `/voice/asr` | **不做自动回退** | 两条链路的交互模型完全不同（按住说话 vs 全双工），静默换链路会让用户以为「语音坏了」。改为明确报错 + 可重试 |

**新增/改动文件清单**：

| 文件 | 作用 |
|---|---|
| `app/services/qwen_live_client.py` | 上游协议封装（`session.event` 两层嵌套、`session.item.create` 回传工具结果、墙钟计费） |
| `app/services/realtime_voice_tools.py` | Anthropic `input_schema` → OpenAI `function.parameters`；**展开 `$defs`/`$ref`**（Qwen 收到就整段 `session.update` 失败）；`build_instructions()` 注入日期+成员名单 |
| `app/api/v1/voice_live.py` | `WS /api/v1/ws/voice-live`，双向桥 + Redis 会话限流 + 墙钟硬超时 |
| `web/src/composables/useRealtimeVoice.js` | 采集 / WS / 播放 / 静音尾巴 / 多轮状态机 / 本地兜底 |
| `web/src/components/RealtimeVoicePanel.vue` | 面板 UI（桌面居中弹窗 / 移动端底部抽屉，断点 1023px） |
| `web/public/pcm-worklet.js` | 48k→16k 重采样 + 20ms 帧 |
| `nginx/conf.d/default-http.conf` | `/api/v1/ws/` 段（`Upgrade`/`Connection`、`proxy_read_timeout 86400s`、`proxy_buffering off`） |
| `web/vite.config.js` | dev 代理加 `/api/v1/ws` 且 `ws: true`（**缺了会表现为 onopen 永不触发的静默挂起**） |

**入口**：桌面 `ChatViewSSE.vue` 的 `#chat-voice-trigger`；移动端 `MobileHeader.vue` 的
`#mobile-header-voice`（移动端底部麦克风是「长按录音→ASR」，与全双工对话不是一回事，故不共用按钮）。

**已验证**（2026-11-30）：
- 桌面 / 移动两端点开面板均正常渲染（移动端为底部抽屉，不遮 TabBar）
- 无麦克风权限时显示「没有麦克风权限。请在浏览器地址栏左侧的图标里允许使用麦克风后重试。」（不是裸 `Permission denied`）
- 经 nginx 的 WS 握手返回 **101 Switching Protocols**
- 容器内 `build_qwen_tools()` 返回 **9 个工具**；端到端实测工具调用 `query_meetings` 返回 3050 字符、会话墙钟 43.7s

**仍未做**：`create_task` / `update_task` 两个写工具**未开**（规划里要求"二次确认"，当前没有确认 UI，开了就能被一句话写库）。

#### 已修：听会录音期间的麦克风冲突（2026-11-30，commit `b1e340083`）

录音是模块级单例（类 20.218），**离开会议页仍在跑**。此时打开语音面板会同时
`getUserMedia`，而用户说的话会被一起录进会议转录，面板此前**没有任何检测**。

**处置（主指挥拍板：提示但允许继续）**：
- 用 `recorder.state`（readonly ref）判定，**不能用 `isActive()`** —— 它是普通函数，
  不触发视图更新，用它做 `v-if` 条件永远不会重新求值
- 冲突提示期间**完全不开麦**（实测 `rvp-dot` 保持 `is-idle`、用量 0）
- 点「仍要使用」才真正 `start()`

⚠️ **自查发现的真缺陷**：底部那颗「开始说话」按钮**绕过了冲突提示**直接开麦
（浏览器实测点下去状态直接进 `is-error`，即真的申请了麦克风）。已加 `v-if="!recordingConflict"`
隐藏，并补了回归用例；注入故障（去掉该 `v-if`）时该用例会立刻变红。

**已验证**：7 例单测（含证伪实验）+ 浏览器实测（移动端 390×812，提示框橙色可见、
底部无「开始说话」、点击「仍要使用」后提示消失并正常启动）。

#### ✅ 多轮交互（2026-11-30 改造完成）

**改造前的状态**：一次连接只能问一句。`qwen_live_client.py` 把 `response.done`
映射成 `done` 并 `break`，而前端收到 `done` 就 `finish()` 断连；90s 上限也只够
问一句。核心价值「实时对话」其实没兑现。

**改造后的语义**：

| 概念 | 值 | 说明 |
|---|---|---|
| 一条连接 | 180s 墙钟上限 | 计费保护，到点硬断（`REALTIME_VOICE_MAX_SECONDS`） |
| 一轮对话 | 空闲 30s 结束 | 只收尾本轮，**不断连接**（`REALTIME_VOICE_IDLE_SECONDS`） |
| 轮次结束信号 | `turn_end`（后端→前端） | 上游不发任何结束事件，只能由静默判定产生 |

**🔴 踩到的关键坑：`usage` 是计费心跳，不是对话活动**

实测上游**每 ~5.5 秒**发一次 `session.usage.updated`，即使模型早已说完。
第一版把「任何上游消息」都算作本轮活动 ⇒ `idle_seconds=6` 等 40 秒都等不到
`turn_end`（每次都刷新计时器）。修法：`usage` 单独 `continue`，只有真正的
对话事件（transcript / audio / function_call）才刷新活动时间。

**另一个发现：上游有 180 秒用户空闲超时**
`error: user_idle_timeout — Your session was closed because no user input was
received for 180 seconds.` ⇒ 即使用户一直不说话，连接也会在 180s 被上游关掉。
这与我们自己的墙钟上限是**两个独立约束**，实际可用时长取较小者。
⇒ 2026-11-30 主指挥拍板：把自己的上限从 300s 下调到 **180s**，与上游对齐——
设成 300 也到不了 180s 以上，等于白留一段计费风险。

**端到端验证**（真实上游，`/tmp/e2e_multiturn.py`）：
两轮对话均产出音频（累计 77 帧），且各触发一次 `turn_end`
⇒ 多轮成立。判定边界的两个单元用例（`/tmp/test_turnend.py`）也通过：
- 纯 usage 心跳不会阻止 `turn_end`
- 持续音频期间不会误触发 `turn_end`

**前端**：`turns` ref 保存已完成轮次；`turn_end` 时把当前轮留档并清空，
面板上历史轮次淡化显示、当前轮高亮。播放结束且队列为空时状态自动回到
`listening`（否则会永久卡在 `speaking`，用户不知道还能不能说话）。

#### 🔴 打断能力：上游**没有**取消机制，只能本地丢弃（2026-11-30 实测）

这是本功能最反直觉的一条，**规划文档 §1.2 与官方文档都是错的**（它们描述的是
另一代 `response.*` API）。

**实测证据（三轮探测，脚本在 `scripts/research/qwen_cancel_probe*.py`）**：

| 探测项 | 结果 |
|---|---|
| 14 个取消事件名（`response.cancel` / `session.response.cancel` / `session.interrupt` / `session.output_audio.clear` …） | **全部** `unsupported_event: Invalid client event` |
| `server_vad` 下播报中推用户语音（模拟插话） | 上游**不中止**，继续推满 12+ 帧音频 |
| `turn_detection: {"type":"duplex"}` | `UNSUPPORTED: Frontend provider does not support the requested turn mode` |
| `turn_detection` 加 `interrupt_response` / `allow_interruptions` | `UNSUPPORTED: Unsupported turn detection field` |
| **一轮结束时是否有结束事件** | **没有**。一轮内只有 `input_transcript.delta` / `output_transcript.delta` / `usage.updated` / `output_audio.delta`，**从不发 `response.done`** |

**端到端复核**（`/tmp/e2e_interrupt.py`，直连上游）：收到第 5 帧后"打断"，
**上游仍继续推了 10 帧** ⇒ 本地丢弃不是可选项，是唯一手段。

**⇒ 两个必须处理的后果**：

1. **`qwen_live_client.py` 的 `"response.done": "done"` 是死映射** —— 上游从不发它，
   所以 `events()` 永远不会因它退出。会话实际只由墙钟上限 / 用户停止 / 连接断开 / 上游 180s 空闲超时结束。
   ⚠️ 这也意味着**上游支持多轮**（实测第 2 轮有 44 帧音频），而当前实现并没有利用。
2. **打断后的"解除抑制"不能靠事件，只能靠静默超时** —— 因为没有任何"本轮结束"信号。
   实现用 `RELEASE_SILENCE_MS = 2500`：打断后每收到一帧被丢弃的音频就重置计时器，
   静默 2.5s 后解除，用户下一句话才能正常播报。
   ⚠️ **不解除的后果是整个会话静音**，且表面完全正常（无报错、状态仍是 listening）——
   这是本次最容易写错、也最隐蔽的坑。

**前端实现（`useRealtimeVoice.js`）三件事缺一不可**：
1. `currentSource.stop()` 立刻停掉正在发声的那一段（只清队列的话它会播完）
2. `playGeneration += 1` 让旧播放循环退出
3. `suppressAudio = true` 丢弃后续所有 `output_audio`

**已验证**：6 例单测 + 证伪实验（去掉 `armReleaseTimer` → 2 例立刻变红；
去掉 `currentSource.stop()` → 对应用例变红）。

⚠️ **诚实说明**：`playGeneration` 的两处守卫**目前没有测试覆盖** —— 注入故障后用例
仍全绿，因为 `clearPlayback()` 已清空队列，旧循环在 `while` 条件处就退出了，走不到守卫。
它们防的是「`stop()` 后 `onended` 尚未触发、队列又被新数据填充」这个窄窗口，
属防御性代码而非已验证路径，代码里已就地标注。

#### ⚠️ 待办：路由导入是全局单点（既有架构，非本次引入）

`app/main.py:60` 的 `_import_application_routers()` 是**一个** `from app.api.v1 import (...)`
语句，**没有 try/except**。实测模拟 `voice_live` 依赖损坏：

```
voice_live 导入失败: ImportError
!! 全部 router 导入失败: ImportError SIMULATED FAILURE
```

⇒ **任何一个 router 模块导入失败，全部 52 个业务路由一起挂**，所有 API 返 500，
直到模块被修好。`voice_live` 只是加入这条链，**没有改变这个性质**。

**当前风险评估**：`voice_live` 的依赖面很干净（`qwen_live_client` 只 import 标准库，
无 torch / transformers / modelscope），实际触发概率低。

**主指挥 2026-11-30 决定：记录下来，之后改。** 加固方向 = 把单个 router 导入失败隔离成
「该路由缺失 + 明确报错」，其余路由照常工作。注意这要动 `app/main.py` 的核心加载逻辑，
改动面覆盖全部 52 个 router，需要独立窗口单独验证。

**没有测试守着这条链路**（`grep -rln "_import_application_routers" tests/` 为空），
加固时建议一并补一个「单 router 导入失败不连累其余」的用例。

### Phase 2：语音唤醒 + 会中助手「随叫随到」（5–7 天）—— **本项目主目标**

| 子项 | 说明 |
|---|---|
| 2.1 唤醒词引擎 | sherpa-onnx KWS WASM（38MB 模型 + onnxruntime-web），`web/public/kws/` 静态托管 |
| 2.2 唤醒词生成 | `keywords_raw.txt` 写「小气同学」→ `sherpa-onnx-cli text2token` 生成 `keywords.txt`（需一次性在构建期跑） |
| 2.3 环形缓冲区 | 前端维护 3 秒 PCM 环形缓冲；命中唤醒词时把「唤醒词 + 后续指令」整体送出，不丢首字 |
| 2.4 唤醒确认 | 命中后先播「在的，请说」（约 0.5s），再进入聆听；避免误触发直接执行 |
| 2.5 双链路 | **优先本地链路**（`/ws/voice` 已实现，¥0）；按需切 Qwen Live（¥0.1–0.4/次） |
| 2.6 兜底 | 模型未加载完 / iOS 后台 / 静音环境 → 降级为按住说话按钮 |
| 2.7 本地 VAD 门控 | 复用 `app/voice/segmenter.py:22` `LiveSegmenter`，静音不建会话 |
| 2.8 工具白名单 | `create_task` / `update_task` / `query_tasks` / `query_meetings` / `get_recent_meeting_conclusions` / `search_knowledge` |
| 2.9 会议上下文注入 | 唤起时把「当前会议已转写摘要 + 上次组会结论」塞进 `instructions` |
| 2.10 长任务改造 | 长工具改"先 accepted 后播报" |
| 2.11 声纹门控（可选，后置） | `voiceprint_audio_urls` + 临时签名 URL；**参考音频必须取自人工确认片段**（类 20.241） |

**验收**：2.5 小时组会中**全程不碰鼠标**，说「小气同学，记一下周五前交方案」→ 播报「在的，请说」→ 任务真建出来；误触发 ≤1 次/场；会议录音链路零影响。

**成本**：本地链路 ¥0；切 Qwen Live 则 **¥0.1–0.4/次** × 5 次 = ¥0.5–2/场 ≈ **¥2–9/月**。
**前端体积代价**：首次加载 +50 MB（模型 38MB + wasm ~12MB），之后走浏览器缓存。

**Phase 2 拆成两小步，可独立验收**：
- **2A（2–3 天）**：唤醒词 + 本地免费链路（`/ws/voice`）。做完即可"全程免操作"，音质是 Edge-TTS 机械音但能用。
- **2B（3–4 天）**：切 Qwen Live 链路，拿到自然人声 + 可打断 + 工具调用。

### Phase 3：会议实时字幕（可选，2–3 天，需 Phase 0.4 通过）

| 子项 | 说明 |
|---|---|
| 3.1 后端 `/ws/meetings/{id}/live-caption` | 复用 Phase 1 代理，只取 transcript |
| 3.2 摘要重注入 | 音频上下文只保留 **300 秒**；每 5 分钟把已确认内容压成摘要，经 `session.update` 的 `instructions` 重注入（不必重建连接） |
| 3.3 前端接回 `LIVE_CAPTION_ENABLED` | 把 `AudioRecorder.vue:83` 改回 true，但换数据源 |
| 3.4 计费保护 | 超 N 分钟自动断流 + 页面提示 |
| 3.5 与正式转写隔离 | 明确不写库、不进 transcript（保持现有 `live-transcribe` 语义） |

**验收**：2.5 小时会议字幕连续、无 5s 断裂、跨分段无重复；断流后录音不受影响；正式纪要不受影响。

**成本**：¥30/场 ≈ **¥129/月**。⚠️ 若 Phase 0.4 质量不占优则**直接砍掉**。

**验收**：会议中说"记一下周五前交方案" → 任务真的建出来；说"刚才说到哪" → 能答出当前议题。

### Phase 4：可选增强（不排期）

- 语音情绪驱动 UI（检测到犹豫时给提示）
- 会议结束语音播报纪要摘要
- 移动端锁屏后的语音助手（受浏览器后台限制，需实测）

---

## 七、风险清单

| 风险 | 影响 | 缓解 |
|---|---|---|
| **协议代次不明** | 全链路重写 | Phase 0.1 先探测，不通就不动工 |
| **成本**（2.5h 全时连流 ¥30/场 ≈ ¥129/月） | 预算（可接受，非主要障碍） | 单会话硬上限 + 静音断流 + 前端提示 |
| **RPM 60 限制** | 并发上限 ≈ 60 会话/分钟 | 项目是课题组规模，够用；但要监控 |
| **Agent 无插话通道** | 形态 3 的长任务体验 | 前台模型本身就是插话通道；长任务改异步播报 |
| **唤醒词误触发** | 会议里频繁撞词导致乱响应 | 4 音节唤醒词「小气同学」+ 命中后先播「在的，请说」二次确认 |
| **唤醒瞬间丢首字** | 「小气同学，记一下…」的唤醒词部分丢失 | 前端 3 秒环形缓冲区，命中时缓冲 + 实时流一起送 |
| **前端 +50MB 首次加载** | 进会议页变慢 | `<link rel="prefetch">` 登录后预取；加载完成前降级为按住说话 |
| **iOS 后台唤醒失效** | 切后台 WebAudio 被冻结 | 明确告知；会议期间页面本就前台 |
| **浏览器自动播放策略** | 首次无声 | 唤醒确认音需在用户手势后（"开始听会"点击）才可播 |
| **移动端后台断流** | iOS 切后台必断 | 明确告知"切后台会中断"，不做假承诺 |
| **公网签名 URL 泄露声纹样本** | 隐私 | Phase 3 才用，且短期有效 |
| **改动碰坏现有录音链路** | 生产事故 | Phase 1/2 全部新增文件，**不改** `useGlobalRecorder` / `useChunkedRecorder` / `useRecordingHeartbeat` |

---

## 八、明确不做的事

1. **不用它替换会议正式转写**（`MEETING_ASR_BACKEND` 保持 `minimax`）。
2. **不用它替换声纹链路**（`voiceprint_voting` 不动）。
3. **不让它全时监听多人会议并自动回应**。
4. **不改 `post_meeting_tasks.py` 的任何阶段**。
5. **不在 Phase 1 之前动 `LIVE_CAPTION_ENABLED`**。

---

## 九、需要主指挥拍板的五个决策

| # | 决策 | 选项 |
|---|---|---|
| 1 | 唤醒后走哪条链路 | **A. 先本地免费链路**（`/ws/voice` 已实现，¥0，Edge-TTS 机械音）**B. 直接上 Qwen Live**（¥2–9/月，自然人声+可打断）**C. 先 A 后 B**（推荐：唤醒基础设施共用，验证体验后再升级） |
| 2 | 唤醒词 | 建议「**小气同学**」（4 音节，误触发率低一个量级，与历史规划 `phase8-voice-assistant.md:15` 一致） |
| 3 | 是否接受前端 +50MB | 模型 38MB + wasm ~12MB，首次加载；缓存后无感 |
| 4 | 会议实时字幕要不要做 | A. 做全时连流（¥30/场 ≈ ¥129/月）B. **不做**（推荐）C. 用本地 8006 Streaming-7B（免费但占 16GB 显存） |
| 5 | 是否允许语音触发写操作 | 建议只允许 `create_task` / `update_task` 两个写工具，其余只读 |

---

## 十、参考

- 模型页：`https://platform.qianwenai.com/docs/models/qwen-audio-3-1-live`
- Realtime API 概述：`https://platform.qianwenai.com/docs/api-reference/realtime-api/overview`
- WebSocket 接入：`https://platform.qianwenai.com/docs/api-reference/qwen-audio-realtime/websocket-access`
- 客户端事件：`https://platform.qianwenai.com/docs/api-reference/qwen-audio-realtime/client-events`
- Qwen Audio Agent（开源前端参考）：`https://qwenaudio.github.io/qwen-audio-agent/`
