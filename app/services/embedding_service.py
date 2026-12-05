"""Embedding service - 向量嵌入生成

Phase 2 重构 (2026-06-24 sentence-transformers 5.6.0 升级)：
- 统一用 sentence-transformers SentenceTransformer 加载所有 embedding 模型
- ST 5.6.0 的 Pooling 支持 include_prompt 参数 + Qwen3 native 加载
- 单 ST 路径 = 单代码路径 = 少 bug 表面
- 2026-07-12 死代码清理: 删除孤儿 qwen_embedder_legacy.py (无任何调用方)

设备自动检测：EMBEDDING_DEVICE=auto 时按 torch.cuda.is_available() 选择。
可选模型通过 EMBEDDING_MODEL_NAME 环境变量切换：
  - 默认: Qwen/Qwen3-Embedding-0.6B (1024d, ST 5.6.0 native, 推荐)
  - 备选: shibing624/text2vec-base-chinese (768d, ST 5.6.0 直接支持)
"""

import asyncio
import gc
import logging
import os
import threading
import time
from abc import ABC, abstractmethod
from concurrent.futures import ThreadPoolExecutor
from sentence_transformers import SentenceTransformer
from typing import TYPE_CHECKING, Dict, List, Optional, Tuple

if TYPE_CHECKING:  # 2026-12-05: 注解里写的 "np.ndarray" 是字符串, 但名字必须存在
    import numpy as np

from app.services.embedding_prompts import build_embedding_prompt
from app.services.embedding_query_policy import should_use_query_prefix
from app.services.embedding_truncation_policy import (
    MODEL_HAS_QUERY_PROMPT,
    truncate_for_embedding,
)

logger = logging.getLogger("microbubble.embedding")

# 从环境变量读取模型名，默认 Qwen3
MODEL_NAME = os.getenv("EMBEDDING_MODEL_NAME", "Qwen/Qwen3-Embedding-0.6B")
# 设备策略：auto / cuda / cpu（auto 模式下 torch.cuda.is_available() 自动选）
DEVICE_OVERRIDE = os.getenv("EMBEDDING_DEVICE", "auto").lower()
# 批量大小：GPU 上 64 更舒服，CPU 32 够用
BATCH_SIZE = int(os.getenv("EMBEDDING_BATCH_SIZE", "64"))

# W-N-C +1: 双后端抽象 (Qwen3 默认 | bge_m3 灰度)
# 注意: 保留原 _model singleton + 通过 EMBEDDING_BACKEND env var 路由,
# 不破坏现有 generate_embedding_sync / generate_embedding / generate_embeddings /
# get_or_compute_query_embedding 调用方.
# 2026-11-17: 优先读 config.settings (主指挥可经 .env 覆盖), 默认 qwen3 (本地替补)。
from app.config import settings as _embed_settings
EMBEDDING_BACKEND_NAME = (_embed_settings.EMBEDDING_BACKEND or "qwen3").lower()  # qwen3 | bge_m3 | minimax
BGE_M3_MODEL_NAME = "BAAI/bge-m3"

# W-N-F +3: LoRA adapter 加载逻辑占位 (派工 brief 派工起点, 严禁真加载)
# 派工 brief: 1-2 月长跑训练未实施, 此处仅 env var 占位
# 真加载逻辑待 W-N-G+ 派工 (peft + sentence-transformers 集成)
# 设计意图:
#   - LORA_ENABLED=false (默认) → 走原 base model, 0 改动
#   - LORA_ENABLED=true + LORA_PATH=有效路径 → 加载 peft adapter
#   - 加载失败 → logger.error + 立即回退 base model, 不阻塞生产
LORA_ENABLED = os.getenv("LORA_ENABLED", "false").lower() in ("1", "true", "yes")
LORA_PATH = os.getenv("LORA_PATH", "")  # e.g. data/finetune/lora_adapter/
LORA_DEFAULT_DISABLED_REASON = "W-N-F +3 占位, 真加载待 W-N-G+ 派工"


