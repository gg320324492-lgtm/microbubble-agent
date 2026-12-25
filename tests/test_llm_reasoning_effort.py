"""LLMClient openai_compat reasoning_effort 透传与回退（2026-12-25）。

背景：
- 生产走 LLM_BACKEND=openai_compat，旧代码把 thinking={'type':'disabled'} 丢掉；
- MiniMax 官方拒绝 reasoning_effort='none'（400 code 2013 requires adaptive thinking），
  而本机 Magpie 网关可以关思考，两者不能互相假设。
- 因此设计为：默认不传 reasoning_effort（零行为变化），显式/配置指定才传；
  若端点拒绝（400 2013 等），自动剥掉参数重试一次，保证任何后端不炸。
"""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock


def _noop_trace(client, *args, **kwargs):
    return MagicMock()

import pytest

from app.core.llm import LLMClient


def _ok_resp():
    content = json.dumps({"summary": "测试摘要", "key_points": ["【王】测试"], "decisions": []}, ensure_ascii=False)
    return SimpleNamespace(
        id="chatcmpl-test",
        choices=[SimpleNamespace(message=SimpleNamespace(role="assistant", content=content), finish_reason="stop")],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=20, total_tokens=30),
    )


@pytest.mark.asyncio
async def test_default_does_not_send_reasoning_effort(monkeypatch):
    monkeypatch.setattr("app.config.settings.LLM_OPENAI_COMPAT_REASONING_EFFORT", "")
    client = LLMClient.__new__(LLMClient)
    client._trace_call = lambda *a, **k: _noop_trace(client, *a, **k)
    client._report_usage = lambda *a, **k: None
    client.backend = "openai_compat"
    client.models = ["test-model"]
    create = AsyncMock(return_value=_ok_resp())
    client.openai_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))

    await client.complete([{"role": "user", "content": "hi"}])
    assert create.await_count == 1
    assert "extra_body" not in create.await_args.kwargs or "reasoning_effort" not in create.await_args.kwargs["extra_body"]


@pytest.mark.asyncio
async def test_explicit_reasoning_effort_passed_in_extra_body(monkeypatch):
    monkeypatch.setattr("app.config.settings.LLM_OPENAI_COMPAT_REASONING_EFFORT", "")
    client = LLMClient.__new__(LLMClient)
    client._trace_call = lambda *a, **k: _noop_trace(client, *a, **k)
    client._report_usage = lambda *a, **k: None
    client.backend = "openai_compat"
    client.models = ["test-model"]
    create = AsyncMock(return_value=_ok_resp())
    client.openai_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))

    await client.complete([{"role": "user", "content": "hi"}], reasoning_effort="minimal")
    assert create.await_count == 1
    assert create.await_args.kwargs["extra_body"]["reasoning_effort"] == "minimal"


@pytest.mark.asyncio
async def test_rejected_effort_falls_back_without_param(monkeypatch):
    monkeypatch.setattr("app.config.settings.LLM_OPENAI_COMPAT_REASONING_EFFORT", "")
    client = LLMClient.__new__(LLMClient)
    client._trace_call = lambda *a, **k: _noop_trace(client, *a, **k)
    client._report_usage = lambda *a, **k: None
    client.backend = "openai_compat"
    client.models = ["test-model"]
    bad = Exception('Error code: 400 - invalid params, model "X" requires adaptive thinking; reasoning effort none is not allowed (2013)')
    create = AsyncMock(side_effect=[bad, _ok_resp()])
    client.openai_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))

    resp = await client.complete([{"role": "user", "content": "hi"}], reasoning_effort="none")
    assert create.await_count == 2
    assert create.await_args_list[0].kwargs["extra_body"]["reasoning_effort"] == "none"
    assert "extra_body" not in create.await_args_list[1].kwargs
    assert resp is not None
