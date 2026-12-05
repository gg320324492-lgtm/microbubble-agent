# 2026-11-11 模型更新调研

> 范围：本仓当前实际加载/调用的模型，以及公开可获取的新版本或同代替代品。
> 结论只基于公开模型卡/官方博客 + 本仓已有的内部评测；**本轮不改任何生产配置**。
> 社区数字与本地会议数据不是同一测试集，不能直接横向当成“更好”。

## 一句话结论

**没有需要立即替换的模型。**
真正值得做 PoC 的只有两件事：① 流式 1.5B 是否能显著降显存且保住质量；② VibeVoice-ASR-HF 8B 是否值得为它升级独立环境的 transformers。其余（声纹、Embedding、Reranker）现有模型仍是同代最优或已被本仓实测否掉，不建议为了“版本新”而换。

## 现役模型清单

| 模型 | 当前版本/位置 | 用途 | 本地实测/约束 |
|---|---|---|---|
| **VibeVoice-ASR 7B（批处理）** | `data/vibevoice-test/models-vv`，17 GB；官方仓库 commit `1541f59`（2026-09-03）；venv `transformers 4.57.6` | 会议主转写，8005 子进程 | 20 min 会议 131 段无幻觉；RTF 0.53–0.97；关键词召回 15/16 |
| **VibeVoice-ASR 7B（流式）** | `data/vibevoice-test/streaming-model`，17 GB；8006 | 实时流式转写 | 当前 `loaded=false`，主转写仍走 8005 |
| **SenseVoiceSmall** | ModelScope `iic/SenseVoiceSmall`，234M | ASR 回退，8003 | 约 1.1 GB 峰值；空闲 600 s 卸载 |
| **ERes2Net** | ModelScope `iic/speech_eres2net_sv_zh-cn_16k-common`，192 维 | 声纹嵌入/说话人识别 | 本仓已跑过 Phase 1 模型替换实验 |
| **Qwen3-Embedding-0.6B** | `Qwen/Qwen3-Embedding-0.6B`，1024 维 | 知识/会议 chunk 向量 | 已用于当前 RAG 索引 |
| **bge-reranker-v2-m3** | `BAAI/bge-reranker-v2-m3`，约 0.6B | RAG 重排 | 按需加载，不参与 ASR |
| **MiniMax-M3.1-Flash** | 云端 `openai_compat` | 标题/摘要/要点/决议 | 不占本地显存 |

## 1. VibeVoice ASR

### 官方现在的版本

- **VibeVoice-ASR-HF**：官方 Hugging Face 模型卡标 8B、BF16，支持 50+ 语言、代码切换、64K token、最长 60 分钟单次转写，输出 `Start / End / Speaker / Content`；官方卡给出的平均 WER **7.77%**、RTFx **51.80**，并明确要求 `transformers>=5.3.0`。
- **VibeVoice-ASR-Streaming-1.5B**：官方卡描述为流式“谁说了什么”，10 语言（中英日韩法德意葡俄西），MIT；但卡片的参数字段写的是 **3B params**，与模型名 1.5B 不一致，且没有给数值 benchmark 或 VRAM 数据。
- 现役本地 7B 是 2026-09-03 的官方仓库版本；HF 卡没有给出“与本地 7B 同测试集”的对比，因此**不能直接说 8B 一定比现役 7B 更准**。

### 判断

- **批处理 7B 暂不替换**。现役版本在真实组会上已经“无幻觉 + 关键词召回 15/16”，而 HF 卡的 7.77% 是公开英文/多语平均 WER，不是中文会议 CER；没有同口径证据。
- **VibeVoice-ASR-HF 值得独立 PoC，但不适合直接升级现役 venv**：它要求 `transformers>=5.3.0`，而 VibeVoice Python 环境是 4.57.6；升级会影响 VibeVoice 自定义模型加载，必须在独立 venv 做 A/B，不能动生产 8005。
- **流式 1.5B 是唯一可能明显降显存的方向**：如果 8006 流式服务确实会常驻 7B，换 1.5B 可能把那份显存砍到很小；但官方没有给出质量数字，必须先拿 3 场真实会议做 CER/说话人归属/显存三项 A/B，不能直接上线。
- 8B 的 60 分钟单次、50+ 语言是真实能力提升；但本仓会议通常 25–40 分钟，现有 7B 已能单次覆盖，收益主要是“更稳的长会议/多语言”，不是当前痛点。

## 2. SenseVoice / 回退 ASR

- 现役 **SenseVoiceSmall 234M**：公开中文 benchmark CER 约 **7.81%**，GPU RTFx 约 169.6×，CPU 也有 17.2×。
- **Fun-ASR-Nano 800M**（2025-12）：中文 CER 约 **8.06%–8.30%**（不同测试集），速度约 340×；但没有原生字符级时间戳，也没有内置说话人 diarization，需要 VAD + CAM++ + 标点另行组合。
- **Qwen3-ASR 1.7B**（2026-01）：中文方言覆盖更广（22 种），但公开资料没有与本仓会议场景的直接对比，且同样不解决“说话人归属”这一主问题。
- **判断：保留 SenseVoiceSmall 作为回退**。它更小、更快、已有 1.1 GB 峰值实测；Fun-ASR-Nano 的 CER 并没有明显优于它，且会引入额外的 VAD/声纹编排。只有出现“回退路径 CER 明显不够”时再考虑 Qwen3-ASR/Fun-ASR-Nano PoC。

