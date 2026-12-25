from pydantic_settings import BaseSettings
from pydantic import validator
import os


class Settings(BaseSettings):
    """应用配置"""

    # 基础配置
    APP_NAME: str = "MicroBubble Agent"
    APP_VERSION: str = "1.0.0"
    APP_ENV: str = "development"
    APP_DEBUG: bool = True
    SECRET_KEY: str = ""

    # W87-B-1: Sentry 错误监控，默认关闭；仅显式注入 DSN 才上报
    SENTRY_DSN: str | None = None

    # 数据库
    DATABASE_URL: str = "postgresql://postgres:password@localhost:5432/microbubble"

    # Redis
    REDIS_URL: str = "redis://localhost:6379/0"

    # MinIO
    MINIO_ENDPOINT: str = "localhost:9000"
    MINIO_ACCESS_KEY: str = "minioadmin"
    MINIO_SECRET_KEY: str = "minioadmin"
    MINIO_BUCKET: str = "microbubble"
    MINIO_SECURE: bool = False
    # 2026-06-19 Phase 7 修复：公网可访问的 MinIO URL（bucket 已是 public-read）
    # 不设置时回退到 presigned URL（仅 docker 内网可达，浏览器无法解析）
    # 格式: https://agent.mnb-lab.cn/minio
    MINIO_PUBLIC_URL: str = "https://agent.mnb-lab.cn/minio"

    # 站点域名（用于构造头像等公网可访问的 URL）
    SITE_DOMAIN: str = "agent.mnb-lab.cn"

    # Claude API
    CLAUDE_API_KEY: str = ""
    CLAUDE_BASE_URL: str = ""
    CLAUDE_MODEL: str = ""  # 留空则使用各模块默认模型

    # MiMo API (OpenAI 兼容)
    MIMO_API_KEY: str = ""
    MIMO_BASE_URL: str = "https://api.xiaomimimo.com/v1"
    MIMO_MODEL: str = "mimo-v2.5"

    # 2026-07-02 openai_compat backend dispatch
    # LLM_BACKEND: "anthropic" (默认) / "openai_compat" (mimo /v1, 抗 429) / "ollama" (本地)
    LLM_BACKEND: str = "anthropic"
    # 2026-09-21: qwen3.8 默认思考路径会间歇性空响应/超长烧写 (零字回答实锤),
    # ollama 后端经 extra_body 传 think=False 直接出正文; 深度思考需求可置 false
    OLLAMA_DISABLE_THINKING: bool = True
    # openai_compat 端点 (mimo /v1, 抗 anthropic 协议 429 限流)
    LLM_OPENAI_COMPAT_BASE_URL: str = ""
    LLM_OPENAI_COMPAT_API_KEY: str = ""
    LLM_OPENAI_COMPAT_MODEL: str = "mimo-v2.5"
    # 2026-12-25: OpenAI 兼容端点的 reasoning_effort 档位（"minimal"/"low"/"medium"/"high" 或空）。
    # 默认 "" = 完全不传，保持原有行为。若端点不支持该档位（如 MiniMax 官方拒绝 "none"
    # 返回 400 code 2013），LLMClient 会自动剥掉该参数重试一次，不会导致请求失败。
    LLM_OPENAI_COMPAT_REASONING_EFFORT: str = ""
    # 会议分析分块专用的 reasoning_effort（空 = 沿用全局 LLM_OPENAI_COMPAT_REASONING_EFFORT）
    MEETING_ANALYSIS_REASONING_EFFORT: str = ""
    # ollama 本地 (deprecated, 留给未来 RTX 5090 sm_120 兼容)
    OLLAMA_BASE_URL: str = "http://localhost:11434/v1"
    OLLAMA_MODEL: str = "qwen3-embedding-0.6b"
    # 2026-07-03 P0-3: openai_compat (mimo) 429 fallback 用的 ollama 模型.
    # 默认复用 OLLAMA_MODEL (qwen3:8b), 未来可改 qwen3:14b 等更稳 fallback.
    OLLAMA_FALLBACK_MODEL: str = ""
    # 2026-09-18 冷启动事故防御 (驱动更新后 WSL2 未重启 → 容器 CUDA 静默回退 CPU,
    # 17GB 模型纯 CPU 加载 3.5min+ → SSE 被中间层掐断 ERR_CONNECTION_CLOSED):
    # ollama 流式 create() 在模型可用前不发响应头, 阻塞时长即"模型不可用"信号.
    # 首 token 看门狗秒数: create() 超过该秒数视为冷加载卡死/模型不可用.
    OLLAMA_FIRST_TOKEN_TIMEOUT: int = 60
    # 首 token 超时后降级云端 (mimo openai_compat) 重试; False 时超时直接抛错.
    OLLAMA_CLOUD_FALLBACK: bool = True
    # 2026-09-28: ollama 0.33.3 /v1 对 extra_body.think=false 间歇性失效
    # (会议 254 润色批实测: 英文 reasoning 7.5k-13k token 烧穿 600s 超时, JSON 永不返回).
    # complete() 的 ollama 无工具调用改走原生 /api/chat (think 一等参数) 失败回退 /v1;
    # 置 False 可关掉原生通道回到纯 /v1 行为.
    OLLAMA_NATIVE_COMPLETE: bool = True

    # Vision MCP 配置（保留开关，未来切本地 vision 模型时启用）
    VISION_USE_MCP: bool = False
    VISION_MCP_TRANSPORT: str = "stdio"  # stdio 或 http
    VISION_MCP_SERVER_CMD: str = "python -m mcp_server.server"
    VISION_MCP_BASE_URL: str = "http://vision-mcp:8001"
    VISION_MODEL: str = "mimo-v2.5"  # 视觉服务仍使用多模态模型

    # 多模态知识库 OCR（Phase 7）
    # 后端选择：llm_vision（默认，走 vision_service）/ tesseract（本地备选，需 pytesseract + apt-get install tesseract-ocr）
    MULTIMODAL_OCR_BACKEND: str = "llm_vision"
    # 单文档最大提取图片数（避免 LLM OCR 成本爆炸）
    MULTIMODAL_MAX_IMAGES_PER_DOC: int = 20
    # 单张图片最大像素（超过等比缩小，避免 vision API 报错）
    MULTIMODAL_MAX_IMAGE_PIXELS: int = 1568 * 1568  # ~2.5MP，Anthropic 建议 < 1568×1568
    # 多图并发数（受 vision API rate limit 限制）
    MULTIMODAL_OCR_CONCURRENCY: int = 4
    # 跳过 OCR 的最小图片尺寸（像素，< 该值视为装饰/图标）
    MULTIMODAL_MIN_IMAGE_PIXELS: int = 100 * 100  # 10k 像素 ≈ 316×316
    # 公式/表格识别 prompt 超时（秒）
    MULTIMODAL_OCR_TIMEOUT_SEC: int = 60

    # (2026-09 企业微信下线: WECHAT_* 7 项配置已删, 见 git 历史 / wechat 包删除 commit)
    # (2026-12-11 腾讯会议模块下线: TENCENT_MEETING_* 3 项配置已删, 凭据一直是占位符从未启用)

    # Whisper (2026-06-30 ASR 迁移: 已退役)。⚠️ 三项配置当前**零消费者** ——
    #   生产路由 (post_meeting_tasks.py:180-186) 只走 GPU 7B / SenseVoice，从不走 Whisper；
    #   whisper 服务段在 docker-compose.yml 已注释，容器不存在。
    #   "保留作紧急回滚"是**有意决策**，但回滚**不是改这几个值就能生效**，需人工启用：
    #     1. 取消 docker-compose.yml 的 whisper 服务段注释并 `docker compose up -d whisper`
    #        (需 8 GB 显存；该段用 WHISPER_MODEL_SIZE/WHISPER_DEVICE 作 env 默认值)
    #     2. 恢复 app/voice/asr.py 的 Whisper 调用路径 (当前单 SenseVoice 后端, 无 fallback)
    #   详见 docker-compose.yml 该段注释 + plan woolly-pondering-muffin.md
    WHISPER_MODEL_SIZE: str = "large-v3"
    WHISPER_DEVICE: str = "cuda"
    WHISPER_SERVICE_URL: str = "http://whisper:8002"

    # 2026-06-30 ASR 迁移: SenseVoice-Small (新默认 ASR 后端)
    # 实测: 1.1 GB peak VRAM (vs Whisper 8 GB), RTF 0.001 (1000× real-time)
    # 详见 docs/asr-benchmark-2026-06-30.md
    SENSEVOICE_MODEL: str = "iic/SenseVoiceSmall"
    SENSEVOICE_DEVICE: str = "cuda"
    SENSEVOICE_SERVICE_URL: str = "http://sensevoice:8003"
    # ASR 后端路由 (2026-06-30 迁移: sensevoice 新默认 / whisper 旧回滚)。
    # ⚠️ 当前**零消费者** —— 生产路由 (post_meeting_tasks.py:180-186) 由 GPU_ASR_ENABLED +
    #   GPU_ASR_MIN_SEC/GPU_ASR_MAX_SEC 决定走 7B 还是 SenseVoice，**从不读本键、也不走 Whisper**；
    #   app/voice/asr.py 已是单 SenseVoice 后端 (无 fallback)。保留仅为回滚语义说明。
    ASR_DEFAULT_BACKEND: str = "sensevoice"

    # 2026-09-07 GPU 会议 ASR (VibeVoice-ASR-7B, host 守护服务按需占显存)
    # 详见 docs/vibevoice-evaluation-2026-09-07.md §5
    # 会议转写路由: 长度 >= GPU_ASR_MIN_SEC 且 host 守护服务健康 → 7B (Who/When/What + 热词)
    # 服务不可用/失败自动回退 SenseVoice 逐段链路
    GPU_ASR_ENABLED: bool = True
    GPU_ASR_URL: str = "http://host.docker.internal:8005"
    # 2026-09-16 实测：分块长度直接决定段落粒度（600s 音频）
    #   chunk_sec=900 → 16 段（≈37.5s/段，模型把多轮对话合并成长段）
    #   chunk_sec=300 → 53 段（≈11s/段，粒度细 3.3 倍）
    # 分块长度由 **host 侧** GPU_ASR_CHUNK_SEC 环境变量控制（daemon 在宿主跑，
    # 读不到容器 config），默认 300。
    # 2026-09-16 实测副产物（值得留意，影响 7B 是否值得走）：
    #   600s 真实会议音频走 7B 只产出 **16 个段落**（≈37.5s/段），
    #   而 SenseVoice 逐段链路在同一场 96 分钟会议上产出 **1891 段**。
    #   7B 会把连续语音合并成长段，段落粒度差 → 前端逐段浏览/发言人归属都更粗。
    #   因此 7B 的收益主要在"整段 Who/When/What + 热词"，不在粒度；
    #   若要启用长会议 7B，建议先把 chunk_sec 调小并实测段落粒度与说话人归属质量。
    GPU_ASR_MIN_SEC: int = 180     # 低于此时长直接走 SenseVoice (7B 加载无优势)
    GPU_ASR_TIMEOUT: int = 3600    # 单作业硬上限（含模型加载）。原 7200 太长：卡住的作业独占 GPU 2 小时
    # 2026-09-15 P0（会议 250 重跑事故）: 7B 链路的两道保险
    # 事故: 96 分 27 秒的会议走 7B，跑到 7200s 硬超时才被杀 —— 2 小时 GPU 白占，
    # 客户端全程无进展信号，最终仍回退 SenseVoice。
    #
    # 2026-09-16 两轮实测校准（scripts/measure_gpu_asr_rtf.py / --dump-raw）：
    # 【第一轮】600s 音频、chunk_sec=900：RTF=0.605，VRAM 21GB（与文档 0.53~0.97 吻合）
    #   → 但 96 分钟会议生产上跑满 7200s 仍未完成，RTF 对不上 → 继续深挖。
    # 【第二轮】--dump-raw 抓到原始解码文本，发现**模型输出完 JSON 后不发 EOS，
    #   一路吐逗号直到 max_new_tokens 用尽**（gen_tokens≈8558，末尾数千 token 全是
    #   逗号）→ 生成时间被 max_new_tokens 主导，RTF 虚高，这就是 7200s 超时的真凶。
    #   修复（StoppingCriteria 截断退化尾巴 + max_new 收紧）后复测：
    #   chunk_sec=300：gen_tokens 4609/5092，**RTF 0.33**，600s 只需 197s 推理，
    #   段落 53 段（≈11s/段，粒度细 3.3 倍）且与修复前完全一致（质量无损）。
    #
    # 【闸门推算】worker 预算 = JOB_TIMEOUT - 120 = 3480s；按实测 0.33 并按
    # "GPU 被其它进程（如 ollama）占用时退化 2 倍"计 0.66 → 3480/0.66 ≈ 5272s。
    # 取 **5400s（90 分钟）**，覆盖绝大多数会议；运行时另有 worker `--max-seconds`
    # 按已完成分块外推、超预算提前中止作为第二道保险。
    GPU_ASR_MAX_SEC: int = 5400
    GPU_ASR_STALL_SEC: int = 900

    # 2026-11-17: 会议转写后端选择 (评测 CER: MiniMax asr-1.0 0.089 vs SenseVoice 0.156)。
    # minimax = 云端 asr-1.0 优先 (GPU 7B 之后、SenseVoice 之前), 失败自动回退;
    # 本地 VibeVoice-7B / SenseVoice 保留为替补。取值: minimax | sensevoice
    MEETING_ASR_BACKEND: str = "minimax"

    # 2026-11-17: MiniMax ASR kill switch（运维/演练用）。
    # false ⇒ _get_api_key() 返回空 ⇒ transcribe 抛错 ⇒ 自动回退 VibeVoice-7B，
    # 用于验证回退链路或临时停用云端（无需改代码/删 key）。
    MINIMAX_ASR_ENABLED: bool = True

    # 2026-11-17: Embedding 后端选择 (评测: embo-01 与 Qwen3 检索 top-1 5/5 一致)。
    # minimax = 云端 embo-01 (1536 维) 优先, 失败自动回退本地 Qwen3 (1024 维, 替补)。
    # ⚠️ 维度不同: 切换后必须全量重建存量向量 (knowledge_chunks / knowledge.embedding 等)。
    EMBEDDING_BACKEND: str = "minimax"

    # 2026-09-08 Streaming-7B 实时 ASR (host 常驻 8006, RTF~0.1, 2.9s 增量块)
    # 注意: 常驻 ~16GB 显存; 与 meeting_worker 并发时后者 OOM 会自动回退 SenseVoice
    GPU_STREAMING_ASR_ENABLED: bool = True
    GPU_STREAMING_ASR_URL: str = "http://host.docker.internal:8006"

    # ===== 2026-11-30 Qwen-Audio-3.1-Live 实时语音对话 =====
    # 实测协议细节见 docs/research/2026-11-30-qwen-audio-live-integration-plan.md §1.3
    # ⚠️ 计费按**连接墙钟时间**（实测：零音频挂 15s 也扣 15s）⇒ 单会话硬超时是必需的保护。
    REALTIME_VOICE_ENABLED: bool = True
    REALTIME_VOICE_URL: str = (
        "wss://maas.qianwenaiapi.com/api-ws/v1/realtime?model=qwen-audio-3.1-live"
    )
    # ⚠️ 与 URL 里的 model **不是同一个名字**，写错报 unknown frontend model
    REALTIME_VOICE_SESSION_MODEL: str = "qwen-audio-3.1-realtime-flash"
    # API Key 只在 .env（**未入库**）里配，代码与本文件不落任何密钥。
    # ⚠️ 换机 / 重建 .env 时必须手动同步这一行，否则语音功能静默不可用。
    REALTIME_VOICE_API_KEY: str = ""
    # 单条连接的墙钟上限（秒）。按墙钟计费，到点必须强制断开。
    # 2026-11-30 多轮改造：一次连接内可连续多轮对话。
    # 300s → 180s（主指挥定）：上游自己就有 180s 用户空闲超时
    # （`error: user_idle_timeout`），设成 300 也到不了，等于白留一段计费风险；
    # 取 180 与上游对齐，成本上限明确。
    # ⚠️ 计费按墙钟，这个值直接决定单次会话的成本上限。
    REALTIME_VOICE_MAX_SECONDS: int = 180
    # 轮次空闲上限（秒）：这么久没有任何上游事件 ⇒ 判定本轮结束（连接保持）。
    # ⚠️ 上游不发任何「本轮结束」事件，只能靠静默判定。
    REALTIME_VOICE_IDLE_SECONDS: int = 30
    # 单用户每 5 分钟最多建连次数（防刷）
    REALTIME_VOICE_MAX_SESSIONS_PER_5MIN: int = 10
    # 允许语音调用的工具白名单（逗号分隔）。空 = 全部禁用工具调用。
    REALTIME_VOICE_TOOLS: str = (
        "query_tasks,query_all_member_tasks,get_task_stats,"
        "query_meetings,get_recent_meeting_conclusions,get_meeting_detail,"
        "search_knowledge,query_members,get_member_profile"
    )

    # 2026-10-30 声纹 margin 判据 (CLAUDE.md 类 20.243)
    #
    # 【问题】生产判据是「离**最近**的 anchor < MATCH_THRESHOLD(0.65) 就认」,
    #   **完全不看第二名离得多近** ⇒ 模型在 top1/top2 几乎打平的段上其实"知道分不出来",
    #   却被"必须给个名字"逼着硬猜。
    # 【实测 1: 段级】用 8 场 2200 段人耳真值台账模拟各条识别路径:
    #   enrolled 池 + 0.7 (vote_with_quality_gates 主路径): 错名率 30.0% → 11.6%
    #   enrolled 池 + 0.65 (identify_speaker / _by_embedding): 27.5% → 11.5%
    #   anchor   池 + 0.65 (identify_speaker_anchored):          29.4% → 16.5%
    # 【实测 2: 端到端, 直接调生产函数 vote_with_quality_gates】(理想聚类=按台账真值分组,
    #   **44 组 / 2224 段**, 2026-10-30 深夜复测; 台账已含 262 的 8 个块) —— **聚类级**才是
    #   纪要真正采用的粒度:
    #     margin 0.00 → 命名正确 9 / 命名错误 2 / 无名 33   | 段级命名 58.9%, **错名段 4.4%**
    #     margin 0.03 → 命名正确 8 / 命名错误 1 / 无名 35   | 段级命名 52.7%, 错名段 2.3%
    #     margin 0.05 → 命名正确 8 / 命名错误 1 / 无名 35   | 段级命名 52.7%, 错名段 2.3%
    #     margin 0.08 → 同 0.05 (完全一致)
    #     margin 0.10 → 同 0.05 (完全一致)
    #     margin 0.15 → 命名正确 7 / 命名错误 0 / 无名 37   | 段级命名 49.6%, 错名段 0.0%
    #   ⇒ **0.03–0.10 在理想聚类下结果完全一致** ⇒ 差异只在**真实流水线的 k-means 聚类**上显现。
    # 【⭐ 关键机制(2026-10-30 深夜查明)】margin 的弃权是**段级不投票**, 而最终标签按**簇**给
    #   ⇒ margin 过大 ⇒ 某些簇的 votes_ratio 跌破 0.30 / min_votes ⇒ **整簇几百段一起变成
    #   「发言人?」** ⇒ 这才是"存量会议 30–63% 未识别"的来源, **不是逐段均匀弃权**。
    #   实测存量会议(段长仅 1.5–3 秒, 短段最近与次近天然拉近, 类 20.245):
    #     会议 256: margin 0.10 → 未识别 **63.3%**(质量 pass→fail) / 0.05 → **9.7%** / 0.00 → 7.9%
    #     会议 250: 1.8%→30.0% / 243: 15%→96% / 255: 9.2%→12.3% / 262: 仅 9.8%
    #   ⇒ 且 **0.10 / 0.05 / 0.00 三档下台账真值分完全一样**(256 都是 719/722)
    #   ⇒ 在**已有人工台账+裁决表**的会议上 margin 的边际收益 = 0(真值已由裁决表保住),
    #     **代价全是弃权** ⇒ margin 的价值只在**没有台账的新会议**上。
    # 【取值】**0.05**(2026-10-30 深夜主指挥拍板, 自 0.10 下调) —— 理由:
    #   ① 命名准确率与 0.10 **完全相同**(错名段 2.3%), 0.00 虽多 6 个百分点命名率
    #      但**错名段翻倍**(2.3%→4.4%) ⇒ 不要为了"有名字"而猜错;
    #   ② 0.05 消掉了真实流水线下**整簇弃权**的副作用(256 未识别 63.3%→9.7%);
    #   ③ 0.15 起正确命名腰斩 ⇒ 过度。
    #   **设为 0 即完全关闭** margin 判据(回到 2026-10-30 之前的行为), 可随时灰度回退。
    # ⚠️ 只作用于「给名字」的三条路径: vote_with_quality_gates(会议流水线主路径) /
    #   identify_speaker_anchored(流水线逐段) / identify_speaker + _by_embedding(API 与
    #   聚类代表兜底)。三者的候选池各不相同 ⇒ 上面每一栏都是**各自实测**的, 未外推。
    VOICEPRINT_MIN_MARGIN: float = 0.05

    # 2026-10-31 [Phase 1f] 会议说话人**簇级命名**的人工裁决开关 (默认关)
    # 背景: Phase 1f 实测「自动聚类 + 人工给簇命名」形态下, 命名是瓶颈
    #   (簇纯度 0.85 但簇命名正确率仅 0.64, 且「簇名错 ⇒ 整簇皆错」)。
    #   人工起完名后必须**固化进裁决表**, 否则重跑流水线会冲掉 (类 20.244 同型风险)。
    # 实现: app/services/cluster_naming_service.py + **独立表**
    #   `meeting_cluster_adjudications` (迁移 148 建, 外键由 149 补) —— 粒度=**簇**,
    #   不与段级表混。
    #   簇的身份靠 `member_spans` (簇内各段时间区间) 表达 ⇒ 重跑聚类后簇号会变,
    #   但只要区间集合不变 (member_fingerprint 相同), 旧裁决仍可用。
    #   冲突消解: **段级优先** (段级=定点证据, 簇级=整簇推广; 类 20.244)。
    #   「重跑时优先应用」在 post_meeting_tasks.py 的两处赋值点接入。
    # ⚠️ 默认 false ⇒ 生产行为零变化; 开启后才允许写入簇级命名裁决。
    CLUSTER_NAMING_ENABLED: bool = False

    # Claude 生成参数
    CLAUDE_MAX_TOKENS: int = 8192
    # 2026-11-04 B 档: 送进模型的历史按 **token 预算**裁剪, 不再按条数。
    # 预算 60000 的依据 (实测标定, 见 app/agent/context_budget.py):
    #   MiniMax /v1 中文 ≈ 0.47 token/字符 (按 0.6 保守估算), 单轮实测 7034 token,
    #   多轮工具调用实测最高 72847 token —— 60k 约为当前单轮的 8.5 倍,
    #   同时只占模型 1M 窗口的 6% (留出余量给成本与中段注意力衰减)。
    # 设 0 或负数 = 关闭裁剪 (退回不限制行为, 仅保留存储上限)。
    SESSION_CONTEXT_TOKEN_BUDGET: int = 60000
    # 会话历史在 Redis 的存储上限 (条数)。B 档把「存」和「送」解耦:
    # 存 200 条保住长会话完整性, 送时再按 token 预算裁 —— 旧实现存 30 条就等于
    # 永久丢掉更早的轮次, 即使预算允许也找不回来。
    SESSION_STORE_MAX_MESSAGES: int = 200
    SESSION_WINDOW_SIZE: int = 30  # 遗留: 仅历史语义保留, 实际截断改用上面两个键

    # 2026-11-04 [C 档] 对话长期记忆 —— 被上面 token 预算裁掉的轮次向量化存档、按需召回
    # 默认 **关闭**: 这是一条增益链路, 先灰度验证再放量。打开后
    #   写: 每次裁剪把溢出区间里的 user 原话 embedding 后写 memories(memory_type='episode')
    #       (后台任务 + 独立 session, 不在对话主路径; embedding 冷启动实测 20-36s)
    #   读: 每次构造 system 时按语义召回 top-K, 注入「长期记忆」section
    #       (prompts.py:381 的反幻觉纪律要求模型把它当参考、必须用工具重新验证)
    # 只存 user 轮 —— 把模型输出回灌成记忆 = 固化幻觉 (memory #30 的教训)。
    CONVERSATION_MEMORY_ENABLED: bool = False
    # 2026-11-04 灰度: 按 user_id 白名单生效 (逗号分隔, 例 "3,58")。
    #   非空 ⇒ 只有名单内用户启用 (白名单优先于总开关, 便于"总开关还关着就先灰度");
    #   为空 ⇒ 退回全局总开关的语义 (默认关; 将来全量只需把总开关置 true)。
    # ⚠️ 故意用 **str 不是 List[int]**: BaseSettings 从 .env 解析复杂类型时,
    # 格式写错会静默拿到默认值 (类 20.220), 灰度名单配错了却毫无信号;
    # 字符串由 is_conversation_memory_enabled() 显式解析并记日志, 坏值看得见。
    # 判据**只有一处**: app/services/conversation_memory_service.py 的
    # is_conversation_memory_enabled(user_id), 读/写两条门禁都调它 (类 20.250 ①)。
    CONVERSATION_MEMORY_ALLOWED_USERS: str = ""
    CONVERSATION_MEMORY_TOP_K: int = 4
    # 单用户 episode 记忆条数上限; 超出把最旧的置 is_active=False (**停用不删**)。
    # 该表在库里没有任何索引 (类 20.256), 召回是全表精扫 —— 千行量级完全够,
    # 上限是防"跑了一年没人管"导致召回延迟线性劣化。
    CONVERSATION_MEMORY_MAX_PER_USER: int = 1000

    # 2026-08-03 [W100 +31] qa-bench v3.1 D1: LLM 测评温度配置 (plan §D1)
    # LLM 测评稳定性: temperature=0.0 (Anthropic deterministic mode) + 3 轮取众数 fallback.
    # 默认 0.0 用于 qa-bench/测评场景; 默认流式聊天维持 0.3 (不在 settings 层覆盖, 走 app/core/llm.py 默认).
    # 详见 C:\Users\pc\.claude\plans\qa-bench-v3.1-decisions.md §D1
    LLM_TEMPERATURE: float = 0.0
    # qa-bench 场景专用温度 (派工 v6 §段 5 反馈 #6 — 专用配置, 不硬编码到 body)
    LLM_TEMPERATURE_QA_BENCH: float = 0.0
    # 3 轮取众数 fallback rounds (qa-bench runner.py --rounds 参数 default)
    LLM_QA_BENCH_ROUNDS: int = 3

    # 任务垃圾桶：软删除任务保留多少天后自动永久删除
    # 2026-06-03：硬编码 3 改为可配置，运维/测试时可临时缩短（如 0 立即清空）
    TRASH_RETENTION_DAYS: int = 3

    # 2026-06-30 #043 Phase 7：聊天会话软删除保留天数（与 task 垃圾桶对齐 30 天可配）
    # 软删除 30 天后 Celery beat 物理清除 chat_sessions/messages/shares（CASCADE）
    # 运维/测试时可临时缩短（如 0 立即清空）— 与 TRASH_RETENTION_DAYS 范式一致
    CHAT_HISTORY_RETENTION_DAYS: int = 30

    # 2026-07-23: pending knowledge 后台处理轮询间隔（Celery beat，可由 env 覆盖）
    KB_POLLING_INTERVAL_SEC: int = 300

    # 2026-07-30 W86 mini-13 C: KB 自动入库总开关 (env 覆盖, 默认关闭)
    # 开启后 save_to_kb.py 才会真正写入, 否则只跑 dry-run 收集统计。
    # ⚠️ 真实消费方是 tests/qa-bench/save_to_kb.py:75, 它读的是 **进程环境变量**
    #   (os.environ.get("AUTO_KB_INTAKE_ENABLED")), **不是本 settings 字段** —— 本字段
    #   仅用于加载验证 (tests/test_w86_mini_13_c_kb_summary_e2e.py)。
    #   (原注释引用的 auto_intake_celery_task 全仓不存在; 实际 Celery task 是
    #    app.services.qa_bench_tasks.auto_intake_rollback_task, 与本开关无关。)
    # 灰度发布期间维持 false, 验证完成再切 true。
    AUTO_KB_INTAKE_ENABLED: str = "false"

    # 2026-07-30 W86 mini-13 C: KB 灰度百分比 (env 覆盖, 默认 100 全量)
    # 写入 data/auto_intake_summary.json 的 gray_flag_enabled 字段, 同时回填
    # /knowledge/auto-intake-summary 接口 gray_scale_enabled 字段。
    # 可选值: 0 / 5 / 25 / 50 / 100
    KB_GRAY_SCALE_PERCENT: int = 100

    # 2026-09 单一团队空间 (网盘真共享化): 网盘工作区锚点成员 ID
    # 删除成员 (DELETE /members/{id}?reassign_drive=true 或 scripts/reassign_member_rows.py)
    # 时, folders/knowledge 等归属行统一转给该成员。默认 1 (导师主账号)。
    DRIVE_WORKSPACE_ANCHOR_ID: int = 1

    # 2026-09-05 网盘文件默认入库 RAG: 上传/版本更新后自动触发 drive → kb
    # 完整管线 (分级提取 + embedding + RAG 检索)。False 可整体停用 (应急开关)。
    DRIVE_AUTO_INGEST_KB: bool = True

    # 2026-07-16 +060: 录音 User-Agent 截断长度 (默认 500 字符)
    # 超过此长度的 UA 在 start-recording 时截断后再落库, 防止恶意/异常长 UA
    # 把 meetings.user_agent VARCHAR(500) 列撑爆或拖慢 index 查询。
    # 配套: alembic 060_meeting_user_agent.py + app/api/v1/meeting_recording.py:36
    MEETING_USER_AGENT_MAX_LEN: int = 500

    # 2026-07-16 +060: 孤儿会议清理阈值 (默认 30 分钟, 旧版硬编码 60min 太长)
    # 录音超过此分钟数仍未 stop 的会议, Celery beat 自动标 error。
    # 2026-09-15 P0 补充: 该阈值现在**必须配合录音心跳**才能真正清理
    # (见 app/services/recording_heartbeat.py) —— 心跳仍在的会议会被跳过,
    # 否则任何超过 30 分钟的会议都会被误杀 (09-14 会议 250 事故根因之一)。
    ORPHAN_MEETING_TIMEOUT_MINUTES: int = 30

    # 2026-09-15 P0 (听会 09-14 事故): 一次性上传的体积上限 (默认 600MB)
    # 超过此值直接返回 413 + 明确中文文案, 而不是让 nginx 提前 RST 掉连接、
    # 前端只看到 "Network Error"。前端在超限时会自动改走分片上传
    # (PUT /audio-chunk 切片 + POST /merge-chunks?mode=raw)。
    # 注意与 nginx 的 client_max_body_size 保持一致的量级 (云端已放宽到 1024m)。
    MAX_ONESHOT_UPLOAD_BYTES: int = 600 * 1024 * 1024

    # 2026-06-19：开始听会 → 不再自动从会议决策/action items 创建任务
    # 关闭后 _auto_create_task_from_meeting 不再被调用，user 需手动建任务
    # 设 True 可恢复旧行为（不推荐，决策不一定都该是任务）
    ENABLE_AUTO_TASK_FROM_MEETING: bool = False

    # 数据库连接池
    DB_POOL_SIZE: int = 20

    # 2026-08-17 #Step14: session summary 写路径 (Plan v1 P2)
    # assistant message 完成后异步 LLM 压缩, 写 chat_messages.summary + key_topics
    # 默认 False (P2 启用时主拍决策), True 后跑 chat_stream 每个 assistant message 触发
    SUMMARY_LLM_ENABLED: bool = os.getenv("SUMMARY_LLM_ENABLED", "0").lower() in ("1", "true", "yes")
    DB_MAX_OVERFLOW: int = 10

    # JWT 令牌有效期
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 1440  # 24小时
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7

    # Redis 会话 TTL（秒）
    SESSION_TTL: int = 172800  # 48小时

    # 文件上传大小限制（MB）
    MAX_UPLOAD_SIZE_MB: int = 50

    # ── 网盘 / 外部收件的大文件上限（2026-11-09 10GB 视频收件立项）──────────
    # 网盘单文件硬天花板。原先在 drive_service / generic_chunked_upload_service /
    # drive_chunked_upload_service **三处各硬编码 2 GiB**，10GB 文件必被 413 拒；
    # 现统一由此处驱动（三处常量都改为由它派生）。
    # 2026-11-10 主指挥拍板: 单文件上限 20 GiB → 30 GiB。
    # ⚠️ 这只是技术天花板，**不是配额**：普通成员仍受 drive_quota_bytes（默认 10 GiB）
    #    约束；外部收件的总量闸已按主指挥要求取消（见 FILE_REQUEST_MAX_TOTAL_MB）。
    DRIVE_MAX_FILE_SIZE_MB: int = 30720  # 30 GiB
    # ⚠️ 已知遗留：drive 侧三条上传通路在**合并阶段仍把整文件读进内存**
    #    （drive_chunked_upload_service 的 source.read() / generic 的 len(data) 校验），
    #    而 app 容器 mem_limit=8g ⇒ 网盘常规分片上传目前实际到不了 30GiB。
    #    新的外部收件通路改用 MinIO 服务端 compose_object 规避（见下）；drive 侧
    #    改造是另一件事，本次未动（改了会动到既有 sha256 校验语义与 12 处测试）。
    # 分片合并阈值：超过此大小走 MinIO 服务端拼接，不进 Python 内存。
    DRIVE_COMPOSE_THRESHOLD_MB: int = 256
    # 流式校验（compose 后回读算整文件 SHA256）的分块大小。
    DRIVE_HASH_CHUNK_MB: int = 8

    # ── 外部人员匿名分片上传（FileRequest「文件请求」通路）────────────────
    # 严格档默认值（2026-11-09 主指挥拍板；2026-11-10 主指挥改单文件上限 30GB、
    # 取消单链接总量上限）。创建请求时可逐项覆盖，未给则用这些。
    # 单文件上限（MB）—— 与 DRIVE_MAX_FILE_SIZE_MB 同档。
    FILE_REQUEST_MAX_SINGLE_MB: int = 30720  # 30 GiB
    # 累计总量上限（MB）：0 = **不限**（2026-11-10 主指挥拍板）。
    # ⚠️ 这是有意放开，不是疏漏：匿名 token 外泄时磁盘风险由「单文件上限 × 次数上限」
    #    （FILE_REQUEST_MAX_SUBMISSIONS，默认 5）兜底，而非按链接总量封顶。
    #    create_request 里 `max_total_mb <= 0` 一律落成 None（无限）。
    FILE_REQUEST_MAX_TOTAL_MB: int = 0
    # 最多提交几个文件。
    FILE_REQUEST_MAX_SUBMISSIONS: int = 5
    # 链接默认有效期（小时）—— 比原先的天粒度更细，一次收片 3 天足够。
    FILE_REQUEST_LINK_TTL_HOURS: int = 72
    # 传够次数后自动关闭链接（严格档 = True）。
    FILE_REQUEST_AUTO_CLOSE_ON_LIMIT: bool = True
    # 匿名分片大小上限（MB）。⚠️ 必须远小于云端 nginx client_max_body_size（1024m），
    # 否则分片本身被 413 拒 —— 这正是"走分片就不用改 nginx"的前提。
    FILE_REQUEST_MAX_CHUNK_MB: int = 32
    # 匿名分片会话 TTL（小时）。10GB 按实测入口 7-8MB/s ≈ 22-25 分钟，24h 余量充足。
    FILE_REQUEST_UPLOAD_TTL_HOURS: int = 24
    # 默认扩展名白名单（视频）。留空 = 不限（不推荐）。
    FILE_REQUEST_VIDEO_EXTS: str = "mp4,mov,m4v,avi,mkv,webm"
    # 匿名提交是否计入创建者的 drive 配额。
    # ⚠️ False 是**有意的**：外部灌进来的收件不该吃掉团队成员的个人配额，
    #    磁盘风险改由 FILE_REQUEST_MAX_TOTAL_MB 这个请求级总量闸兜住。
    #    （顺带说明：原先 FileRequest 单请求通路会走 create_file，而 create_file
    #     不查配额 —— 那是"绕过"，此处把它变成"明确豁免 + 另有总量闸"。）
    FILE_REQUEST_COUNTS_TOWARD_QUOTA: bool = False

    # W72 B-3 trash 收口: 与聊天历史/通知一致统一 30 天保留，UI 展示剩余天数。
    DRIVE_RETENTION_DAYS: int = 30

    # 2026-07-02 v2 PR6 通知清理: file_mentions 保留天数 (与 chat_history 30 天对齐)
    # 已读/未读通知保留 N 天后 Celery beat 物理删除 file_mentions (一刀切)
    # 运维/测试时可临时缩短 (如 0 立即清空) — 与 TRASH_RETENTION_DAYS 范式一致
    MENTION_RETENTION_DAYS: int = 30

    # 2026-07-02 v2 PR6-P10: Celery cleanup task 物理删除前是否自动 JSON 备份 (默认开启)
    # 关闭后会跳过 SELECT + JSON 写盘, 直接 DELETE (节省 SELECT 成本, 但失去回滚能力)
    # 事故教训 (PR6-P9 误删 31 条 file_mentions): 默认开避免人为 retention_days=0 误删时无回滚
    BACKUP_BEFORE_DELETE_ENABLED: bool = True

    # 2026-07-02 v2 PR6-P10: cleanup 备份文件名前缀 (与 /tmp 路径拼接)
    CLEANUP_BACKUP_PREFIX: str = "celery_cleanup"

    # 2026-07-02 v2 PR6-P11: Celery task retention 二次确认延迟秒数
    # 任务参数 retention_days != settings 默认值时, 守卫 sleep N 秒后继续执行
    # 0.5s 给人手按 Ctrl+C 的窗口 (Celery 启动是 subprocess, 杀 task 可能来不及)
    # 0 = 关闭延迟 (紧急场景: 真要快速跑非默认值), 默认 0.5s
    # 事故教训 (PR6-P9 误传 retention_days=0 删 31 条): 二级防线
    RETENTION_OVERRIDE_CONFIRM_DELAY_SEC: float = 0.5

    # 2026-07-02 v2 PR6-P12: 守卫模式开关化 — CRITICAL 任务走严格版 (or_skip)
    # 逗号分隔的 task 名单, 这些任务 retention_days != default 时**直接拒绝执行**
    # (而非延迟 + warn), caller 收到 {status: skipped} 不继续 cleanup.
    # 用法: CLEANUP_CRITICAL_GUARDED_TASKS="app.services.X.tasks.critical_task"
    # 默认空 = 所有任务走 confirm_retention_param 友好版 (延迟 + warn + proceed)
    # 何时把 task 加入: 严禁 retention 漂移 + 必须人审才放行的"破坏性极高"任务
    # 例: 误删会触发 P0 事故的清理 / 跨表 CASCADE 删 / 涉及备份不可恢复的数据
    # 加入流程: 先用 task_name 试跑一次 (走 or_skip 验证拒绝逻辑) → 改 commit 时同步 README
    # 事故教训 (PR6-P9): 关键任务应进 CRITICAL 名单, 即便 0.5s 延迟也避免不了 docker exec 后台跑完
    CLEANUP_CRITICAL_GUARDED_TASKS: str = ""

    # 2026-07-02 v2 PR6-P12+: 守卫交互式 prompt (stdin y/n 确认)
    # 默认 False: 保持 PR6-P11 友好版"延迟 + warn + 无条件放行"行为, 向后兼容
    # 启用后: 友好版 (friendly) 在检测到非默认 retention 时, 不再 time.sleep, 而是向 stdin
    # 输出 [y/N] prompt, 等用户输入 y/n. 收到 n / timeout / EOF → proceed=False (与 or_skip 等价)
    # 收到 y → 立即放行 (跳过 0.5s 延迟, 用户已显式确认)
    # **容器后台跑自动 fallback**: sys.stdin.isatty() == False → 走旧的 time.sleep 路径
    # (e.g. Celery beat .delay() / docker exec -d 都不会卡 stdin 等待输入)
    # 何时启用: 运维手动触发 (docker compose run celery-worker python -c "...") 时
    GUARD_INTERACTIVE_PROMPT_ENABLED: bool = False
    GUARD_INTERACTIVE_PROMPT_TIMEOUT_SEC: float = 30.0  # 30s 默认, 过期自动拒绝 (防无限阻塞)

    # CORS 允许的源（逗号分隔，空则使用默认值）
    CORS_ORIGINS: str = ""

    # 服务器
    HOST: str = "0.0.0.0"
    PORT: int = 8000

    # 会议 AI 润色
    ENABLE_AI_POLISH: bool = True
    POLISH_CACHE_TTL_SECONDS: int = 86400  # 24h
    POLISH_LOCK_TTL_SECONDS: int = 120  # 2min

    # 2026-06-02 三级润色流水线（实时 / 聚批 / 全文）已全部删除：
    #   L2 攒批（30s/5 段/30 字）与 L3 全文润色均于 2026-07-12 随孤儿 service 删除。
    #   现役只有整场会议分批润色，预算见下方 POLISH_LLM_BATCH_*（用它，不是本文任何项）。

    # 2026-09-15 P0（会议 250 润色 0 变化事故）: 整场会议润色的**单批**预算。
    # 事故: 1904 段一次性发一个 prompt → 63,545 tokens，而 ollama num_ctx 只有
    # 16,386（服务端 `truncating input prompt limit=16386 prompt=63545`），
    # 截断后又撞客户端 10 分钟超时 → 整场降级为原文 → polish_real_change_ratio=0.0。
    # 3000 字 ≈ 2.5~3k tokens，给输出留足空间，单批稳定落在上下文内。
    POLISH_LLM_BATCH_MAX_CHARS: int = 3000
    POLISH_LLM_BATCH_MAX_SEGMENTS: int = 120

    # 2026-10-09 主指挥决策: AI 润色默认关闭。
    # 实测依据: 会议 255 (3331 段) 切 68 批耗时 ~50-60min, 而产物 100% 被
    # "差异超过 10% 回退原文" 的兜底丢弃 (polish_real_change_ratio=0.0);
    # 换 MiniMax 后还频发"段数不匹配"。净收益为负, 故默认关闭。
    # 需要恢复时: .env 里设 MEETING_AI_POLISH_ENABLED=true
    #
    # 注意与上面 ENABLE_AI_POLISH 的区别: 那个开关是 service 层的**兜底闸**
    # (polish_segments_with_cache 缓存未命中时逐批短路), 不会跳过批次循环、
    # 也不会把 ai_polish 阶段记成 skipped; 本开关在**流水线层**提前返回。
    # 两者可并存 (都默认 True/False 各自独立), 恢复润色只需开本开关。
    MEETING_AI_POLISH_ENABLED: bool = False

    TRANSCRIPT_BUFFER_MAX_ENTRIES: int = 200  # Redis LIST 限长（test_maxlen_200 契约）

    # ========================================================================
    # 2026-06-14 方案 C：Agent 单阶段流式渐进综合架构（plan: eager-juggling-dewdrop.md）
    # ========================================================================
    # 模型配置（按职责分配）
    AGENT_COMPRESSOR_MODEL: str = "claude-haiku-4-5-20251001"  # 工具结果压缩（量大但浅）
    AGENT_INTENT_MODEL: str = "claude-haiku-4-5-20251001"  # 意图分类（闭集 6 选 1）
    AGENT_REFLECTION_MODEL: str = "claude-sonnet-4-6"  # 自评（accuracy critical）
    # 2026-08-16: 切回 qwen2.5vl:7b — gemma3:12b 误识别中文为日文, qwen2.5-vl 中文 OCR 表现更好
    AGENT_SYNTHESIS_MODEL: str = "mimo-v2.5"  # 综合主模型 (默认)
    # 流程控制
    AGENT_MAX_TOOL_ROUNDS: int = 5  # agentic loop 最多轮数
    # 2026-11-04: fast 模式对「需要真实数据」的意图放行有限轮工具循环。
    #
    # 旧行为: resolve_thinking_config("fast") 把 max_tool_rounds 设成 0 ⇒
    #   agentic_loop.run() 里 min() 一钳, **整段 Phase 1 工具循环都不跑**,
    #   所有意图(不只是 930 行注释里那四类)都只能凭对话历史答 ⇒
    #   「谁负责 X / 帮我查 Y」这类问题在 fast 下会编或说"暂未找到"。
    #   ⚠️ 930 行的白名单是 **Phase 0 强制预派工具** 的, 不是工具循环开关
    #   (skip_plan_step=True 时它根本不执行) —— 别改错地方。
    #
    # 只对**只读**的 DATA_QUERY / RECOMMEND_PERSON / SEARCH_INFO 放行;
    # EXECUTE_ACTION (写操作) 刻意不放 —— fast 原本从没有写库能力, 放行等于
    # 悄悄新增一条写路径, 超出「让答案有数据」的范围。
    # CASUAL_CHAT / FOLLOW_UP / EXPLAIN_CONCEPT / TEAM_OVERVIEW 仍保持 0 轮
    # ⇒ 保住当年「闲聊不误调工具」的保护。
    # 设 0 = 完全回到旧行为 (灰度回退开关, 不用改代码)。
    AGENT_FAST_TOOL_ROUNDS_FOR_DATA_INTENTS: int = 2
    AGENT_MAX_SYNTHESIS_TOKENS: int = 4000  # 综合阶段 max_tokens
    AGENT_COMPRESSION_THRESHOLD: int = 5  # 工具结果超过 N 条触发 Haiku 压缩
    AGENT_REFLECTION_THRESHOLD: int = 7  # 自评 < 阈值触发 retry
    AGENT_MAX_REFLECTION_RETRIES: int = 1  # 防爆炸：最多 retry 1 次
    AGENT_RESULT_CACHE_TTL_SEC: int = 300  # 同问题 5min 复用 final synthesis
    # 历史（2026-06-29 已删除）: AGENT_REFLECTION_ENABLED / AGENT_COMPRESSION_ENABLED /
    #   AGENT_NEW_ARCHITECTURE_ENABLED — 30 天回滚承诺提前 15 天收官, 真回滚路径: git revert
    AGENT_INTENT_AWARE_PROMPTS: bool = True  # #001b: 根据意图分类附加回复指南（闲聊/数据/深度 三类分支）
    AGENT_PRIMITIVE_RECOGNITION: bool = True  # #083: 在深度场景附加 5 大原意识别 section（任务/会议/知识/公式/假设）
    AGENT_CROSS_DOMAIN_SYNTHESIS: bool = True  # #086: 在 explain_concept 场景附加跨域综合规则 section (≥3 域 4 工具硬下限)
    AGENT_PLAN_STEP_ENABLED: bool = True           # #041: Phase 0 强制 plan_step 总开关 (Haiku suggested_tools → agentic_loop 主动 dispatch)
    AGENT_PLAN_STEP_MAX: int = 5                   # #041: Phase 0 最多 dispatch 几个 tool (建议 1-3 避免过度调度)
    AGENT_PLAN_STEP_MIN_CONFIDENCE: float = 0.5    # #041: intent confidence < 此值不挂计划 (避免 hallucinated tools)
    AGENT_CROSS_DOMAIN_FANOUT_ENABLED: bool = True  # #042: explain_concept 时代码层强制补齐 4 域工具 (不依赖 LLM 自觉, 与 #086 prompt 软规则协同)

    # ========================================================================
    # 2026-07-13 #P1: 三态推理模式 (fast / balanced / deep)
    # - fast: 本地 Qwen3-8B + 小 budget + 跳过完整 agent 流程 (闲聊 / 简单查找)
    # - balanced: 本地 Qwen3-8B + 默认 budget + 完整 agent 流程
    # - deep: 本地 Qwen3-8B + 大 budget + 启用 thinking (W-N 2026-08-14 统一 qwen, 替代 deepseek-r1:7b)
    # - 用户切换通过前端 useUiStore.thinkingMode (localStorage 'mnb:ui:thinkingMode') → SSE body thinking_mode
    # - balanced = 当前默认行为逐字段对齐, 零行为差异作为迁移期兜底
    # ========================================================================
    AGENT_THINKING_MODE_DEFAULT: str = "balanced"  # 'fast' | 'balanced' | 'deep', 全局默认
    # 2026-08-16: 全部模式统一用多模态 gemma3:12b (用户上传图片时 AI 能直接看到)
    AGENT_THINKING_MODE_FAST_MODEL: str = "qwen2.5vl:7b"  # fast 模式 Ollama model tag
    AGENT_THINKING_MODE_FAST_MAX_TOKENS: int = 3000  # fast synthesis max_tokens
    AGENT_THINKING_MODE_FAST_MAX_TOOL_TOKENS: int = 500  # fast Phase 1 tool loop max_tokens
    AGENT_THINKING_MODE_BALANCED_MODEL: str = "qwen2.5vl:7b"  # balanced 模式 Ollama model tag (与 fast 同模型, 不同 config)
    AGENT_THINKING_MODE_BALANCED_MAX_TOKENS: int = 6000  # balanced synthesis max_tokens (与 AGENT_MAX_SYNTHESIS_TOKENS=4000 略大)
    AGENT_THINKING_MODE_DEEP_MODEL: str = "qwen2.5vl:7b"  # deep 模式 Ollama model tag (统一多模态)
    AGENT_THINKING_MODE_DEEP_MAX_TOKENS: int = 12000  # deep synthesis max_tokens (留足完整 thinking + 长答案)
    AGENT_THINKING_MODE_DEEP_MAX_TOOL_TOKENS: int = 1500  # deep Phase 1 tool loop max_tokens (允许更复杂工具调用)
    AGENT_THINKING_MODE_DEEP_RATE_LIMIT_PER_HOUR: int = 30  # deep 模式单用户每小时限次 (防 Qwen3 8B 满载)

    # ========================================================================
    # 2026-07-28 W78 第 1 批 B-2: 商业化真支付生产 key 启用 (类 20.13 主拍决策落地)
    # - BILLING_LIVE_ENABLED 默认 false, 必须主拍单独拍板才能设 true (派工 v6 段 5 反馈 #6)
    # - 真生产 key 完整注入后才启用对应 *_real 网关; 缺失则优雅降级 mock
    # - 模板见 .env.production.example (W77 B-3 创建 + W78 B-2 主拍决策落地)
    # ========================================================================
    BILLING_LIVE_ENABLED: bool = False  # 真生产支付总开关, 默认 false (主拍未启用)
    # Stripe 真生产 (sk_live_ 前缀, 主拍决策后由 secrets manager 注入)
    STRIPE_LIVE_SECRET_KEY: str = ""
    STRIPE_LIVE_PUBLISHABLE_KEY: str = ""
    # Alipay RSA2 真生产 (主拍决策后由 secrets manager 注入)
    ALIPAY_LIVE_APP_ID: str = ""
    ALIPAY_LIVE_PRIVATE_KEY: str = ""  # PEM 格式 RSA2 私钥
    ALIPAY_LIVE_PUBLIC_KEY: str = ""   # 支付宝公钥 (回调验签用)
    # WeChat Pay V3 真生产 (主拍决策后由 secrets manager 注入)
    WECHAT_PAY_LIVE_APP_ID: str = ""
    WECHAT_PAY_LIVE_MCH_ID: str = ""
    WECHAT_PAY_LIVE_API_V3_KEY: str = ""
    WECHAT_PAY_LIVE_PRIVATE_KEY: str = ""    # 商户 RSA 私钥 (V3 签名)
    WECHAT_PAY_LIVE_PLATFORM_CERT: str = ""  # 微信支付平台证书 (V3 回调验签)

    class Config:
        env_file = ".env"
        env_file_encoding = "utf-8"
        extra = "ignore"

    # 2026-08-14 类 20.155: SECRET_KEY 防御性校验
    # 启动时拒绝弱 key (production hard fail, dev warn) + 长度 < 32 warn
    @validator("SECRET_KEY")
    def _validate_secret_key(cls, v: str) -> str:
        weak = {"", "change-this-to-a-random-string", "secret", "your-secret-key"}
        if v in weak:
            if os.getenv("APP_ENV") == "production":
                raise ValueError(
                    "SECRET_KEY 未设置或使用不安全默认值, production 必须配置. "
                    "生成: `openssl rand -hex 32`"
                )
            import warnings as _w
            _w.warn(
                "SECRET_KEY 是弱默认值; production 部署前必须轮换 (类 20.155)"
            )
        if v and len(v) < 32:
            import warnings as _w
            _w.warn(
                f"SECRET_KEY length {len(v)} < 32 chars; HS256 推荐 ≥64 chars (类 20.155)"
            )
        return v


settings = Settings()
