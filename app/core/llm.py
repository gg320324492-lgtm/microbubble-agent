"""LLM 客户端 — fallback 链 + LRU 缓存 + 统一接口

设计目标：
- LLMClient 单例管理所有 LLM 调用
- 失败自动 fallback（CLAUDE_MODEL -> CLAUDE_FALLBACK_MODEL）
- 简单 LRU 缓存（避免重复提问）
- 统一 complete() / stream() 接口

保持向后兼容：
- get_anthropic_client() / get_default_model() / parse_llm_json() / extract_text_from_response()
  保留为旧 API，新代码用 LLMClient
"""

import asyncio
import hashlib
import json
import logging
import re
import time
from collections import OrderedDict
from threading import Lock

# 2026-09-21: LLM 流式 chunk 级活跃时间戳 (含 reasoning chunk) — 供断线续答
# 看门狗区分"模型持续思考中"与"真停滞": reasoning chunk 不产生业务事件,
# 但它是活跃产出, 不能算停滞
LAST_STREAM_CHUNK_MONOTONIC: float = 0.0


def llm_stream_activity_seconds_ago() -> float:
    """距最近一次收到 LLM 流式 chunk 的秒数 (无任何 chunk 记录时返回大数)"""
    if LAST_STREAM_CHUNK_MONOTONIC <= 0.0:
        return 1e9
    return max(0.0, time.monotonic() - LAST_STREAM_CHUNK_MONOTONIC)


def apply_ollama_no_think(params: dict) -> dict:
    """2026-09-21: qwen3.8 on ollama 0.33 /v1 默认思考路径会间歇性把整轮生成
    耗在 reasoning 且 content 为空 (零字回答 / 7min 挂起 / runner 楔死三连实锤,
    /no_think 文本软开关在 /v1 无效)。think=False 实测 0.99s 直接出正文。
    仅 ollama 后端注入 (openai SDK 经 extra_body 透传为顶层字段);
    深度思考需求可置 OLLAMA_DISABLE_THINKING=false 关闭。"""
    try:
        if (
            getattr(settings, "OLLAMA_DISABLE_THINKING", True)
            and getattr(settings, "LLM_BACKEND", "") == "ollama"
        ):
            extra = params.setdefault("extra_body", {})
            if isinstance(extra, dict):
                extra.setdefault("think", False)
    except Exception:
        pass
    return params
from typing import Any, AsyncIterator, Optional

import anthropic
import httpx
import logging

logger = logging.getLogger("microbubble.llm")

# 2026-07-02 openai_compat backend dispatch
try:
    from openai import AsyncOpenAI, RateLimitError
    HAS_OPENAI = True
    HAS_OPENAI_RATE_LIMIT = True
except ImportError:
    HAS_OPENAI = False
    HAS_OPENAI_RATE_LIMIT = False
    RateLimitError = None  # type: ignore  # 仅 fallback 用, HAS_OPENAI=False 时不 import
    logger.warning("openai 包未安装, openai_compat backend 不可用")

from app.config import settings
from app.core.tool_call_converter import (
    anthropic_to_openai_tools,
    anthropic_messages_to_openai,
    openai_response_to_anthropic_message,
    OpenAIToolCallAccumulator,
    openai_streaming_delta_to_anthropic_events,
)


# ============================================================================
# 流式 shim — 把 OpenAI 异步流包装成 Anthropic MessageStream 接口
# ============================================================================

class _OAIEventShim:
    """把 dict (tool_call_converter 返回的 Anthropic event 形状) 转成对象属性访问.

    agentic_loop 调用方式: event.type / event.delta.type / event.delta.text /
    event.content_block.type / event.content_block.id / event.content_block.name
    """

    def __init__(self, d: dict):
        # 嵌套 dict / list 递归转换
        for k, v in d.items():
            if isinstance(v, dict):
                setattr(self, k, _OAIEventShim(v))
            elif isinstance(v, list):
                setattr(self, k, [
                    _OAIEventShim(x) if isinstance(x, dict) else x
                    for x in v
                ])
            else:
                setattr(self, k, v)