class EmbeddingBackend(ABC):
    """Embedding 后端抽象 (W-N-C +1, 阶段 C.1).

    设计:
      - 双轨兼容: 现有 _model singleton 仍生效 (Qwen3 路径), BGEM3Backend 通过
        SentenceTransformer 独立加载, 互不干扰
      - from_env() 路由 EMBEDDING_BACKEND env var -> Qwen3Backend / BGEM3Backend
      - encode_async 默认在线程池跑, 不阻塞 event loop
      - 子类提供 name + dim + encode() 即可, 单测用 monkeypatch 替换底层
    """
    name: str = ""
    dim: int = 1024

    @abstractmethod
    def encode(self, texts: List[str]) -> "np.ndarray":
        ...

    async def encode_async(self, texts: List[str]) -> "np.ndarray":
        """默认在线程池跑, 避免阻塞事件循环.

        重写可选, 但 BGEM3Backend / Qwen3Backend 都用默认实现已足够.
        """
        import asyncio
        return await asyncio.to_thread(self.encode, texts)

    @classmethod
    def from_env(cls) -> "EmbeddingBackend":
        # 2026-11-17: minimax 后端走 generate_embedding(s) 内的云端分支 (embo-01),
        # 不经 EmbeddingBackend 对象 (云端无本地模型实例), 这里返回 Qwen3Backend
        # 仅作失败回退占位。
        if EMBEDDING_BACKEND_NAME == "bge_m3":
            return BGEM3Backend()
        return Qwen3Backend()


class Qwen3Backend(EmbeddingBackend):
    """Qwen3-Embedding-0.6B 后端 (默认, 1024d).

    复用现有 _model singleton — 不重复加载模型.
    现有 generate_embedding_sync / generate_embedding / generate_embeddings 已经
    走 _model 路径, 本 backend 仅作为 from_env() 的返回类型.
    """
    name = "qwen3"
    dim = 1024

    def encode(self, texts: List[str]) -> "np.ndarray":
        """复用 _model singleton. 失败返回空 ndarray (上层 generate_embedding 已 try/except)."""
        import numpy as np
        model = _get_model()
        if model is None:
            return np.zeros((len(texts), self.dim), dtype=np.float32)
        prompt = build_embedding_prompt(False, MODEL_HAS_QUERY_PROMPT)
        return model.encode(
            texts,
            prompt=prompt,
            normalize_embeddings=True,
            batch_size=BATCH_SIZE,
            convert_to_numpy=True,
        ).astype(np.float32)


class BGEM3Backend(EmbeddingBackend):
    """BAAI/bge-m3 后端 (灰度候选, 1024d, MTEB 多语言).

    独立 _model_holder, 不复用 Qwen3 singleton. 这样:
      1. 现有 Qwen3 路径零影响 (默认 EMBEDDING_BACKEND=qwen3 时 BGEM3Backend 永不实例化)
      2. 灰度时切换 ENV 即可, 不需要清理 Qwen3 _model
      3. 失败回退: 加载失败时 _model_holder = None, encode 返回零向量 (上层 catch)

    注意: 本机 CUDA 不可用时, BGEM3Backend 仍可用 SentenceTransformer(BAAI/bge-m3,
    device="cpu") 加载 (慢但功能正确). GPU pass-through 由 _detect_device() 自动选.
    """
    name = "bge_m3"
    dim = 1024

    def __init__(self) -> None:
        import numpy as np
        self._model_holder: Optional[SentenceTransformer] = None
        try:
            device = _detect_device()
            logger.info(
                f"[bge_m3] 加载模型: {BGE_M3_MODEL_NAME}, device={device}"
            )
            self._model_holder = SentenceTransformer(
                BGE_M3_MODEL_NAME,
                device=device,
                trust_remote_code=True,
            )
            actual_device = next(self._model_holder.parameters()).device
            logger.info(
                f"[bge_m3] 模型加载完成: {BGE_M3_MODEL_NAME}, "
                f"dim={self._model_holder.get_embedding_dimension()}, "
                f"max_seq_length={self._model_holder.max_seq_length}, "
                f"actual_device={actual_device}"
            )
        except Exception as e:
            logger.warning(
                f"[bge_m3] 模型加载失败 ({type(e).__name__}: {str(e)[:200]}), "
                f"encode 将返回零向量"
            )
            self._model_holder = None

    def encode(self, texts: List[str]) -> "np.ndarray":
        """bge-m3 推理. 失败返回零向量 (上层 try/except 不抛)."""
        import numpy as np
        if self._model_holder is None:
            return np.zeros((len(texts), self.dim), dtype=np.float32)
        try:
            return self._model_holder.encode(
                texts,
                normalize_embeddings=True,
                convert_to_numpy=True,
            ).astype(np.float32)
        except Exception as e:
            logger.warning(f"[bge_m3] encode 失败: {e}")
            return np.zeros((len(texts), self.dim), dtype=np.float32)


