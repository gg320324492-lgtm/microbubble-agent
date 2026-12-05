"""
2026-06-30 ASR 迁移: SenseVoice HTTP 服务
镜像 app/whisper_server.py 结构, 复用相同 response schema 保证前端无感知。

【关键设计 2026-06-30】:
直接喂长音频给 SenseVoice → OOM 28 GB peak
分块循环推理 (60s chunks, cache={}) → peak 1.11 GB, 3h 会议 10.7s 完成
"""
import asyncio
import os
import subprocess
import tempfile
import threading
import time
from contextlib import asynccontextmanager
from typing import Optional

import numpy as np
import torch
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import JSONResponse

# 模型配置 (从环境变量)
MODEL = os.getenv("MODEL", "iic/SenseVoiceSmall")
DEVICE = os.getenv("DEVICE", "cuda")
# batch_size_s 防止长会议 OOM (CLAUDE.md memory/asr-benchmark-2026-06-30 铁律 1)
DEFAULT_BATCH_SIZE_S = int(os.getenv("DEFAULT_BATCH_SIZE_S", "60"))
# chunked 推理配置 (新增 2026-06-30, 见 plan woolly-pondering-muffin.md)
CHUNK_DURATION_SEC = int(os.getenv("CHUNK_DURATION_SEC", "60"))  # 每块 60s
LONG_AUDIO_THRESHOLD_SEC = int(os.getenv("LONG_AUDIO_THRESHOLD_SEC", "300"))  # 5 min 触发 chunked
SAMPLE_RATE = 16000  # SenseVoice 强制 16kHz

# 全局模型实例
_model: Optional[object] = None
_model_load_time: float = 0
# 2026-09-18 GPU 事故防御 (会议 253): Windows 更新 NVIDIA 驱动后 WSL2 VM 未重启,
# CUDA 上下文损坏 → 推理第一个 kernel 即抛 "CUDA error: unknown error", 每次请求
# 都 500 且永不自愈。现在: GPU 推理失败 → 自动回退 CPU 重载模型并重试本次请求。
# (启动时 CUDA 不可用也直接降级 CPU, 避免容器反复崩溃重启。)
_current_device: str = DEVICE
_gpu_broken: bool = False

# ===== 2026-10-26: 模型按需加载 + 空闲卸载（主指挥决策: 本项目所有模型不常驻）=====
# 背景: v31.3 起本服务是「lifespan 启动即加载 + 永不卸载」(resident_mode: true),
#   实测常驻占显存, 而 SenseVoice 只是**回退**后端(7B GPU ASR 优先) ⇒ 大多数时间纯浪费。
# 现在: 启动不加载 → 首次 /transcribe 时按需加载 → 空闲 IDLE_UNLOAD_SEC 秒后自动卸载并归还显存。
# 代价: 空闲后的第一次转写多等一次加载(实测 model_load_time ≈ 19s)。
# 对调用方透明: app/voice/asr.py 的健康检查只看 /health 的 HTTP 200(不看 model_loaded),
#   转写请求超时是 600s ⇒ 19s 加载完全在预算内。
IDLE_UNLOAD_SEC = int(os.getenv("SENSEVOICE_IDLE_UNLOAD_SEC", "600"))
_model_lock = threading.Lock()   # 加载/卸载互斥, 避免并发请求重复加载或加载中被卸载
_active_requests = 0             # 正在推理的请求数; 卸载前必须为 0
_last_used_at: float = 0.0
# 2026-10-26: 「服务已就绪」标志 —— healthcheck 判它, **不判 model_loaded**
# (按需加载后模型常态不加载, 判 model_loaded 会让容器永远 unhealthy)。
_service_ready: bool = False


def _load_model_sync():
    """lifespan 同步加载 (在 executor 跑)。启动时 CUDA 不可用 → 自动降级 CPU"""
    global _model, _model_load_time, _current_device, _gpu_broken
    from funasr import AutoModel
    target = DEVICE
    try:
        print(f"[sensevoice] Loading {MODEL} on {target}...", flush=True)
        t0 = time.time()
        _model = AutoModel(model=MODEL, device=target, disable_update=True)
        _model_load_time = time.time() - t0
        print(f"[sensevoice] Loaded in {_model_load_time:.1f}s", flush=True)
        _current_device = target
        return
    except Exception as load_err:
        if target != "cuda":
            raise
        print(
            f"[sensevoice] CUDA 加载失败 ({load_err}), 降级 CPU 重新加载...", flush=True
        )
        _gpu_broken = True
        t0 = time.time()
        _model = AutoModel(model=MODEL, device="cpu", disable_update=True)
        _model_load_time = time.time() - t0
        _current_device = "cpu"
        print(f"[sensevoice] CPU 加载完成 ({_model_load_time:.1f}s)", flush=True)


