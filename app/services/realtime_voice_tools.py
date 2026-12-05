# -*- coding: utf-8 -*-
"""实时语音的工具桥接 —— 把 Qwen 的 function_call 接到现有 Agent 工具层

设计要点：
1. **复用** `app/agent/tool_registry.py` 的 TOOL_REGISTRY / dispatch_tool，
   业务逻辑一行不重写。
2. schema 格式转换：Anthropic 用 `input_schema`，Qwen 要 OpenAI 风格
   `function.parameters`。
3. **同音字容错**：实测 3 次里 2 次把「杜同贺」听成「杜桐鹤」「杜同鹤」。
   本项目没有 pypinyin 依赖（加依赖要重建镜像），改用更稳的办法：
   **把成员名单注入 instructions**，让模型在调用工具前自己把同音字对到正确姓名。
   36 个名字约 150 token，成本可忽略。
4. 只暴露白名单工具（配置项 REALTIME_VOICE_TOOLS），长任务/多轮音频工具不暴露。
"""
from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.tool_registry import TOOL_REGISTRY, ToolContext, dispatch_tool
from app.config import settings

# ⚠️ 必须 import 工具包，否则 TOOL_REGISTRY 是空的（注册靠 @tool 装饰器在 import 时执行）
import app.agent.tools  # noqa: F401

logger = logging.getLogger("microbubble.realtime_voice")


def allowed_tool_names() -> set[str]:
    raw = (settings.REALTIME_VOICE_TOOLS or "").strip()
    if not raw:
        return set()
    return {n.strip() for n in raw.split(",") if n.strip()}


def _inline_refs(node, defs: dict, depth: int = 0):
    """把 JSON Schema 里的 $ref 就地展开成实际定义

    ⚠️ Qwen 的 tools 不接受 `$defs` + `$ref`（实测报
       PROTOCOL_ERROR Model did not apply requested session configuration），
       而 Pydantic 对嵌套模型正是生成这个形状 —— 必须内联。
    """
    if depth > 8:  # 防递归爆栈
        return {}
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/$defs/"):
            target = defs.get(ref[len("#/$defs/"):])
            if isinstance(target, dict):
                merged = _inline_refs(target, defs, depth + 1)
                # $ref 同级的其它键（如 description）覆盖被引用定义
                for k, v in node.items():
                    if k != "$ref":
                        merged[k] = _inline_refs(v, defs, depth + 1)
                return merged
        return {k: _inline_refs(v, defs, depth + 1)
                for k, v in node.items() if k not in ("$defs", "definitions")}
    if isinstance(node, list):
        return [_inline_refs(x, defs, depth + 1) for x in node]
    return node


def _sanitize_schema(schema: dict) -> dict:
    """展开 $ref 并去掉 Qwen 不认的键"""
    defs = {}
    if isinstance(schema, dict):
        defs.update(schema.get("$defs") or {})
        defs.update(schema.get("definitions") or {})
    cleaned = _inline_refs(schema, defs)
    if not isinstance(cleaned, dict):
        return {"type": "object", "properties": {}}
    # 顶层必须是 object
    if cleaned.get("type") != "object":
        cleaned = {"type": "object", "properties": cleaned.get("properties") or {}}
    cleaned.pop("title", None)
    return cleaned


def build_qwen_tools() -> list[dict]:
    """把注册表里的工具转成 Qwen 的 tools 格式（OpenAI 风格）

    Anthropic: {"name": ..., "description": ..., "input_schema": {...}}
    Qwen:      {"type": "function", "function": {"name":..., "description":..., "parameters": {...}}}

    ⚠️ 必须 `_sanitize_schema` —— Pydantic 的嵌套模型会生成 `$defs`/`$ref`，
       Qwen 直接拒收整个 session.update。
    """
    allowed = allowed_tool_names()
    if not allowed:
        return []
    out: list[dict] = []
    for name, td in TOOL_REGISTRY.items():
        if name not in allowed:
            continue
        schema = td.to_anthropic_schema()
        params = _sanitize_schema(schema.get("input_schema") or {})
        out.append({
            "type": "function",
            "function": {
                "name": schema["name"],
                "description": schema.get("description") or "",
                "parameters": params,
            },
        })
    return out