_backend_singleton: Optional["EmbeddingBackend"] = None


def get_embedding_backend() -> "EmbeddingBackend":
    """获取 EmbeddingBackend singleton (W-N-C +1, 阶段 C.1).

    路由逻辑:
      1. 首次调用: 根据 EMBEDDING_BACKEND env var 实例化对应 backend
      2. 后续调用: 返回同一个 instance (singleton, 不重复加载模型)
      3. 现有 _model (Qwen3 路径) 与 _backend_singleton (双后端路径) 并存,
         不破坏 generate_embedding_sync / generate_embedding 等老 API
    """
    global _backend_singleton
    if _backend_singleton is None:
        _backend_singleton = EmbeddingBackend.from_env()
        logger.info(
            f"Embedding backend (W-N-C +1): {_backend_singleton.name} "
            f"(dim={_backend_singleton.dim})"
        )
    return _backend_singleton

_model = None
_model_loading = False
_detected_device: Optional[str] = None

# ===== 2026-10-26: 模型不常驻 —— 空闲自动卸载（主指挥决策: 所有模型按需启动）=====
# 原来: app 启动时后台预载 embedding 模型(见 main.py 的 _warmup_embedding_background) ⇒ 常驻 GPU。
# 现在: 启动不预载; 首次检索时按需加载 —— 加载在**有界 executor** 内进行, 不阻塞事件循环
#       (2026-09-20「首条语义检索冻结 loop 30s」事故的根因已由 executor 架构解决, 不再依赖启动预载)。
# 空闲 EMBEDDING_IDLE_UNLOAD_SEC 后自动卸载并归还显存。
# 注: 单例是**进程级**的, 每个 worker 进程各自加载/卸载自己的副本, 互不影响。
EMBEDDING_IDLE_UNLOAD_SEC = int(os.getenv("EMBEDDING_IDLE_UNLOAD_SEC", "600"))
_embedding_last_used_at: float = 0.0
_embedding_active = 0
_embedding_lock = threading.Lock()


def _unload_model_if_idle() -> None:
    """空闲超阈值则卸载 embedding 模型, 归还显存 (2026-10-26)。"""
    global _model, _embedding_last_used_at
    with _embedding_lock:
        if _model is None or _embedding_active > 0:
            return
        if EMBEDDING_IDLE_UNLOAD_SEC <= 0:
            return
        if time.time() - _embedding_last_used_at <= EMBEDDING_IDLE_UNLOAD_SEC:
            return
        try:
            _model = None
            gc.collect()
            try:
                import torch
                if torch.cuda.is_available():
                    torch.cuda.empty_cache()
            except Exception:
                pass
            logger.info("[embedding] 空闲超时, 已卸载模型并归还显存")
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[embedding] 卸载模型失败(忽略): {e}")


def _idle_unload_loop() -> None:
    while True:
        time.sleep(30)
        try:
            _unload_model_if_idle()
        except Exception:  # noqa: BLE001
            pass


threading.Thread(target=_idle_unload_loop, daemon=True).start()