def _reload_model_on_cpu_sync():
    """GPU 推理失败后的 CPU 重载 (同步, 在 executor 跑)"""
    global _model, _current_device, _gpu_broken, _model_load_time
    try:
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
    except Exception:
        pass
    from funasr import AutoModel
    # ASCII 标记行: watchdog 扫日志用 (中文在 PowerShell cp936 下会乱码, 匹配不可靠)
    print("[sensevoice] GPU-FALLBACK: switching model to CPU", flush=True)
    print("[sensevoice] 回退 CPU: 重新加载模型 ...", flush=True)
    t0 = time.time()
    _model = AutoModel(model=MODEL, device="cpu", disable_update=True)
    _model_load_time = time.time() - t0
    _current_device = "cpu"
    _gpu_broken = True
    print(f"[sensevoice] CPU 模型加载完成 ({_model_load_time:.1f}s)", flush=True)


def _unload_model_sync():
    """卸载模型并归还显存 (同步, 在 executor 跑)。2026-10-26 按需启动。"""
    global _model, _model_load_time, _last_used_at
    with _model_lock:
        if _model is None:
            return
        if _active_requests > 0:
            return  # 正在推理, 不动
        try:
            _model = None
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
            print("[sensevoice] IDLE-UNLOAD: model unloaded, VRAM released", flush=True)
        except Exception as e:  # noqa: BLE001 — 卸载失败不应拖垮服务
            print(f"[sensevoice] 卸载模型时出错(忽略): {e}", flush=True)
        finally:
            _model_load_time = 0
            _last_used_at = 0.0


async def _ensure_model_loaded_async():
    """按需加载模型 (并发安全): 已加载直接返回; 未加载则加锁加载一次。

    加锁 + 双检的意义: 多个请求同时到达时, 只有第一个真的加载, 其余等在同一把锁上,
    拿到的是同一个模型实例 (否则会重复吃一份显存)。
    """
    global _last_used_at
    if _model is not None:
        _last_used_at = time.time()
        return
    loop = asyncio.get_event_loop()

    def _load_with_lock():
        global _last_used_at
        with _model_lock:
            if _model is None:  # 双检: 等锁期间可能已被别的请求加载好了
                _load_model_sync()
            _last_used_at = time.time()

    await loop.run_in_executor(None, _load_with_lock)


def _idle_unload_loop():
    """后台线程: 空闲 IDLE_UNLOAD_SEC 秒后卸载模型, 归还显存。"""
    while True:
        time.sleep(15)
        if _model is None or _active_requests > 0:
            continue
        if IDLE_UNLOAD_SEC <= 0:
            continue
        if time.time() - _last_used_at > IDLE_UNLOAD_SEC:
            try:
                _unload_model_sync()  # 直接同步调用, 不绕 executor
            except Exception as e:  # noqa: BLE001
                print(f"[sensevoice] idle unload 失败(忽略): {e}", flush=True)


async def _infer_with_gpu_fallback(exec_fn):
    """执行推理; GPU 上失败且尚未回退过 → 重载 CPU 模型并重试一次。

    exec_fn: 同步 callable (闭包捕获本次推理参数), 返回推理结果。
    返回 (推理结果, 实际推理时使用的 device)。
    """
    loop = asyncio.get_event_loop()
    try:
        return await loop.run_in_executor(None, exec_fn), _current_device
    except Exception as e:
        if _current_device != "cuda":
            raise
        cuda_ok = None
        try:
            cuda_ok = torch.cuda.is_available()
        except Exception:
            pass
        print(
            f"[sensevoice] GPU 推理失败 (torch.cuda.is_available={cuda_ok}): "
            f"{type(e).__name__}: {e}",
            flush=True,
        )
        await loop.run_in_executor(None, _reload_model_on_cpu_sync)
        return await loop.run_in_executor(None, exec_fn), _current_device


def _get_gpu_memory_mib() -> int:
    """读取 GPU 当前显存占用 (MiB)"""
    try:
        result = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.used",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5,
        )
        return int(result.stdout.strip().split("\n")[0])
    except Exception:
        return 0