async def load_member_names(db: AsyncSession) -> list[str]:
    """取活跃成员姓名，用于注入 instructions 做同音字消歧"""
    from app.models.member import Member

    try:
        rows = await db.execute(
            select(Member.name).where(Member.is_active.is_(True)).order_by(Member.name)
        )
        return [r[0] for r in rows.all() if r[0]]
    except Exception as e:  # noqa: BLE001 — 拿不到名单不该让语音不可用
        logger.warning("[realtime_voice] 读取成员名单失败: %s", e)
        return []


def build_instructions(
    member_names: list[str],
    meeting_context: str = "",
    now: Optional[datetime] = None,
) -> str:
    """构造 system instructions

    ⚠️ 成员名单不是可选项 —— 实测语音识别会把「杜同贺」听成「杜桐鹤」，
       不给出正确名单模型就会拿错字去查，查不到就编。

    ⚠️ **当前日期也必须注入** —— 实测不注入时，模型以为今天是 2026-05-18，
       用户问「上周组会」它就去查 5 月的记录，完全查不到。
    """
    # 2026-12-05 修复: 注解写的是 "datetime" 字符串, 但模块**从未 import datetime**
    # ⇒ 任何调用方(以及 get_type_hints / 文档生成)解析注解都会 NameError。
    # 本仓有 from __future__ import annotations, 注解本是惰性的, 但名字必须存在。
    now = now or datetime.now()
    weekday = "一二三四五六日"[now.weekday()]
    parts = [
        "你是课题组助手「小气」，通过语音与用户实时对话。",
        "",
        "【当前时间】",
        f"{now.strftime('%Y年%m月%d日')} 星期{weekday}",
        "用户说「上周」「最近」「昨天」等相对时间时，必须以这个时间为基准换算成具体日期。",
        "",
        "【重要规则】",
        "1. 用户问任务、会议、成员、知识库内容时，**必须调用工具查询真实数据**，"
        "绝不允许凭记忆或猜测回答。",
        "2. 查不到就直说「没有查到」，不要编造。",
        "3. 回答要口语化、简短（不超过 3 句话），因为是语音播报。",
        "4. 不要输出 Markdown 标记（**、#、- 等），语音念不出来。",
        "5. 会议标题多为「YYYY-MM-DD 组会」格式，按关键词查时用「组会」即可，"
        "不要自己编日期范围。",
    ]
    if member_names:
        parts += [
            "",
            "【课题组成员名单】（语音识别可能有同音字错误，请对照此名单纠正后再调用工具）",
            "、".join(member_names),
        ]
    if meeting_context:
        parts += ["", "【当前会议上下文】", meeting_context]
    return "\n".join(parts)


async def execute_tool_call(
    name: str,
    raw_args: str,
    db: AsyncSession,
    user_id: int,
) -> str:
    """执行一次工具调用，返回 JSON 字符串供回传上游

    ⚠️ 失败也要回传（不能静默吞掉）—— 否则模型会一直等，
       只能靠填充语糊弄用户，看起来像"正在查询"实则永远查不到。
    """
    allowed = allowed_tool_names()
    if name not in allowed:
        logger.warning("[realtime_voice] 工具 %s 不在白名单，拒绝", name)
        return json.dumps(
            {"error": f"工具 {name} 未对语音开放"}, ensure_ascii=False)

    try:
        args = json.loads(raw_args) if raw_args and raw_args.strip() else {}
    except json.JSONDecodeError:
        return json.dumps({"error": f"参数解析失败: {raw_args[:100]}"}, ensure_ascii=False)

    if not isinstance(args, dict):
        return json.dumps({"error": "参数必须是对象"}, ensure_ascii=False)

    ctx = ToolContext(db=db, user_id=user_id)
    try:
        result = await dispatch_tool(name, args, ctx)
    except Exception as e:  # noqa: BLE001 — 工具异常要回传给模型，不能中断会话
        logger.exception("[realtime_voice] 工具 %s 执行异常", name)
        return json.dumps({"error": f"{type(e).__name__}: {e}"}, ensure_ascii=False)

    # 结果可能很大（如完整转录），截断防止撑爆上游上下文
    text = json.dumps(result, ensure_ascii=False, default=str)
    if len(text) > 6000:
        text = text[:6000] + '…（结果过长已截断，如需更多请缩小查询范围）'
    logger.info("[realtime_voice] 工具 %s 完成，返回 %d 字符", name, len(text))
    return text