def _detect_device() -> str:
    """自动检测 GPU / CPU
    - 参考 voiceprint_service.py:115-126 的 GPU detect 模式
    - 显式跑 torch.zeros(1).cuda() 验证（避免 bundled-libs 假阳性）
    - DEVICE_OVERRIDE=cuda 强制 GPU；=cpu 强制 CPU；=auto 自动选
    """
    global _detected_device
    if _detected_device is not None:
        return _detected_device

    if DEVICE_OVERRIDE == "cpu":
        _detected_device = "cpu"
        logger.info("Embedding 设备: cpu (EMBEDDING_DEVICE=cpu)")
        return _detected_device

    try:
        import torch
        if torch.cuda.is_available():
            try:
                torch.zeros(1).cuda()  # 真假验证
                _detected_device = "cuda"
                logger.info(
                    f"Embedding 设备: cuda (检测到 GPU, "
                    f"显存 {torch.cuda.get_device_properties(0).total_memory / 1024**3:.1f}GB)"
                )
                return _detected_device
            except Exception as e:
                logger.warning(
                    f"torch.cuda.is_available()=True 但 kernel 启动失败 ({type(e).__name__}: {str(e)[:100]}), 回退 CPU"
                )
        else:
            logger.info("Embedding 设备: cpu (torch.cuda.is_available()=False)")
    except ImportError:
        logger.warning("torch 未安装，Embedding 设备: cpu")

    _detected_device = "cpu"
    return _detected_device


def _get_model() -> Optional[SentenceTransformer]:
    """获取 SentenceTransformer 模型单例（不会阻塞）

    Phase 2: 统一用 ST 5.6.0 加载所有模型。
    - Qwen3-Embedding: ST 5.6.0 支持 trust_remote_code + last-token pooling (via Pooling include_prompt)
    - text2vec-base-chinese: 直接支持
    - 其他: 透明

    回退策略: 加载失败时返回 None（generate_embedding 会返回 None）
    """
    global _model, _model_loading, _embedding_last_used_at
    if _model is not None:
        _embedding_last_used_at = time.time()
    if _model is None and not _model_loading:
        _model_loading = True
        try:
            device = _detect_device()
            logger.info(f"加载 embedding 模型: {MODEL_NAME}, device={device}, batch_size={BATCH_SIZE}")
            _model = SentenceTransformer(MODEL_NAME, device=device, trust_remote_code=True)
            actual_device = next(_model.parameters()).device
            logger.info(
                f"Embedding 模型加载完成: {MODEL_NAME}, "
                f"dim={_model.get_embedding_dimension()}, "
                f"max_seq_length={_model.max_seq_length}, "
                f"actual_device={actual_device}"
            )
        except Exception as e:
            logger.error(f"Embedding 模型加载失败: {e}")
            _model = None
        finally:
            _model_loading = False
        _embedding_last_used_at = time.time()
    return _model


# ============================================================================
# 专用有界 executor（修复"线程不可取消"缺陷，2026-10-10）
# ============================================================================
# 缺陷背景：
#   `generate_embedding` / `generate_embeddings` 原先把 `model.encode()` 包在
#   `asyncio.to_thread(...)`（= 默认 ThreadPoolExecutor）里，再套 `asyncio.wait_for`
#   超时。问题：`wait_for` 超时只 cancel 协程，**杀不死底层线程**（Python 无法强杀
#   线程）。于是每次超时都会泄漏一个仍在跑 `model.encode()` 的线程，累积后：
#     ① 默认池打满 → 全进程所有 `to_thread` 排队（影响 drive/ocr/file_parser 等
#        所有共用默认池的调用方）；
#     ② sentence-transformers / torch 内部锁被慢 encode 长期持有 → 后续 embedding
#        调用**永久挂住**。
#   修法（方向 A + D）：给 embedding 一个**专用、有界、跨 loop 安全**的 executor，
#   并把并发上限设得足够小 —— 因为 sentence-transformers 的 encode 在同一个模型
#   实例上本来就因内部锁而实质串行，N 个 worker 只会在超时时多泄漏 N 个线程，
#   1 个 worker 泄漏面最小。超时后置 degraded 标记 + throttle 告警（不改行为，
#   只做可观测性，避免"静默泄漏"）。
#
# 关键纪律（CLAUDE.md 方案 C 铁律 1 / ocr_service 事故）：
#   本次修复**不引入任何 asyncio.Semaphore/Lock**，因此天然规避"跨 event loop 绑死"。
#   ThreadPoolExecutor 本身不绑定 event loop（它按需创建 OS 线程），可以安全地跨
#   `asyncio.run()` 复用 —— 而且**正是要跨 loop 复用**，才能让"被超时线程占用"的
#   并发额度在 loop 之间也能被看到、不被无限泄漏。
#   持有 per-loop 状态改用 `id(loop)`（整数 key）而非 `loop` 对象，避免把 loop 对象
#   强引用在模块级字典里（loop 关闭后可回收）。
# ============================================================================