class _OAIStreamShim:
    """Anthropic MessageStream 接口 shim — 用于 openai_compat / ollama.

    用法:
        async for stream in llm.stream(...):
            async with stream as s:
                async for event in s:
                    if event.type == "content_block_delta" ...

    内部: 调用 openai_client.chat.completions.create(stream=True),
    每个 chunk 转成 1+ 个 Anthropic-style event (经 openai_streaming_delta_to_anthropic_events),
    按顺序 yield 出去.

    边界处理:
    - 多个 events 来自同一 chunk: 首个 event 立即 yield, 其余 buffer 下次 __anext__ 返回
    - 空 chunk (没产生 event): 最多跳过 1000 个连续空 chunk 后退出
      (qwen3 thinking 模型 reasoning 阶段可能持续 200+ chunks 不出 content, 10 不够)
    - Pydantic v2 ChatCompletionChunk: 自动 .model_dump() 转 dict
    - reasoning chars 累积到 tool_acc.reasoning_chars 供 caller debug
    """

    def __init__(self, oai_stream_coro, tool_acc):
        self._oai_coro = oai_stream_coro
        self._tool_acc = tool_acc
        self._oai_iter = None
        self._buffered = []
        self._entered = False

    async def __aenter__(self):
        self._entered = True
        # 触发 openai stream 创建 (返回 AsyncStream[ChatCompletionChunk])
        self._oai_iter = await self._oai_coro
        return self

    async def __aexit__(self, *args):
        # openai AsyncStream 不需要显式 close, async for 结束自动清理
        return None

    def __aiter__(self):
        return self

    async def __anext__(self):
        global LAST_STREAM_CHUNK_MONOTONIC
        if not self._entered:
            raise RuntimeError("必须 'async with stream as s:' 后再迭代")
        # 优先返回 buffer 里的 events
        if self._buffered:
            return _OAIEventShim(self._buffered.pop(0))
        # 拉下一个非空 chunk
        # qwen3 thinking 阶段可能持续 200+ chunks 不出 content, 1000 足够
        for _ in range(1000):
            try:
                chunk = await self._oai_iter.__anext__()
            except StopAsyncIteration:
                raise StopAsyncIteration
            # 2026-09-21: 每个 chunk 都记活跃 (reasoning chunk 不产生业务 event)
            LAST_STREAM_CHUNK_MONOTONIC = time.monotonic()
            chunk_dict = self._chunk_to_dict(chunk)
            # 2026-11-04 A 档: 带 usage 的最后一个 chunk（choices 为空）会被下面
            # "无 event 就继续取下一个" 的分支跳过 ⇒ 必须在这里摘出来上报，
            # 否则流式主答案的 token 永远进不了 trace（真实对话 input_tokens 为
            # NULL 的根因就是这条）。
            if chunk_dict.get("usage"):
                self._capture_usage(chunk_dict["usage"])
            events = openai_streaming_delta_to_anthropic_events(
                chunk_dict, "", self._tool_acc
            )
            if events:
                # 第一个 event 立即返, 后续 buffer 下次返
                self._buffered = events[1:]
                return _OAIEventShim(events[0])
            # 2026-09-21: 纯 reasoning 烧写上限 — 只出思考不出正文/工具超过
            # 4000 字, 提前收束 (上层走空综合兜底 /no_think 重试), 避免单轮
            # 思考拖数分钟 (实测 reasoning_chars ~1900 时正文已恒为空)
            if getattr(self._tool_acc, "reasoning_chars", 0) > 4000:
                logger.warning(
                    f"OAI stream: 纯 reasoning 超 4000 字无正文, 提前收束 "
                    f"(reasoning_chars={getattr(self._tool_acc, 'reasoning_chars', 0)})"
                )
                raise StopAsyncIteration
        # 1000 个连续空 chunk — 异常但不该发生, 优雅退出
        # 真发生说明模型永久卡在 thinking 不出 content (可能 max_tokens 触顶)
        logger.warning(
            f"OAI stream: 1000 个连续空 chunk, 强制退出 "
            f"(reasoning_chars={getattr(self._tool_acc, 'reasoning_chars', 0)})"
        )
        raise StopAsyncIteration

    def _capture_usage(self, usage: dict) -> None:
        """把流式最后一个 chunk 的 usage 上报给当前活跃 TraceCollector。

        不会重复累计：MiniMax 只在这一个 chunk 里给 usage，且该 chunk 的
        choices 为空、不产生业务 event。
        """
        try:
            from app.agent.tracing import add_usage_to_current_trace
            add_usage_to_current_trace(
                int(usage.get("prompt_tokens") or 0),
                int(usage.get("completion_tokens") or 0),
            )
        except Exception as e:  # noqa: BLE001 — 观测不得影响流式主链路
            logger.debug(f"stream usage 上报跳过: {type(e).__name__}: {e}")

    @staticmethod
    def _chunk_to_dict(chunk) -> dict:
        if isinstance(chunk, dict):
            return chunk
        # Pydantic v2 model (openai SDK 默认返回)
        if hasattr(chunk, "model_dump"):
            return chunk.model_dump()
        # 兜底
        return dict(chunk)


# ============================================================================
# 旧 API（保留）
# ============================================================================


def get_anthropic_client() -> anthropic.AsyncAnthropic:
    """创建异步 Anthropic 客户端（兼容旧代码）

    2026-11-04: MiniMax M3.x 系要求自适应思考, **不接受 thinking={"type":"disabled"}**
    (400 invalid_request_error, code 2013, error 2013='requires adaptive thinking')。
    全仓 16 个服务的 Anthropic 端调用点都硬编码了该参数, CLAUDE_MODEL 切到
    MiniMax-M3.1-Flash 后全部 400。在此客户端层统一剥掉: MiniMax 系一律剥,
    mimo 系旧模型保留原行为(它们必须显式 disabled 才返 text, 见 llm.py:504 注释)。
    """
    client = anthropic.AsyncAnthropic(
        api_key=settings.CLAUDE_API_KEY,
        base_url=settings.CLAUDE_BASE_URL or None,
    )
    original_create = client.messages.create

    async def _create(model, **kwargs):
        if str(model).lower().startswith("minimax"):
            kwargs.pop("thinking", None)
            # 2026-11-04: M3.x 的自适应思考会消耗输出预算 —— 29 处调用点的 max_tokens
            # (1024/2048) 都是按"不思考的旧模型"定的, thinking 烧完预算 => 空 text 块
            # (实测 QA 合成/评测全线空串)。按 .env 前置条件清单抬到 4096 地板。
            if (kwargs.get("max_tokens") or 0) < 4096:
                kwargs["max_tokens"] = 4096
        return await original_create(model=model, **kwargs)

    client.messages.create = _create  # type: ignore[method-assign]
    return client


def get_default_model() -> str:
    """获取默认 LLM 模型名称（兼容旧代码）"""
    return settings.CLAUDE_MODEL or "mimo-v2.5"