## 3. 声纹 ERes2Net

- 现役：`iic/speech_eres2net_sv_zh-cn_16k-common`，192 维。
- 官方 **ERes2NetV2** 在公开数据上更好：VoxCeleb1-O EER **0.61%**（base 0.84%），短时长 2s/3s 也明显更好。
- **但本仓已经实测否掉 V2**：跨场 EER 在自有 8 场会议数据上反而上升 **1.7–2.4 个百分点**，净增益为负；项目结论是“社区模型排序不能外推到我们的短插话/会议数据”。
- **判断：不换。** 当前瓶颈不是模型代际，而是短插话型成员 embedding 不可分；换 V2 只会重演一次负收益。ERes2Net-large 也没有本仓实测，不值得为微小公开指标去动生产声纹库。

## 4. Embedding

- 现役 **Qwen3-Embedding-0.6B**（2025-06 发布，1024 维，32K context，Matryoshka）。
- 同系列 **4B / 8B** 确实更强：官方 8B 的 MTEB multilingual 达 **70.58**；但维度更高、显存更大，且更换后必须重建全部 `knowledge` / `knowledge_chunks` / `meeting_chunks` 向量与索引。
- 目前没有 Qwen3-Embedding 的更新一代 successor；0.6B 仍是“性价比 + 中文 + 1024 维”最平衡的选择。
- **判断：保留 0.6B。** 只有当 RAG 检索评测显示“召回不足”时，才用 4B 做 A/B；不能只因为 8B 分数更高就迁移。

## 5. Reranker

- 现役 **bge-reranker-v2-m3** 仍是 BAAI 当前生产级轻量多语 reranker，Apache-2.0。
- 官方 Qwen3 博客的 CMTEB-R：Qwen3-Reranker-0.6B **71.31**，bge-reranker-v2-m3 **72.16** —— **中文上 BGE 还略高**；Qwen3-Reranker-4B 才到 **75.94**，但 4B 显存明显更贵。
- **bge-reranker-v2.5-gemma2-lightweight**（9B，Gemma license）：BEIR 63.67 vs BGE 55.36、MIRACL 77.1 vs 74.4，效果更强但 9B + Gemma 许可，不适合和 VibeVoice 争 32 GB 卡。
- **判断：保留 bge-reranker-v2-m3。** 若确实要提升中文重排，优先 PoC `gte-multilingual-reranker-base`（0.3B，CMTEB-R 74.08，官方 Qwen 对比表）或 Qwen3-Reranker-4B；不要直接上 9B。

## 6. MiniMax-M3.1-Flash

- 官方 2026-10-19 发布并已 GA；1M context、200+ TPS、agentic 场景强化；官方页面没有给出比 M3.1 Flash 更新的模型（只说后续会有更强的 Pro）。
- 现役配置就是它，**无需升级**；M2.5/M2.7 已在 2026-11-18 停用，当前没有回退到旧模型的理由。

## 推荐优先级

| 优先级 | 动作 | 理由 | 成本 |
|---|---|---|---|
| **P1** | 流式 **VibeVoice-ASR-Streaming-1.5B** 在 8006 做 3 场会议 A/B：CER、说话人归属、峰值显存 | 唯一可能大幅降显存的方向；公开无质量数字，必须实测 | 低，单 venv + 独立端口 |
| **P2** | **VibeVoice-ASR-HF 8B** 在独立 venv 做离线 A/B：中文 CER、RTF、显存；不改生产 8005 | 50+ 语言/60 min 单次是真实升级，但需 transformers>=5.3，现役 venv 4.57.6 | 中，独立环境 + 下载 8B |
| **P3** | RAG 重排 A/B：`gte-multilingual-reranker-base` 0.3B 或 Qwen3-Reranker-4B | 中文 CMTEB-R 有提升空间，且不影响 ASR | 低-中 |
| **不做** | 换 ERes2NetV2、换 Qwen3-Embedding-4B/8B、换 SenseVoice 回退 | 本仓实测否掉/收益不足/需全量重建 | 高，收益不确定 |

## 来源

- VibeVoice-ASR-HF 官方模型卡：https://huggingface.co/microsoft/VibeVoice-ASR-HF
- VibeVoice-ASR-Streaming-1.5B 官方模型卡：https://huggingface.co/microsoft/VibeVoice-ASR-Streaming-1.5B
- VibeVoice 官方仓库：https://github.com/microsoft/VibeVoice
- Fun-ASR-Nano 选型/发布：https://www.funasr.com/blog/which-funasr-model.html 、https://github.com/QwenAudio/Fun-ASR/releases
- Qwen3 Embedding/Reranker 官方博客：https://qwenlm.github.io/blog/qwen3-embedding/
- bge-reranker-v2.5-gemma2-lightweight 模型卡：https://huggingface.co/BAAI/bge-reranker-v2.5-gemma2-lightweight
- MiniMax M3.1 Flash 官方博客：https://www.minimax.io/blog/minimax-m31f
- 本仓 VibeVoice 评测：`docs/vibevoice-evaluation-2026-09-07.md`
- 本仓声纹 Phase 1 结论：`docs/voiceprint-upgrade-2026-10-31.md`（ERes2NetV2 在本仓数据上全面略差）