# 单进程内所有 loop 共享一个 embedding executor —— 这是有意的：线程泄漏是*进程级*
# 资源问题，per-loop 独立 executor 会让"每个新 loop 又泄漏一份"。
_embedding_executor: Optional[ThreadPoolExecutor] = None
# 进程级降级标记：一旦发生过编码超时（线程被杀不掉），置 True 供健康检查/日志观测。
_embedding_degraded: bool = False
_embedding_degraded_since: Optional[float] = None
# 告警限流：按 id(loop) 记录上次告警时间，避免每个任务刷屏。
_degraded_alert_loop: Optional[int] = None
_degraded_alert_last: float = 0.0
_DEGRADED_ALERT_INTERVAL_SECONDS = 30.0
_EMBEDDING_THREAD_POOL_SIZE = 1


def _get_embedding_executor() -> ThreadPoolExecutor:
    """返回进程级专用 embedding executor（bounded, 默认 1 worker）。

    线程数刻意取小（默认 1）：sentence-transformers 在同一模型实例上编码内部本就
    串行，多 worker 只会让超时泄漏面翻倍。上限可通过 EMBEDDING_THREAD_POOL_SIZE
    覆盖（应急用）。
    """
    global _embedding_executor
    if _embedding_executor is None:
        _embedding_executor = ThreadPoolExecutor(
            max_workers=_EMBEDDING_THREAD_POOL_SIZE,
            thread_name_prefix="emb-encode",
        )
        logger.info(
            f"Embedding 专用 executor 初始化: max_workers={_EMBEDDING_THREAD_POOL_SIZE}"
        )
    return _embedding_executor


def _mark_embedding_degraded(reason: str) -> None:
    """记录编码超时/异常导致的进程级降级，并做限流告警。

    只在**首次**置位时打 ERROR；后续按 _DEGRADED_ALERT_INTERVAL_SECONDS 限流 WARNING，
    避免 celery 高频任务刷屏。线程无法强杀，degraded 标记只是让"泄漏"可观测，
    不会自动恢复（模型/进程重启才清零）。
    """
    global _embedding_degraded, _embedding_degraded_since
    global _degraded_alert_loop, _degraded_alert_last

    now = time.monotonic()
    first_time = not _embedding_degraded
    if first_time:
        _embedding_degraded = True
        _embedding_degraded_since = now

    try:
        loop_id = id(asyncio.get_running_loop())
    except RuntimeError:
        loop_id = 0
    if first_time or loop_id != _degraded_alert_loop or (
        now - _degraded_alert_last
    ) >= _DEGRADED_ALERT_INTERVAL_SECONDS:
        logger.error(
            f"[embedding degraded] {reason} —— 超时线程无法强杀, 专用 executor "
            f"(max_workers={_EMBEDDING_THREAD_POOL_SIZE}) 的额度可能被长期占用; "
            f"若持续出现请重启 app/celery-worker"
        )
        _degraded_alert_loop = loop_id
        _degraded_alert_last = now


def is_embedding_degraded() -> bool:
    """进程级降级标记（供健康检查/监控查询）。"""
    return _embedding_degraded


def is_embedding_loaded() -> bool:
    """模型是否**已经**在内存里 —— 只读判据, 绝不触发加载。

    存在的理由: 2026-10-26 起模型改为按需加载, 冷启动实测 20–36 秒 (类 20.237)。
    对延迟敏感的**同步**调用方 (例: 对话召回挂在首字延迟的关键路径上) 必须先问这句,
    否则一次冷加载就把响应拖成半分钟 —— 而 `generate_embedding` 的超时是 60s,
    挡不住这种慢, 只会让它慢慢走完。
    后台/离线调用方不该用这个门 (它们要的就是"顺便把模型加载起来")。
    """
    return _model is not None