def parse_llm_json(text: str) -> dict:
    """解析 LLM 返回的 JSON, 容错本地模型 (qwen 系) 的常见坏格式。

    2026-09-09 底层重写 (原实现把结构空白里的换行也替换成字面 \\n 反而造非法 JSON)。
    逐级放宽, 每级失败才降下一级:
    1. 剥 markdown 代码围栏 → 严格 json.loads
    2. 从意识流文本里截首个平衡 {...} → loads(strict=False 允许字符串内原始换行/制表符)
       - 顺带修尾逗号; 截断输出则补 }*depth 闭合
    3. 最低保底: 抠出 score 整数 (critic 按 score 决策, 有它就能恢复评审信号)
    全失败抛 JSONDecodeError, 由调用方决定降级。
    """
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z0-9_+-]*\s*", "", text)
        text = re.sub(r"\s*```\s*$", "", text).strip()

    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass

    start = text.find("{")
    if start != -1:
        block, depth = None, 0
        for i in range(start, len(text)):
            if text[i] == "{":
                depth += 1
            elif text[i] == "}":
                depth -= 1
                if depth == 0:
                    block = text[start:i + 1]
                    break
        if block is None:  # 截断: 取到末尾, depth = 未闭合的 { 数
            block = text[start:]
        closers = "}" * depth
        for cand in (block, re.sub(r",\s*([}\]])", r"\1", block)):
            for attempt in (cand, cand + closers):
                try:
                    return json.loads(attempt, strict=False)
                except json.JSONDecodeError:
                    continue

    m = re.search(r'"?score"?\s*[:=]\s*(-?\d+)', text)
    if m:
        return {"score": int(m.group(1)), "suggestion": "(容错解析, 仅恢复 score)"}
    # 2026-09-09 critic 加固: 意识流截断没 JSON 时, 中文评分措辞兜底
    # ("评分：8" / "得 9 分" / "8/10")。按首个出现的数字取, 只认 0-10。
    for pat in (
        r'(?:评分|得分|分数|打分|给)\s*[:：为是]?\s*(\d{1,2})\s*分?',
        r'(\d{1,2})\s*[/／]\s*10',
    ):
        mm = re.search(pat, text)
        if mm and 0 <= int(mm.group(1)) <= 10:
            return {"score": int(mm.group(1)), "suggestion": "(中文评分兜底解析)"}
    raise json.JSONDecodeError("all parse fallbacks failed", text, 0)


def extract_text_from_response(response) -> str:
    """从 Claude API 响应中提取文本内容（兼容 ThinkingBlock）"""
    text_content = ""
    thinking_content = ""
    for block in response.content:
        if hasattr(block, "text") and block.text:
            text_content = block.text.strip()
        elif hasattr(block, "thinking") and block.thinking:
            thinking_content = block.thinking.strip()
    if not text_content and thinking_content:
        logger.debug("响应只有 ThinkingBlock，使用 thinking 内容")
    return text_content or thinking_content


# ============================================================================
# LRU 缓存
# ============================================================================


class _NullSpan:
    """2026-08-17 #Step10: no-op span (langfuse 未启用或 import 失败时)"""
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def update(self, **kwargs): return None


def _langfuse_simple_span(model: str, messages: list, system: Optional[str], operation: str):
    """2026-08-17 #Step10: langfuse 2.x 单点上报 (无 wrapper)

    用 langfuse_context.update_current_observation 在大 scope (e.g. agentic_loop 的 _synthesize_stream)
    包了 generation 后, 这里只调 update 补字段. 0 风险: import 失败/SDK 未设 DSN → 返 _NullSpan.
    """
    try:
        from langfuse.decorators import langfuse_context
        # 装饰器模式的 update: 不创建新 span, 只在已有外层 generation 上加字段
        # caller 需在 LLMClient.complete 外层包 @observe(as_type="generation")
        class _Wrap:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def update(self, **kw):
                try:
                    if "output" in kw:
                        langfuse_context.update_current_observation(output=str(kw["output"])[:5000])
                except Exception:
                    pass
        return _Wrap()
    except Exception:
        return _NullSpan()
    def update(self, **kwargs): return None


class LRUResponseCache:
    """简单 LRU 缓存：仅缓存纯文本/简单响应，避免 tool_use 缓存错乱"""

    def __init__(self, max_size: int = 256, ttl_seconds: int = 3600):
        self.max_size = max_size
        self.ttl_seconds = ttl_seconds
        self._cache: OrderedDict[str, tuple[float, Any]] = OrderedDict()
        self._lock = Lock()

    def _key(self, messages: list, system: Optional[str], tools: Optional[list], **kwargs) -> str:
        # 简化：只 hash messages + system + max_tokens + model + temperature
        # 2026-06-14 方案 C：加 model 维度（不同模型不能共用缓存项）
        payload = {
            "messages": messages,
            "system": system,
            "max_tokens": kwargs.get("max_tokens"),
            "temperature": kwargs.get("temperature", 0.3),
            "model": kwargs.get("model", ""),
        }
        raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
        return hashlib.md5(raw.encode()).hexdigest()

    def get(self, key: str) -> Optional[Any]:
        with self._lock:
            if key not in self._cache:
                return None
            ts, value = self._cache[key]
            if time.time() - ts > self.ttl_seconds:
                del self._cache[key]
                return None
            # LRU: 移到末尾
            self._cache.move_to_end(key)
            return value

    def set(self, key: str, value: Any):
        with self._lock:
            self._cache[key] = (time.time(), value)
            self._cache.move_to_end(key)
            while len(self._cache) > self.max_size:
                self._cache.popitem(last=False)


# ============================================================================
# LLMClient：统一入口（含 fallback + 缓存）
# ============================================================================