def _bytes_to_audio_array(audio_bytes: bytes) -> tuple:
    """
    任意格式音频 → (16kHz mono float32 numpy, duration_sec).
    复用 whisper_server.py:bytes_to_array 逻辑, 但返回 numpy array 而非 list.
    """
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp_in:
        tmp_in.write(audio_bytes)
        tmp_in_path = tmp_in.name
    tmp_out_path = tmp_in_path + ".16k.wav"
    try:
        # 转码: 任意格式 → 16kHz mono wav
        subprocess.run(
            ["ffmpeg", "-y", "-i", tmp_in_path,
             "-ar", "16000", "-ac", "1", "-f", "wav", tmp_out_path],
            check=True, capture_output=True,
        )
        import wave
        with wave.open(tmp_out_path, "rb") as wf:
            frames = wf.readframes(wf.getnframes())
            sample_rate = wf.getframerate()
            n_frames = wf.getnframes()
        audio_int16 = np.frombuffer(frames, dtype=np.int16)
        audio_float32 = audio_int16.astype(np.float32) / 32768.0
        duration_sec = n_frames / sample_rate
        return audio_float32, duration_sec
    finally:
        try:
            os.unlink(tmp_in_path)
            os.unlink(tmp_out_path)
        except OSError:
            pass


# SenseVoice 输出 tag 剥除 (内联, 不依赖 app.voice.asr_filters)
# 2026-06-30: sensevoice 容器是独立 Python 环境, 不能 import app 模块
# 内联逻辑: 剥除 <|zh|><|NEUTRAL|><|BGM|> 等 SenseVoice 输出标签
import re as _re
_BGM_TAGS = ["<|BGM|>", "<|Speech|>", "<|cry|>", "<|laugh|>", "<|sigh|>", "<|cough|>"]
_EMOTION_RE = _re.compile(r"<\|[a-z]+\|>", _re.IGNORECASE)


def _strip_all_tags(text: str) -> str:
    """剥除所有 SenseVoice 输出标签 (内联版)"""
    if not text:
        return text
    text = _EMOTION_RE.sub("", text)
    for tag in _BGM_TAGS:
        text = text.replace(tag, "")
    return text.strip()


@asynccontextmanager
async def lifespan(app: FastAPI):
    """2026-10-26: **不常驻** —— 启动时不加载模型, 由首次 /transcribe 按需加载,
    后台线程在空闲 IDLE_UNLOAD_SEC 秒后自动卸载并归还显存。
    (v31.3 起是「启动即加载 + 永不卸载」的常驻模式, 现按主指挥决策反转为按需启动。)
    """
    global _service_ready
    threading.Thread(target=_idle_unload_loop, daemon=True).start()
    _service_ready = True
    print(f"[sensevoice] lazy mode: 按需加载, 空闲 {IDLE_UNLOAD_SEC}s 自动卸载", flush=True)
    yield
    # 进程退出时 OS 自动回收 GPU 内存 (不再 del)


app = FastAPI(title="SenseVoice ASR Service", lifespan=lifespan)


@app.get("/health")
async def health():
    """健康检查: 模型状态 + GPU 显存 + GPU 健康自报告 (2026-09-18 新增)"""
    vram_mib = _get_gpu_memory_mib()
    try:
        cuda_available = bool(torch.cuda.is_available())
    except Exception:
        cuda_available = False
    return {
        # 2026-10-26: status 判据由「模型是否加载」改为「服务是否就绪」——
        #   按需加载后模型常态为 None, 继续报 "loading" 会与 docker ps 的 healthy 自相矛盾
        #   (类 20.220: 字段在说谎)。模型状态看 model_loaded 字段。
        "status": "healthy" if _service_ready else "starting",
        "model": MODEL,
        "device": DEVICE,
        "active_device": _current_device,
        "gpu_broken": _gpu_broken,
        "cuda_available": cuda_available,
        "model_loaded": _model is not None,
        # 2026-10-26: healthcheck 的判据(服务是否可应答), 与「模型此刻是否加载」分开
        "service_ready": _service_ready,
        "model_load_time_sec": round(_model_load_time, 1) if _model else None,
        "vram_mib": vram_mib,
        # 2026-10-26: 不常驻 —— 启动不加载, 首次请求按需加载, 空闲 SENSEVOICE_IDLE_UNLOAD_SEC 秒后自动卸载
        "resident_mode": False,
        "lazy_mode": True,
        "idle_unload_sec": IDLE_UNLOAD_SEC,
        "default_batch_size_s": DEFAULT_BATCH_SIZE_S,
        "chunk_duration_sec": CHUNK_DURATION_SEC,
        "long_audio_threshold_sec": LONG_AUDIO_THRESHOLD_SEC,
    }