async def _run_encode_in_executor(fn, timeout: float, what: str):
    """在专用 executor 上跑同步编码，带超时。

    超时/失败时**不**复用可能已被污染的路径语义：置 degraded 标记后由上层返回 None。
    返回 (ok, result)；ok=False 表示超时或异常（result=None）。
    """
    global _embedding_degraded
    loop = asyncio.get_running_loop()
    executor = _get_embedding_executor()
    try:
        return True, await asyncio.wait_for(
            loop.run_in_executor(executor, fn), timeout=timeout
        )
    except asyncio.TimeoutError:
        _mark_embedding_degraded(f"{what} 超时 ({timeout}s)")
        return False, None
    except Exception as e:  # noqa: BLE001 - 保持与原 wait_for 路径一致的尽力 FAIL
        logger.warning(f"{what} 失败: {e}")
        return False, None


def generate_embedding_sync(
    text: str,
    for_query: bool = False,
    has_query_prompt: bool = False,
    caller_path: Optional[str] = None,
) -> Optional[List[float]]:
    """同步生成单条文本的 embedding，失败返回 None

    Args:
        text: 输入文本
        for_query: 是否为 query（True 时用 ST prompt 机制加指令前缀；False=document）
                  注意：当前项目所有调用都用 False (document 模式)，RAG 检索也是 document 模式
        has_query_prompt: 模型是否支持 query prefix（Qwen3-Embedding/BGE-m3 等 instruction-tuned = True）
    """
    try:
        model = _get_model()
        if model is None:
            return None
        # Canonical preprocessing is shared with recalculation and chunking.
        text = truncate_for_embedding(text)
        prompt = build_embedding_prompt(for_query, has_query_prompt)
        # ST 5.6.0 支持 prompt= 参数（pass 中文 prefix to match old wrapper behavior）
        arr = model.encode(
            [text],
            prompt=prompt,
            normalize_embeddings=True,
        )[0]
        return arr.tolist()
    except Exception as e:
        logger.warning(f"同步 Embedding 生成失败: {e}")
        return None


async def generate_embedding(
    text: str,
    for_query: Optional[bool] = None,
    has_query_prompt: bool = MODEL_HAS_QUERY_PROMPT,
    caller_path: Optional[str] = None,
) -> Optional[List[float]]:
    """异步生成单条文本的 embedding，超时或失败返回 None

    Args:
        text: 输入文本
        for_query: 保留兼容（当前所有调用都用 False）
    """
    if for_query is None:
        for_query = should_use_query_prefix(caller_path)

    # 2026-11-17: EMBEDDING_BACKEND=minimax 时走云端 embo-01 (1536 维),
    # 失败自动回退本地 Qwen3 (1024 维, 替补)。⚠️ 维度不同 ⇒ 切换必须全量重建向量。
    if EMBEDDING_BACKEND_NAME == "minimax":
        try:
            from app.services.minimax_embedding_service import embed_texts
            ttype = "query" if for_query else "db"
            vectors = await embed_texts([text], text_type=ttype)
            if vectors and len(vectors) == 1:
                return vectors[0]
        except Exception as e:
            logger.warning(f"[minimax-embed] 单条生成失败, 回退本地: {e}")

    ok, result = await _run_encode_in_executor(
        lambda: generate_embedding_sync(text, for_query, has_query_prompt, caller_path),
        timeout=60.0,
        what="Embedding 生成",
    )
    return result if ok else None


async def generate_embeddings(
    texts: List[str],
    for_query: bool = False,
    has_query_prompt: bool = False,
) -> Optional[List[List[float]]]:
    """异步批量生成 embedding，失败返回 None

    Args:
        texts: 文本列表
        for_query: 保留兼容（当前所有调用都用 False）
        has_query_prompt: 模型是否支持 query prefix（同 generate_embedding_sync）
    """
    # 2026-11-17: EMBEDDING_BACKEND=minimax 时走云端 embo-01, 失败回退本地。
    if EMBEDDING_BACKEND_NAME == "minimax":
        try:
            from app.services.minimax_embedding_service import embed_texts
            ttype = "query" if for_query else "db"
            vectors = await embed_texts(list(texts), text_type=ttype)
            if vectors:
                return vectors
        except Exception as e:
            logger.warning(f"[minimax-embed] 批量生成失败, 回退本地: {e}")

    model = _get_model()
    if model is None:
        return None

    def _encode():
        try:
            prompt = build_embedding_prompt(for_query, has_query_prompt)
            return model.encode(
                texts,
                prompt=prompt,
                normalize_embeddings=True,
                batch_size=BATCH_SIZE,
            ).tolist()
        except Exception as e:
            logger.warning(f"批量 Embedding 生成失败: {e}")
            return None

    ok, result = await _run_encode_in_executor(
        _encode,
        timeout=120.0,
        what=f"批量 Embedding 生成 (batch={BATCH_SIZE})",
    )
    return result if ok else None