class LLMClient:
    """LLM 客户端单例

    用法：
        client = LLMClient()
        resp = await client.complete(
            messages=[{"role": "user", "content": "..."}],
            system="...",
            max_tokens=4096,
        )
        # 流式
        async for chunk in client.stream(messages=..., system=...):
            logger.debug(chunk)
    """

    _instance: Optional["LLMClient"] = None

    def __new__(cls, db=None):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._initialized = False
        return cls._instance

    def __init__(self, db=None):
        if self._initialized:
            return
        # 2026-07-02 openai_compat backend dispatch
        # LLM_BACKEND: "anthropic" (默认) / "openai_compat" (mimo /v1, 抗 429) / "ollama" (本地)
        self.backend: str = getattr(settings, "LLM_BACKEND", "anthropic")
        if self.backend == "openai_compat":
            if not HAS_OPENAI:
                raise ImportError("LLM_BACKEND=openai_compat 但 openai 包未装. requirements.txt 加 openai>=1.0.0,<2.0.0")
            base_url = (
                getattr(settings, "LLM_OPENAI_COMPAT_BASE_URL", "")
                or settings.MIMO_BASE_URL
            )
            api_key = (
                getattr(settings, "LLM_OPENAI_COMPAT_API_KEY", "")
                or settings.MIMO_API_KEY
            )
            self.openai_client = AsyncOpenAI(api_key=api_key, base_url=base_url)
            self.client = None  # anthropic client 不创建
            primary = getattr(settings, "LLM_OPENAI_COMPAT_MODEL", "") or "mimo-v2.5"
        elif self.backend == "ollama":
            if not HAS_OPENAI:
                raise ImportError("LLM_BACKEND=ollama 但 openai 包未装")
            base_url = getattr(settings, "OLLAMA_BASE_URL", "http://localhost:11434/v1")
            self.openai_client = AsyncOpenAI(api_key="ollama", base_url=base_url)
            self.client = None
            primary = getattr(settings, "OLLAMA_MODEL", "") or "qwen3-embedding-0.6b"
        else:  # "anthropic" 默认
            self.client = anthropic.AsyncAnthropic(
                api_key=settings.CLAUDE_API_KEY,
                base_url=settings.CLAUDE_BASE_URL or None,
            )
            self.openai_client = None
            primary = settings.CLAUDE_MODEL or "mimo-v2.5"
        # 模型 fallback 链
        self.models: list[str] = [primary]
        fallback = getattr(settings, "CLAUDE_FALLBACK_MODEL", "")
        if fallback and fallback != primary:
            self.models.append(fallback)
        # 简单 LRU 缓存
        self.cache = LRUResponseCache(max_size=256, ttl_seconds=3600)
        self._initialized = True
        logger.info(
            f"LLMClient 初始化完成: backend={self.backend}, models={self.models}, "
            f"openai_client={'set' if self.openai_client else 'None'}"
        )

        # 2026-08-17 #Step10: 激活 langfuse LLM 调用追踪 (Plan v1)
        # 0 风险: 启动时检查 LANGFUSE_TRACE_ENABLED, 未启用就 no-op (类 20 守恒)
        # 启用后: 自动配置 langfuse 客户端, 后续 _trace_call() 自动上报
        self._langfuse_enabled = False
        try:
            from app.rag import config as _cfg
            if _cfg.LANGFUSE_TRACE_ENABLED:
                from langfuse import Langfuse
                Langfuse(
                    public_key=_cfg.LANGFUSE_PUBLIC_KEY,
                    secret_key=_cfg.LANGFUSE_SECRET_KEY,
                    host=_cfg.LANGFUSE_HOST,
                )
                self._langfuse_enabled = True
                logger.info(f"LangFuse tracing 启用: {_cfg.LANGFUSE_HOST}")
        except Exception as _e:
            logger.warning(f"LangFuse 初始化失败, tracing 禁用: {_e}", exc_info=True)

    def _trace_call(self, model: str, messages: list, system: Optional[str], operation: str, **kwargs):
        """2026-08-17 #Step10: langfuse 2.x 上下文包装 (0 风险 fallback)

        用法:
            span = self._trace_call(model, msgs, sys, "complete")
            span.__enter__()
            try:
                resp = await self.client.messages.create(...)
                span.update(output=resp)
            finally:
                span.__exit__(None, None, None)
        """
        if not self._langfuse_enabled:
            return _NullSpan()
        try:
            from langfuse.decorators import observe, langfuse_context
            # 2026-08-17 #Step10: 用 @observe 装饰器 + context.update_current_observation
            # 装饰的函数返回 context manager (sync); 我们用 async hook 包
            # 简化: 直接借 langfuse_context.update_current_observation 单点上报
            # 这里不包整个 LLM 调用 (避免双层 span), 改由 caller 在外层 @observe 包裹
            span_cm = _langfuse_simple_span(model, messages, system, operation)
            return span_cm
        except Exception:
            return _NullSpan()

    def _report_usage(self, resp) -> None:
        """把一次 LLM 调用的 usage 累计到当前活跃 TraceCollector（2026-11-04 A 档）。

        为什么挂在这里：`app/agent/tracing.py` 的 `set_usage()` 自 2026-06-14 定义后
        **全仓零调用** ⇒ `agent_traces.input_tokens` 2623 行全 NULL，前端
        AgentTracesView / MobileMessageBubble 早就在显示 total_tokens 却拿不到数据。
        在 LLMClient 出口单点上报可覆盖全部调用方（工具决策轮 / critic / 压缩器 /
        综合），且无需改动方案 C 的保护文件 chat_engine.py / agentic_loop.py。

        只在**真正发起请求**的出口调用：缓存命中不报（无新成本，否则重复累计）。
        观测失败绝不影响主链路，故整体 try/except。
        """
        try:
            usage = getattr(resp, "usage", None)
            if usage is None:
                return
            # Anthropic 风格属性名 —— tool_call_converter 已把 openai 的
            # prompt_tokens/completion_tokens 映射为 input_tokens/output_tokens
            inp = int(getattr(usage, "input_tokens", 0) or 0)
            out = int(getattr(usage, "output_tokens", 0) or 0)
            if not (inp or out):
                return
            from app.agent.tracing import add_usage_to_current_trace
            add_usage_to_current_trace(inp, out)
        except Exception as e:  # noqa: BLE001 — 观测不得影响对话主链路
            logger.debug(f"usage 上报跳过: {type(e).__name__}: {e}")

    async def complete(
        self,
        messages: list[dict],
        *,
        model: Optional[str] = None,
        system: Optional[str] = None,
        tools: Optional[list[dict]] = None,
        max_tokens: int = 4096,
        temperature: float = 0.3,
        use_cache: bool = False,
        thinking: Optional[dict] = None,
        reasoning_effort: Optional[str] = None,
    ) -> Any:
        """同步调用：返回 Anthropic Message 响应对象

        参数：
        - model: 指定模型名（如 "claude-haiku-4-5-20251001"），None 时走 self.models[0] + fallback 链
                 keyword-only（铁律 5）：禁止位置传 model，防止老代码静默走错模型
        - thinking: 2026-06-14 Stage 5 收尾新增 — 控制 thinking block
                 思考型模型（mimo-v2.5）必须显式传 {"type": "disabled"} 否则只返 thinking 不返 text
                 {"type": "enabled", "budget_tokens": int} 启用 thinking
        - 其他参数同 Anthropic SDK messages.create

        行为：
        - model 显式指定时：只用该模型，失败不 fallback（调用方明确意图，不应擅自降级）
        - model 为 None 时：走 self.models[0] → fallback 链
        - 失败重试：同模型连续 3 次（实际为 for-loop 切模型，每模型一次）

        2026-07-02 backend dispatch 收尾: 当 self.backend in ("openai_compat", "ollama")
        自动转 anthropic_messages_to_openai + 调 openai_client.chat.completions.create,
        包装 openai_response_to_anthropic_message 为 Anthropic Message 形状.
        调用方 30+ caller 零感知 backend 差异.
        """
        if self.backend in ("openai_compat", "ollama"):
            # 2026-09-28: ollama 后端无工具调用优先走原生 /api/chat。
            # 背景: ollama 0.33.3 /v1 对 extra_body.think=false 间歇性失效,
            # 会议 254 润色批实测单批烧 7.5k-13k 英文 reasoning token,
            # 600s 超时内 JSON 永不返回 → 全部批次原文兜底。
            # 原生端点 think 是一等参数, 实测 think=false 直出正文;
            # 失败自动回退 _complete_openai_compat 老路径, 行为可由
            # OLLAMA_NATIVE_COMPLETE=False 关闭。
            if (
                self.backend == "ollama"
                and not tools
                and getattr(settings, "OLLAMA_NATIVE_COMPLETE", True)
            ):
                try:
                    _r = await self._complete_ollama_native(
                        messages, model=model, system=system,
                        max_tokens=max_tokens, temperature=temperature,
                    )
                    self._report_usage(_r)
                    return _r
                except Exception as e:
                    logger.warning(
                        f"ollama 原生 /api/chat 失败, 回退 /v1: "
                        f"{type(e).__name__}: {e}"
                    )
            _r = await self._complete_openai_compat(
                messages, model=model, system=system, tools=tools,
                max_tokens=max_tokens, temperature=temperature,
                reasoning_effort=reasoning_effort,
            )
            self._report_usage(_r)
            return _r
        # 默认 anthropic 路径
        kwargs = {
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        if system:
            kwargs["system"] = system
        if tools:
            kwargs["tools"] = tools
        if thinking is not None:
            # 思考型模型控制：disabled=不思考（适合 JSON 输出）
            # enabled+budget_tokens=允许思考（适合复杂推理）
            kwargs["thinking"] = thinking

        # 选择模型链：显式 model 时只用一个，否则走 fallback 链
        models_to_try = [model] if model else self.models

        # 缓存键（仅在无 tools 时启用缓存，避免 tool_use 缓存错乱）
        cache_key = None
        if use_cache and not tools:
            cache_key = self.cache._key(
                messages, system, None,
                max_tokens=max_tokens, temperature=temperature,
                model=model or self.models[0],  # 加 model 维度
            )
            cached = self.cache.get(cache_key)
            if cached is not None:
                logger.debug(f"LLM 缓存命中: {cache_key[:8]} (model={model or self.models[0]})")
                return cached

        # 尝试每个模型
        last_exc: Optional[Exception] = None
        for m in models_to_try:
            try:
                # 2026-08-17 #Step10: langfuse span 包裹 (no-op if DSN 未设)
                _span = self._trace_call(m, messages, system, "complete", max_tokens=max_tokens, temperature=temperature)
                _span.__enter__()
                try:
                    resp = await self.client.messages.create(model=m, **kwargs)
                finally:
                    _span.update(output={"model": m, "status": "ok"})
                    _span.__exit__(None, None, None)
                if cache_key:
                    self.cache.set(cache_key, resp)
                if not model and m != self.models[0]:
                    logger.info(f"LLM fallback 成功: {self.models[0]} → {m}")
                self._report_usage(resp)
                return resp
            except (anthropic.APIError, anthropic.APITimeoutError, anthropic.APIConnectionError) as e:
                logger.warning(f"模型 {m} 失败: {type(e).__name__}: {e}")
                last_exc = e
                continue
            except Exception as e:
                # 其他异常（参数错误等）不切换模型，直接抛
                logger.error(f"LLM 调用异常（非网络错误）: {e}", exc_info=True)
                raise

        # 所有模型都失败
        logger.error(f"所有 LLM 模型失败: {models_to_try}")
        raise last_exc  # type: ignore

    async def _complete_ollama_native(
        self,
        messages: list[dict],
        *,
        model: Optional[str] = None,
        system: Optional[str] = None,
        max_tokens: int = 4096,
        temperature: float = 0.3,
    ) -> Any:
        """ollama 原生 /api/chat 路径 (非流式, think=false)。

        2026-09-28: ollama 0.33.3 的 /v1 OpenAI 兼容层对 extra_body.think=false
        间歇性失效 (会议 254 润色批: 单批 7.5k-13k 英文 reasoning 烧穿 600s 超时,
        正文 JSON 永不返回)。原生端点的 think 是一等参数, false 时直出正文。

        - messages: Anthropic 形状 [{role, content}], 经 anthropic_messages_to_openai
          复用同一转换 (system 提升为 system 消息)。
        - 响应包装成 Anthropic Message 形状 (_AnthropicMsgDict, 经
          openai_response_to_anthropic_message), caller 零感知。
        - 仅在 complete() 的 ollama 无工具分支调用; 任何异常由调用方回退
          _complete_openai_compat 老路径。
        """
        base = getattr(settings, "OLLAMA_BASE_URL", "http://localhost:11434/v1")
        base = base.removesuffix("/v1").rstrip("/")
        payload = {
            "model": model or self.models[0],
            "messages": anthropic_messages_to_openai(messages, system),
            "stream": False,
            "think": False,
            "options": {"temperature": temperature, "num_predict": max_tokens},
        }
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(600.0, connect=10.0)
        ) as client:
            resp = await client.post(f"{base}/api/chat", json=payload)
            resp.raise_for_status()
            data = resp.json()
        msg = data.get("message") or {}
        content = (msg.get("content") or "").strip()
        if not content:
            # think 未被模型尊重时 reasoning 会落在独立字段, 兜底透传 (与
            # extract_text_from_response 的 thinking 兜底语义一致)
            content = (msg.get("thinking") or "").strip()
        prompt_tokens = int(data.get("prompt_eval_count") or 0)
        completion_tokens = int(data.get("eval_count") or 0)
        fake_openai_resp = {
            "id": f"chatcmpl-ollama-native-{data.get('created_at', '')}",
            "choices": [{
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
            },
        }
        return openai_response_to_anthropic_message(fake_openai_resp)

    async def _complete_openai_compat(
        self,
        messages: list[dict],
        *,
        model: Optional[str] = None,
        system: Optional[str] = None,
        tools: Optional[list[dict]] = None,
        max_tokens: int = 4096,
        temperature: float = 0.3,
        reasoning_effort: Optional[str] = None,
    ) -> Any:
        """OpenAI 兼容路径 (mimo /v1 / Ollama /v1 同样协议).

        调用 tool_call_converter 做双向转换, 包装成 Anthropic Message 形状.

        2026-07-03 P0-3: mimo 429 fallback 到 ollama.
        - 当 self.backend == "openai_compat" (mimo /v1) 遇到 RateLimitError (429),
          临时切到 OLLAMA_BASE_URL + OLLAMA_FALLBACK_MODEL 调一次.
        - ollama 成功 → 返回结果 (仍走 Anthropic Message 形状, caller 零感知).
        - ollama 也失败 → 抛原 429, 让上层处理 (走 rate_limit middleware 5s dedup / 用户重试).
        - 不修改 self.backend (避免长时占用 ollama, 下次 mimo 仍先尝试).
        """
        oai_messages = anthropic_messages_to_openai(messages, system)
        oai_tools = anthropic_to_openai_tools(tools) if tools else None

        params = {
            "model": model or self.models[0],
            "messages": oai_messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        if oai_tools:
            params["tools"] = oai_tools

        # 2026-12-25: reasoning_effort 通过 extra_body 透传（OpenAI SDK 对未声明的顶层字段会拒绝）。
        # 显式传入优先，其次读全局配置；空字符串 = 不传。
        eff = reasoning_effort
        if eff is None:
            eff = getattr(settings, "LLM_OPENAI_COMPAT_REASONING_EFFORT", "") or ""
        eff = eff.strip()
        if eff:
            extra = dict(params.get("extra_body") or {})
            extra["reasoning_effort"] = eff
            params["extra_body"] = extra

        models_to_try = [model] if model else self.models
        last_exc: Optional[Exception] = None
        for m in models_to_try:
            try:
                params["model"] = m
                # 2026-08-17 #Step12: langfuse span 包裹 openai_compat 主路径
                _span = self._trace_call(m, messages, system, "complete_openai", max_tokens=max_tokens, temperature=temperature)
                _span.__enter__()
                try:
                    try:
                        resp = await self.openai_client.chat.completions.create(
                            **apply_ollama_no_think(params)
                        )
                    except Exception as inner_e:
                        # 2026-12-25: 端点不支持所请求的 reasoning_effort 档位（如 MiniMax 官方
                        # 拒绝 "none"：400 code 2013 requires adaptive thinking）时，剥掉该参数
                        # 重试一次，避免参数不兼容直接打死整条流水线。
                        msg = str(inner_e)
                        if "reasoning_effort" in (params.get("extra_body") or {}) and (
                            "reasoning" in msg.lower() or "2013" in msg or "thinking" in msg.lower()
                        ):
                            logger.warning(
                                f"端点不接受 reasoning_effort={params['extra_body']['reasoning_effort']}"
                                f" (model={m})，回退为不传该参数重试一次"
                            )
                            params.pop("extra_body", None)
                            resp = await self.openai_client.chat.completions.create(
                                **apply_ollama_no_think(params)
                            )
                        else:
                            raise
                finally:
                    _span.update(output={"model": m, "status": "ok"})
                    _span.__exit__(None, None, None)
                # 包装 OpenAI ChatCompletion 响应为 Anthropic Message 形状
                return openai_response_to_anthropic_message(resp)
            except Exception as e:
                # 2026-07-03 P0-3: mimo 429 fallback to ollama (一次性, 不修改 self.backend)
                if HAS_OPENAI_RATE_LIMIT and isinstance(e, RateLimitError):
                    if self.backend == "openai_compat":
                        try:
                            logger.warning(
                                f"openai_compat (mimo) 限流 429 (model={m}), "
                                f"fallback 到 ollama {settings.OLLAMA_FALLBACK_MODEL}"
                            )
                            return await self._try_ollama_fallback(
                                oai_messages, oai_tools, params
                            )
                        except Exception as e2:
                            logger.warning(f"ollama fallback 也失败: {e2}")
                            last_exc = e2
                            continue
                    else:
                        # backend == "ollama" 但还是 429 → ollama 自己限流, raise
                        logger.warning(f"ollama 限流 429 (model={m}): {e}")
                        last_exc = e
                        continue
                logger.warning(f"openai_compat 模型 {m} 失败: {type(e).__name__}: {e}")
                last_exc = e
                continue
        logger.error(f"openai_compat 所有模型失败: {models_to_try}")
        raise last_exc  # type: ignore

    async def _try_ollama_fallback(
        self,
        oai_messages: list[dict],
        oai_tools: Optional[list[dict]],
        params: dict,
    ) -> Any:
        """P0-3 2026-07-03: mimo 429 fallback 到本地 ollama (一次性调用).

        临时创建 AsyncOpenAI client 指向 OLLAMA_BASE_URL + 用 OLLAMA_FALLBACK_MODEL
        调一次 chat.completions.create, 包装成 Anthropic Message 形状返回.
        caller (agentic_loop 等 30+) 零感知 backend 切换.

        失败抛 openai 错误让上层处理 (rate_limit middleware 5s dedup / 用户重试).
        """
        ollama_url = getattr(settings, "OLLAMA_BASE_URL", "http://host.docker.internal:11434/v1")
        ollama_model = getattr(settings, "OLLAMA_FALLBACK_MODEL", "") or getattr(
            settings, "OLLAMA_MODEL", "qwen3:8b"
        )
        # 临时 client, 不污染 self.openai_client (避免长时占用 ollama)
        fallback_client = AsyncOpenAI(api_key="ollama", base_url=ollama_url)
        fallback_params = dict(params)
        fallback_params["model"] = ollama_model
        if oai_tools and "tools" not in fallback_params:
            fallback_params["tools"] = oai_tools
        logger.info(f"ollama fallback → {ollama_url} model={ollama_model}")
        resp = await fallback_client.chat.completions.create(**fallback_params)
        return openai_response_to_anthropic_message(resp)

    async def _stream_ollama_first_token_guard(self, params: dict):
        """2026-09-18 冷启动事故防御: ollama 首 token 看门狗 + 云端降级.

        事故: Windows 更新 NVIDIA 驱动后 WSL2 VM 未重启 → 容器 CUDA 初始化失败
        静默回退 CPU, 17GB 模型纯 CPU 加载 3.5min+ 期间 create() 一直阻塞等响应头,
        SSE 长时间静默被链路中间层掐断 (浏览器 ERR_CONNECTION_CLOSED).

        ollama OpenAI 兼容端点在模型可用前不发响应头, 所以 wait_for(create()) 即
        首 token 看门狗: 超时视为模型不可用/冷加载卡死, 取消本次请求 (ollama 收到
        断连会中止加载) 并降级云端 (mimo openai_compat) 重试一次.
        """
        timeout = max(1, int(getattr(settings, "OLLAMA_FIRST_TOKEN_TIMEOUT", 60)))
        try:
            return await asyncio.wait_for(
                self.openai_client.chat.completions.create(
                    **apply_ollama_no_think(params)
                ),
                timeout=timeout,
            )
        except asyncio.TimeoutError:
            if not getattr(settings, "OLLAMA_CLOUD_FALLBACK", True):
                raise
            cloud_base = (
                getattr(settings, "LLM_OPENAI_COMPAT_BASE_URL", "")
                or settings.MIMO_BASE_URL
            )
            cloud_key = (
                getattr(settings, "LLM_OPENAI_COMPAT_API_KEY", "")
                or settings.MIMO_API_KEY
            )
            cloud_model = (
                getattr(settings, "LLM_OPENAI_COMPAT_MODEL", "")
                or settings.MIMO_MODEL
            )
            if not cloud_base or not cloud_key:
                logger.error(
                    f"ollama 首 token 超时 {timeout}s 且未配置云端降级 "
                    f"(MIMO_API_KEY 空), 放弃降级直接抛错"
                )
                raise
            logger.warning(
                f"ollama 首 token 超时 {timeout}s (疑似冷加载卡死/模型不可用), "
                f"降级云端 {cloud_model} 重试"
            )
            cloud_client = AsyncOpenAI(api_key=cloud_key, base_url=cloud_base)
            cloud_params = dict(params)
            cloud_params["model"] = cloud_model
            return await cloud_client.chat.completions.create(**cloud_params)

    async def stream(
        self,
        messages: list[dict],
        *,
        model: Optional[str] = None,
        system: Optional[str] = None,
        tools: Optional[list[dict]] = None,
        max_tokens: int = 4096,
        temperature: float = 0.3,
        thinking: Optional[dict] = None,
    ) -> AsyncIterator[Any]:
        """流式调用：返回 Anthropic MessageStream 上下文管理器

        参数：
        - model: 指定模型名，None 时走 self.models[0]（流式不做 fallback，因为流到一半切换体验差）
                 keyword-only（铁律 5）
        - thinking: 2026-06-14 Stage 5 收尾新增 — 思考型模型控制
                 {"type": "disabled"} 强制不思考 / {"type": "enabled", "budget_tokens": int} 允许思考

        用法：
            async for stream in client.stream(messages=...):
                async with stream as s:
                    async for event in s:
                        ...

        2026-07-02 backend dispatch 收尾 (openai_compat / ollama):
        用 _OAIStreamShim 包装 openai_client.stream 调 Anthropic MessageStream 接口,
        caller (agentic_loop) 零感知 backend 差异.
        """
        if self.backend in ("openai_compat", "ollama"):
            oai_messages = anthropic_messages_to_openai(messages, system)
            oai_tools = anthropic_to_openai_tools(tools) if tools else None
            chosen = model or self.models[0]

            async def _oai_call():
                params = {
                    "model": chosen,
                    "messages": oai_messages,
                    "max_tokens": max_tokens,
                    "temperature": temperature,
                    "stream": True,
                }
                if oai_tools:
                    params["tools"] = oai_tools
                # 2026-11-04 A 档: 流式默认**不返回 usage**，必须显式索取。
                #   实测 MiniMax /v1: 不带 stream_options 时全程无 usage；
                #   带 include_usage 才在最后一个 chunk 返回
                #   prompt_tokens/completion_tokens。
                #   只给 openai_compat 加 —— ollama 的 /v1 兼容性未实测，不冒险。
                if self.backend == "openai_compat":
                    params["stream_options"] = {"include_usage": True}
                try:
                    if self.backend == "ollama":
                        # 2026-09-18: 首 token 看门狗 + 云端降级 (见方法 docstring)
                        return await self._stream_ollama_first_token_guard(
                            apply_ollama_no_think(params)
                        )
                    return await self.openai_client.chat.completions.create(**params)
                except Exception as e:
                    # P0-3 2026-07-03: mimo 429 fallback 到 ollama (流式)
                    if (
                        HAS_OPENAI_RATE_LIMIT
                        and isinstance(e, RateLimitError)
                        and self.backend == "openai_compat"
                    ):
                        logger.warning(
                            f"openai_compat (mimo) 流式限流 429, "
                            f"fallback 到 ollama {settings.OLLAMA_FALLBACK_MODEL}"
                        )
                        ollama_url = getattr(
                            settings, "OLLAMA_BASE_URL",
                            "http://host.docker.internal:11434/v1",
                        )
                        ollama_model = getattr(
                            settings, "OLLAMA_FALLBACK_MODEL", ""
                        ) or getattr(settings, "OLLAMA_MODEL", "qwen3:8b")
                        fallback_client = AsyncOpenAI(
                            api_key="ollama", base_url=ollama_url
                        )
                        fallback_params = dict(params)
                        fallback_params["model"] = ollama_model
                        return await fallback_client.chat.completions.create(
                            **fallback_params
                        )
                    raise

            tool_acc = OpenAIToolCallAccumulator()
            yield _OAIStreamShim(_oai_call(), tool_acc)
            return

        # 默认 anthropic 路径
        kwargs = {
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        if system:
            kwargs["system"] = system
        if tools:
            kwargs["tools"] = tools
        if thinking is not None:
            kwargs["thinking"] = thinking

        chosen = model or self.models[0]
        async with self.client.messages.stream(model=chosen, **kwargs) as stream:
            yield stream

    async def stream_raw(
        self,
        messages: list[dict],
        *,
        model: Optional[str] = None,
        system: Optional[str] = None,
        tools: Optional[list[dict]] = None,
        max_tokens: int = 4096,
        temperature: float = 0.3,
    ):
        """流式 + fallback：返回 async iterator 包装后的 chunk 字典

        参数：
        - model: keyword-only（铁律 5），None 时用 self.models[0]

        用法：
            async for chunk in client.stream_raw(messages=...):
                chunk == {"type": "text_delta", "text": "..."}

        2026-07-02 backend dispatch 收尾 (openai_compat / ollama):
        复用 openai_streaming_delta_to_anthropic_events, 转回 stream_raw 的 dict chunk 格式.
        """
        if self.backend in ("openai_compat", "ollama"):
            oai_messages = anthropic_messages_to_openai(messages, system)
            oai_tools = anthropic_to_openai_tools(tools) if tools else None
            chosen = model or self.models[0]
            params = {
                "model": chosen,
                "messages": oai_messages,
                "max_tokens": max_tokens,
                "temperature": temperature,
                "stream": True,
            }
            if oai_tools:
                params["tools"] = oai_tools
            try:
                stream = await self.openai_client.chat.completions.create(**params)
            except Exception as e:
                # P0-3 2026-07-03: mimo 429 fallback 到 ollama (stream_raw)
                if (
                    HAS_OPENAI_RATE_LIMIT
                    and isinstance(e, RateLimitError)
                    and self.backend == "openai_compat"
                ):
                    logger.warning(
                        f"openai_compat (mimo) stream_raw 限流 429, "
                        f"fallback 到 ollama {settings.OLLAMA_FALLBACK_MODEL}"
                    )
                    ollama_url = getattr(
                        settings, "OLLAMA_BASE_URL",
                        "http://host.docker.internal:11434/v1",
                    )
                    ollama_model = getattr(
                        settings, "OLLAMA_FALLBACK_MODEL", ""
                    ) or getattr(settings, "OLLAMA_MODEL", "qwen3:8b")
                    fallback_client = AsyncOpenAI(
                        api_key="ollama", base_url=ollama_url
                    )
                    fallback_params = dict(params)
                    fallback_params["model"] = ollama_model
                    stream = await fallback_client.chat.completions.create(
                        **fallback_params
                    )
                else:
                    raise
            tool_acc = OpenAIToolCallAccumulator()
            async for chunk in stream:
                # Pydantic v2 ChatCompletionChunk -> dict
                chunk_dict = (
                    chunk.model_dump() if hasattr(chunk, "model_dump") else dict(chunk)
                )
                for event in openai_streaming_delta_to_anthropic_events(
                    chunk_dict, "", tool_acc
                ):
                    if event["type"] == "content_block_start":
                        if event["content_block"]["type"] == "tool_use":
                            yield {
                                "type": "tool_use_start",
                                "id": event["content_block"]["id"],
                                "name": event["content_block"]["name"],
                            }
                    elif event["type"] == "content_block_delta":
                        if event["delta"]["type"] == "text_delta":
                            yield {
                                "type": "text_delta",
                                "text": event["delta"]["text"],
                            }
                        elif event["delta"]["type"] == "input_json_delta":
                            yield {
                                "type": "tool_input_delta",
                                "partial_json": event["delta"]["partial_json"],
                            }
            return

        kwargs = {
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        if system:
            kwargs["system"] = system
        if tools:
            kwargs["tools"] = tools
        chosen = model or self.models[0]
        async with self.client.messages.stream(model=chosen, **kwargs) as stream:
            async for event in stream:
                if event.type == "content_block_start":
                    if event.content_block.type == "tool_use":
                        yield {
                            "type": "tool_use_start",
                            "id": event.content_block.id,
                            "name": event.content_block.name,
                        }
                elif event.type == "content_block_delta":
                    if event.delta.type == "text_delta":
                        yield {"type": "text_delta", "text": event.delta.text}
                    elif event.delta.type == "input_json_delta":
                        yield {
                            "type": "tool_input_delta",
                            "partial_json": getattr(event.delta, "partial_json", ""),
                        }


# 全局单例已删除 (P0-1 2026-07-03 修复):
# 原 llm_client = LLMClient() 是 import-time 副作用, celery worker 镜像 (2026-06-17 创建)
# 缺 openai 包时, import app.core.llm 立即抛 ImportError → worker 启动崩溃死循环重启.
# 所有调用方都直接 LLMClient() 实例化 (见 agentic_loop/critic/intent_classifier/
# result_compressor 的 `ctx.llm or LLMClient()` 模式), 没有引用全局变量, 删了零影响.
# 新铁律: 模块级禁止副作用 (构造客户端/加载模型/连接 DB) — 全部走 lazy 函数.
# 如需 LLMClient 单例, 调用方自行实现 lazy 缓存 (本项目目前无此需求).