@app.post("/transcribe")
async def transcribe(
    audio: UploadFile = File(...),
    language: str = Form("auto"),
    task: str = Form("transcribe"),
    batch_size_s: int = Form(DEFAULT_BATCH_SIZE_S),
):
    """
    主端点: 接收音频 → 转录 → 返回 Whisper 兼容 schema.

    路由策略 (2026-06-30 chunked 模式):
    - 短音频 (duration < LONG_AUDIO_THRESHOLD_SEC, 默认 5min): 单次 generate
    - 长音频 (duration >= 5min): 分块循环推理 (60s chunks, cache={})
    - 关键: 长音频直接单次推理会 OOM 28 GB peak, chunked 后 peak 1.11 GB

    Returns:
        {
            "text": "剥除 emotion tag 的纯文本",
            "raw_text": "原始输出 (含 <|zh|><|HAPPY|> 等标签)",
            "language": "zh",
            "language_probability": 0.95,
            "duration": 12.3,
            "segments": [{"start": 0.0, "end": 3.5, "text": "...", "no_speech_prob": null}],
            "_backend": "sensevoice",
            "_inference_mode": "single" | "chunked",
            "_n_chunks": 1 | 174
        }
    """
    # 2026-10-26: 模型按需加载 (原为 503 "Model not loaded yet")。
    # 调用方 (app/voice/asr.py) 只看 /health 的 HTTP 200, 转写超时 600s ⇒ 首次加载 ~19s 对它透明。
    await _ensure_model_loaded_async()
    global _active_requests
    _active_requests += 1
    try:

        # 读取音频
        audio_data = await audio.read()
        if len(audio_data) < 1024:
            raise HTTPException(status_code=400, detail="Audio too small (< 1KB)")

        # 转码
        try:
            audio_array, duration = _bytes_to_audio_array(audio_data)
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Audio decode failed: {e}")

        # FunASR inference (run in thread pool to avoid blocking event loop)
        t0 = time.time()

        # 【关键路由 2026-06-30】长音频自动走 chunked
        # 2026-09-18: 两路推理都包 _infer_with_gpu_fallback — GPU 上下文损坏时自动
        # 回退 CPU 重载并重试本次请求, 不再把 500 抛给调用方 (会议 253 事故防御)
        if duration >= LONG_AUDIO_THRESHOLD_SEC:
            # 长音频: 分块循环推理
            def _do_chunked():
                return _chunked_transcribe(audio_array, language, CHUNK_DURATION_SEC, batch_size_s)

            try:
                res, device_used = await _infer_with_gpu_fallback(_do_chunked)
                result, n_chunks = res
                inference_mode = "chunked"
            except Exception as e:
                raise HTTPException(status_code=500, detail=f"Chunked inference failed: {e}")
        else:
            # 短音频: 单次推理
            def _do_inference():
                return _model.generate(
                    input=audio_array,
                    language=language,
                    use_itn=True,
                    cache={},
                    batch_size_s=batch_size_s,
                )

            try:
                result, device_used = await _infer_with_gpu_fallback(_do_inference)
                n_chunks = 1
                inference_mode = "single"
            except Exception as e:
                raise HTTPException(status_code=500, detail=f"Inference failed: {e}")

        if device_used != DEVICE:
            print(f"[sensevoice] 本次推理实际使用 {device_used} (配置 {DEVICE})", flush=True)

        elapsed = time.time() - t0

        if not result:
            raise HTTPException(status_code=500, detail="Empty inference result")

        # FunASR 返回: [{"key": "...", "text": "<|zh|><|HAPPY|>...", ...}]
        raw_text = result[0].get("text", "")
        # 同时返回 raw_text (含 emotion tags, 给后端 7 层过滤用)
        # 和 text (供简单前端使用, 已剥 tag 但未过滤)
        # 注意: sensevoice 容器是独立 Python 环境, 不能 import app.voice.asr_filters
        # 用内联 _strip_all_tags (从 asr_filters.py 复制)
        clean_text = _strip_all_tags(raw_text)

        # 构造 Whisper 兼容的 segments 数组
        # FunASR 可能返回 sentence_info (按标点切分), 没有 no_speech_prob
        segments = []
        sentence_info = result[0].get("sentence_info", [])
        if sentence_info:
            for s in sentence_info:
                segments.append({
                    "start": s.get("start", 0) / 1000.0,  # ms → s
                    "end": s.get("end", 0) / 1000.0,
                    # 2026-12-05 修复: 旧实现写成 strip_all_tags(未导入的名字) ⇒
                    # 只要 FunASR 返回 sentence_info 就在这里 NameError ⇒ /transcribe 500。
                    # 同文件 398 行用的就是内联版 _strip_all_tags。
                    "text": _strip_all_tags(s.get("text", "")),
                    "no_speech_prob": None,  # SenseVoice 不提供
                })
        else:
            # 无 sentence_info 时, 单段
            segments.append({
                "start": 0.0,
                "end": duration,
                "text": clean_text,
                "no_speech_prob": None,
            })

        # 检测语种
        detected_lang = "zh"  # SenseVoice 不直接返回, 后续可解析 raw_text 的 <|zh|>
        if "<|zh|>" in raw_text:
            detected_lang = "zh"
        elif "<|en|>" in raw_text:
            detected_lang = "en"
        elif "<|yue|>" in raw_text:
            detected_lang = "yue"

        return JSONResponse({
            "text": clean_text,
            "raw_text": raw_text,  # 含 emotion/BGM tags, 供 7 层过滤使用
            "language": detected_lang,
            "language_probability": 0.95,
            "duration": duration,
            "segments": segments,
            "_backend": "sensevoice",  # debug 标记
            "_inference_mode": inference_mode,  # single | chunked
            "_n_chunks": n_chunks,
            "_inference_sec": round(elapsed, 3),
            "_rtf": round(elapsed / duration, 4) if duration > 0 else 0,
        })
    finally:
        _active_requests -= 1