# ============================================================================
# W99 P2 RAG 性能优化 (commit +4): query 侧 embedding Redis 缓存复用
# ============================================================================
# 设计原则:
#   1. 只缓存 query 侧 (for_query=True) — document 侧无限且低重复率
#   2. key = sha256(query)[:16] — 16 hex 字符 64-bit 空间, 足以区分常用 query
#   3. TTL 24h — query 变化多, 1 天合理 (用户重复问相似问题)
#   4. 失败 best-effort — Redis 不可用时 silently 走原路径, 不阻塞主流程
#   5. 缓存命中 < 5ms (本地 Redis round-trip), 未命中 = 原计算时间
# ============================================================================

QUERY_EMBEDDING_CACHE_PREFIX = "emb:q:"
QUERY_EMBEDDING_CACHE_TTL_SECONDS = 86400  # 24h


def _query_cache_key(query: str) -> str:
    """生成 query embedding 缓存 key (sha256[:16])

    2026-09-01 WP4.1: 键中拼入 EMBEDDING_BACKEND — 模型/后端切换后旧缓存
    自动失配 (向量空间不同), 老键走 TTL 自然过期, 不会污染新模型检索。
    """
    import hashlib
    digest = hashlib.sha256(query.encode("utf-8")).hexdigest()[:16]
    return f"{QUERY_EMBEDDING_CACHE_PREFIX}{EMBEDDING_BACKEND_NAME}:{digest}"


async def get_or_compute_query_embedding(
    query: str,
    has_query_prompt: bool = MODEL_HAS_QUERY_PROMPT,
) -> Optional[List[float]]:
    """query 侧 embedding 缓存复用 (W99 P2)

    行为契约:
      - 缓存命中: 返回 list[float], < 5ms
      - 缓存未命中: 调 generate_embedding 计算, 写缓存, 返回
      - Redis 不可用: silently 降级到 generate_embedding, 不抛异常
      - 计算失败: 返回 None (与 generate_embedding 一致)

    Args:
        query: 用户查询文本
        has_query_prompt: 模型是否支持 query prefix (默认走 BGE-m3 / Qwen3-Embedding 默认)
    """
    cache_key = _query_cache_key(query)

    # 1. 查缓存 (best-effort)
    try:
        from app.core.redis import get_redis
        redis = await get_redis()
        cached = await redis.get(cache_key)
        if cached is not None:
            # JSON 反序列化
            import json
            embedding = json.loads(cached)
            logger.debug(f"[emb cache HIT] {cache_key} dim={len(embedding)}")
            return embedding
    except Exception as e:
        # Redis 不可用 / 连接失败 → 降级到计算路径
        logger.debug(f"[emb cache lookup miss/fail] {cache_key}: {e}")

    # 2. 计算 (调用现有 async 路径)
    embedding = await generate_embedding(
        text=query,
        for_query=True,
        has_query_prompt=has_query_prompt,
    )
    if embedding is None:
        return None

    # 3. 写缓存 (best-effort, 不阻塞主流程)
    try:
        from app.core.redis import get_redis
        import json
        redis = await get_redis()
        await redis.setex(
            cache_key,
            QUERY_EMBEDDING_CACHE_TTL_SECONDS,
            json.dumps(embedding),
        )
        logger.debug(f"[emb cache SET] {cache_key} dim={len(embedding)} ttl={QUERY_EMBEDDING_CACHE_TTL_SECONDS}s")
    except Exception as e:
        # Redis 写失败 — 不影响主流程
        logger.debug(f"[emb cache set fail] {cache_key}: {e}")

    return embedding