def _chunked_transcribe(audio_array: np.ndarray, language: str, chunk_dur_sec: int, batch_size_s: int):
    """
    长音频分块循环推理 (2026-06-30 关键创新)

    根因: SenseVoice 内部把 input 一次性搬到 GPU tensor,
    30 min 音频 → 28 GB peak (超出 RTX 5090 32 GB 显存, OOM 风险)

    解法: 60s chunks 循环推理, 每次 cache={} 强制丢弃中间状态
    实测 (RTX 5090):
        - 5s 音频: 0.93 GB peak, 0.1s
        - 30 min: 1.11 GB peak, 2.0s
        - 3h (10417s): 1.11 GB peak, 10.7s, 45763 字输出

    Returns:
        (result, n_chunks): FunASR result 列表 + chunk 数量
    """
    chunk_samples = chunk_dur_sec * SAMPLE_RATE
    n_chunks = (len(audio_array) + chunk_samples - 1) // chunk_samples
    n_chunks = max(n_chunks, 1)

    print(f"[sensevoice] chunked 推理: {len(audio_array)} samples → {n_chunks} chunks × {chunk_dur_sec}s", flush=True)

    all_texts = []
    all_sentence_info = []

    for i in range(n_chunks):
        start = i * chunk_samples
        end = min(start + chunk_samples, len(audio_array))
        chunk = audio_array[start:end]

        result = _model.generate(
            input=chunk,
            language=language,
            use_itn=True,
            cache={},  # 关键: 不累积中间状态
            batch_size_s=batch_size_s,
        )

        if result:
            chunk_text = result[0].get("text", "")
            all_texts.append(chunk_text)
            # 累积 sentence_info, 时间戳需要加上 chunk offset
            chunk_sentence_info = result[0].get("sentence_info", []) or []
            for s in chunk_sentence_info:
                # s["start"] / s["end"] 单位是 ms, 加上 chunk 起始 ms
                offset_ms = (start / SAMPLE_RATE) * 1000.0
                s_shifted = dict(s)
                s_shifted["start"] = s.get("start", 0) + int(offset_ms)
                s_shifted["end"] = s.get("end", 0) + int(offset_ms)
                all_sentence_info.append(s_shifted)

        # 每 chunk 显式释放 GPU 缓存
        if torch.cuda.is_available():
            torch.cuda.empty_cache()

    # 拼接所有 chunk 结果
    combined_text = "".join(all_texts)
    combined_result = [{
        "key": "chunked_combined",
        "text": combined_text,
        "sentence_info": all_sentence_info,
    }]

    return combined_result, n_chunks


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8003)