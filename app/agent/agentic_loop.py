"""Agentic Loop — 真正的多轮工具循环 + 流式综合 + Reflection（方案 C Stage 1）

设计要点：
- 5 阶段：tool loop → synthesis stream → critique → retry → done
- 跨进程安全（铁律 1）：所有外部 IO 通过 ctx 注入，模块顶部不创建 client
- 悬空 tool_use 防御（铁律 4）：max_rounds 触发或 CancelledError 时 sanitize
- SSE delta 语义铁律：每事件类型 yield 时都标注 [increment]/[snapshot]

事件流顺序：
1. [snapshot] tool_use / tool_result / tool_compressed (循环 N 轮)
2. [snapshot] synthesis_start
3. [increment] text_delta (流式输出)
4. [snapshot] rich_block
5. [snapshot] critique (含 score)
6. [snapshot] retry (如 score < 阈值)
7. [increment] text_delta (重试输出，前端必须先清空 content)
8. [snapshot] done
"""

import asyncio
import json
import logging
import re
import time
from typing import Any, AsyncIterator, Optional

from app.agent.critic import (
    CritiqueResult,
    critique_response,
    critique_to_sse_event,
    inject_suggestion_to_system,
    should_retry,
)
from app.agent.intent_classifier import IntentCategory, IntentResult
from app.agent.protocol import RichBlock, StreamEvent

# 2026-11-04: fast 模式下「必须查真实数据」才答得对的**只读**意图。
# 刻意**不含**:
#   - EXECUTE_ACTION (写操作): fast 原本从没有写库能力, 放行等于悄悄给用户
#     新增一条写路径。本次要修的是「答案没数据」, 不是「fast 不能写」——
#     写操作仍由 balanced/deep 承担, 不在灰度里顺手改变权限面。
#   - CASUAL_CHAT / FOLLOW_UP: 闲聊/续讲调工具 = 当年 930 行注释说的「误调」;
#   - EXPLAIN_CONCEPT: 解释概念靠模型自身知识即可, 不值得多付一次工具往返;
#   - TEAM_OVERVIEW: 它有自己的 Phase 0 三件套强制派发 (skip_plan_step=True
#     时本来就不执行), 放进来会在 fast 下额外起一轮, 改变既有语义。
_FAST_DATA_INTENTS = frozenset({
    IntentCategory.DATA_QUERY,        # 任务/会议/统计列表
    IntentCategory.RECOMMEND_PERSON,  # 找人
    IntentCategory.SEARCH_INFO,       # 找资料/文献
})
from app.agent.result_compressor import (
    CompressionResult,
    compression_to_sse_event,
    compress_tool_result,
    inject_compressed_to_messages,
)
from app.agent.tool_registry import (
    TOOL_REGISTRY,
    ToolContext,
    ToolNotFoundError,
    dispatch_tool,
    get_all_tool_schemas,
    has_successful_write,
)
from app.config import settings
from app.core.llm import LLMClient
# 2026-07-02 Phase I.3 取证 hook
from app.agent.llm_input_dumper import maybe_dump

logger = logging.getLogger("microbubble.agent.agentic_loop")


def _sanitize_pending_tool_uses(messages: list[dict], reason: str = "max_rounds_reached") -> int:
    """扫描 messages，给悬空的 tool_use 追加哨兵 tool_result

    返回被 sanitize 的 tool_use 数量
    必须在调 LLM 前调（否则下次 Anthropic API 报 400）
    """
    # 收集所有已出现的 tool_use id
    pending_ids: set[str] = set()
    for msg in messages:
        if msg.get("role") != "assistant":
            continue
        content = msg.get("content", [])
        if isinstance(content, str):
            continue
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                pending_ids.add(block.get("id", ""))

    # 收集所有已出现的 tool_result id
    closed_ids: set[str] = set()
    for msg in messages:
        if msg.get("role") != "user":
            continue
        content = msg.get("content", [])
        if isinstance(content, str):
            continue
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                closed_ids.add(block.get("tool_use_id", ""))

    # 找到悬空的 id
    dangling = pending_ids - closed_ids
    if not dangling:
        return 0

    # 追加哨兵 tool_result 到 messages
    sentinel_results = [
        {
            "type": "tool_result",
            "tool_use_id": tu_id,
            "content": f"[strange close: {reason}]",
        }
        for tu_id in dangling
    ]
    messages.append({"role": "user", "content": sentinel_results})
    logger.warning(f"sanitize_pending_tool_uses: {len(dangling)} dangling (reason={reason})")
    return len(dangling)


def _normalize_fake_tool_input(name: str, input_dict: dict) -> dict:
    """2026-06-14 收官：fake tool_call 参数名 alias 解析

    模型 fake 输出时常把字段名写错（如 get_member_profile 的 member_name 写成 name），
    这里通过工具的 Pydantic schema 反查，自动 alias 匹配：
    - 输入 "name" → 找 schema 里第一个 str 字段（典型如 member_name / task_name / project_name）
    - 输入 "query" → 找 schema 里第一个非 id 字段
    - 输入 "id" → 找 schema 里 ID 字段
    - 输入其他未声明字段 → 保留（让 Pydantic 报错暴露给模型看）

    W83 B-1 P1-4: 不再静默吞错 (except 返回 input_dict 含 LLM 幻想字段).
    TOOL_REGISTRY 找不到工具 → return 之前打 warning (让上层知道工具被调用但未注册).
    其他异常 → return **带 known_fields 过滤的 safe_copy**, 避免 LLM 幻想字段污染 Pydantic.
    """
    if not input_dict:
        return input_dict
    try:
        from app.agent.tool_registry import TOOL_REGISTRY
        td = TOOL_REGISTRY.get(name)
        if not td or not td.input_model:
            # W83 B-1 P1-4: 工具未注册, 不静默 — 打 warning 暴露给监控,
            # 让上层知道"fake tool 被调用但 TOOL_REGISTRY 里没有它".
            # 但仍 return 原 input_dict (Pydantic 会在 endpoint 入口报 unexpected field
            # → 给模型显式错误信号, 比静默吞更有用).
            logger.warning(
                "_normalize_fake_tool_input: tool=%s not in TOOL_REGISTRY (fake call?), returning raw input_dict",
                name,
            )
            return input_dict
        # 拿到 Pydantic schema 字段列表
        schema_fields = td.input_model.model_fields
        # 收集"明显是 id 字段"和"明显是 name 字段"
        id_fields = {fn for fn in schema_fields if fn == "id" or fn.endswith("_id")}
        name_fields = [fn for fn in schema_fields if "name" in fn.lower()]
        # 通用 alias 规则
        alias_map = {}
        if "name" in input_dict:
            # 优先匹配 _name 后缀的（如 member_name / task_name），其次是单 name
            target = None
            for nf in name_fields:
                if nf != "name":  # 跳过 "name" 本身（如果有）
                    target = nf
                    break
            if target is None and "name" in schema_fields:
                target = "name"
            if target:
                alias_map["name"] = target
        if "query" in input_dict and "query" not in schema_fields:
            # 找一个最像的字段（通常是 keyword / search_text）
            for cand in ("keyword", "search_text", "text", "q"):
                if cand in schema_fields:
                    alias_map["query"] = cand
                    break
        # 应用 alias
        result = dict(input_dict)
        for old_key, new_key in alias_map.items():
            if old_key in result and new_key not in result:
                result[new_key] = result.pop(old_key)
        # 过滤掉 schema 里不存在的字段（避免 Pydantic 报 unexpected field）
        known_fields = set(schema_fields.keys())
        result = {k: v for k, v in result.items() if k in known_fields}
        return result
    except Exception as e:
        # W83 B-1 P1-4: 不再静默 return input_dict (含 LLM 幻想字段 → Pydantic 报
        # unexpected field → 暴露给模型但污染本轮 messages).
        # 改为: 打 error + 过滤掉所有非 known_fields (safe fallback),
        # 让 LLM 看到"字段被剥离"的显式错误 (而不是 silent bypass).
        logger.error(
            "_normalize_fake_tool_input(%s) failed: %s, falling back to known_fields-only copy",
            name, e, exc_info=True,
        )
        # fallback: 用最宽松 known_fields 过滤 (空 schema 时不过滤)
        try:
            from app.agent.tool_registry import TOOL_REGISTRY
            td = TOOL_REGISTRY.get(name)
            if td and td.input_model:
                known_fields = set(td.input_model.model_fields.keys())
                return {k: v for k, v in input_dict.items() if k in known_fields}
        except Exception:
            pass
        # 真没救 (工具未注册 + alias 失败) → 返空 dict (Pydantic 必报"缺少必填字段",
        # 暴露给模型它字段名错得离谱, 比静默 bypass 让它继续编造更好)
        return {}


def _build_plan_step_input(tool_name: str, intent, messages: list[dict]) -> dict:
    """Phase 0: 基于 intent.keywords 智能补全 tool input (#041)

    规则 (按优先级):
    1. 工具无必填字段 → {}
    2. 工具有必填 query 类字段 (query / keyword / search_text / q / text / search) → intent.keywords[0] 或 _last_user_text(messages)
    3. 工具有必填 name 类字段 → intent.keywords[0] (允许 None 让 Pydantic 报错暴露给前端)
    4. 其他必填字段 → {} (让 Pydantic 报错, 优雅降级, 不假数据)

    设计原则:
    - 不假数据: 宁可 Pydantic 报错让前端看到 status=error, 也不要 LLM 凭"想当然"填假值
    - 不读 ctx 注入字段: user_id / ctx 是 dispatcher 自动注入, 不能出现在 input 里
    """
    from app.agent.tool_registry import TOOL_REGISTRY

    td = TOOL_REGISTRY.get(tool_name)
    if not td:
        return {}
    fields = td.input_model.model_fields
    required_fields = [
        fname for fname, finfo in fields.items()
        if finfo.is_required() and fname not in {"user_id", "ctx"}
    ]
    if not required_fields:
        return {}

    query_field_names = {"query", "keyword", "search_text", "q", "text", "search"}
    name_field_names = {"name", "member_name", "task_name", "formula_name"}

    # 优先用 keywords[0], fallback _last_user_text (前 50 字符)
    keyword = (
        intent.keywords[0] if intent.keywords else _last_user_text(messages)[:50]
    )

    for rf in required_fields:
        if rf in query_field_names:
            return {rf: keyword}
        if rf in name_field_names:
            return {rf: keyword}
        # 其他必填字段返回空 (让 Pydantic 报错)
        return {}
    return {}


# 概念问 3 域 → 3 tool 硬下限 (#042 - 2026-06-28 chat agent 架构级集成; 2026-09-13 公式域随公式计算功能移除)
# 对齐 prompts.py _CROSS_DOMAIN_SYNTHESIS_SECTION 章节顺序 (知识 → 假设 → 成员)
# 与 #086 prompt 软规则协同: prompt 让 LLM 写"3 域综合", 代码保证 context 全
CONCEPT_DOMAIN_TOOLS: tuple[str, ...] = (
    "search_knowledge",   # 知识域
    "list_hypotheses",    # 假设域
    "query_members",      # 成员域
)


def _expand_concept_to_four_domain(planned: list[str]) -> list[str]:
    """explain_concept 域代码强制 fan-out (#042; 2026-09-13 公式域移除后为 3 域, 函数名保留历史)

    规则:
      1. 保留 planned 原顺序 + 原 tool (不删 LLM 已 planned 的, 包括非域 tool)
      2. 追加缺失的域 tool, 按 CONCEPT_DOMAIN_TOOLS 顺序补
      3. P2-3 fix (2026-07-08): 截断时**优先保留域 tool**, 非域被砍.
         之前实现: 简单 slice [:MAX], 当 LLM planned 6 个工具时按原顺序砍第 6 个,
         可能砍掉 query_members (域工具) 而保留 LLM 最后选的 get_meeting_transcript.
         修复: 域工具永远在结果前部, 截断时优先保留.
      4. 返回新 list (不修改原参数)

    示例:
      planned=['search_knowledge']
        → 域前移: [search_k, list_h, query_m] = 3
      planned=['search_knowledge', 'get_meeting_transcript']
        → 域前移: [list_h, query_m, search_k, get_meeting_transcript] = 4 (get_meeting 在尾)
      planned=['a', 'b', 'c', 'd', 'e', 'f'] (6 个非域)
        → 域前移: [search_k, list_h, query_m, a] = 4 (b/c/d/e/f 砍, 域全保)

    不变量:
      - len(result) ≤ AGENT_PLAN_STEP_MAX
      - **域 tool 全部保留** (除非 LLM 已 planned 5+ 个域 tool)
      - 原 planned 中非域 tool 优先被砍 (域优先)
    """
    planned_set = set(planned)
    expanded = list(planned)
    for tool in CONCEPT_DOMAIN_TOOLS:
        if tool not in planned_set:
            expanded.append(tool)
    # P2-3 fix: 把域工具移到前部, LLM planned 的非域保留在尾部 (按 LLM 顺序).
    # 截断 [:MAX] 时优先保留前部 (域), 尾部非域被砍.
    four_domain = [t for t in expanded if t in CONCEPT_DOMAIN_TOOLS]
    others = [t for t in expanded if t not in CONCEPT_DOMAIN_TOOLS]
    return (four_domain + others)[: settings.AGENT_PLAN_STEP_MAX]


def _extract_tool_uses(response) -> list[dict]:
    """从 LLM 响应中提取 tool_use 列表

    2026-06-14 收官: 双路径解析
    - 路径 A: 原生 tool_use blocks (代理正确转发 tools 参数时)
    - 路径 B: 模型在 content 里 fake 输出 XML 格式 (代理吞掉 tools 参数时) —
      解析 <function_calls>/<tool_call> 等多种格式, 转成 tool_use 走后续流程

    2026-07-02 Phase I.0 backend dispatch 修复: 兼容 Pydantic model (anthropic)
    + dict (openai_compat via openai_response_to_anthropic_message) 两种返回类型
    """
    tool_uses = []
    # 兼容 Pydantic model + dict 两种返回
    def _block_get(block, key, default=None):
        if isinstance(block, dict):
            return block.get(key, default)
        return getattr(block, key, default)

    content = _block_get(response, "content", []) or []
    # 路径 A: 原生 tool_use blocks
    for block in content:
        if _block_get(block, "type") == "tool_use":
            tool_uses.append({
                "id": _block_get(block, "id", ""),
                "name": _block_get(block, "name", ""),
                "input": _block_get(block, "input", {}) or {},
            })
    if tool_uses:
        return tool_uses

    # 路径 B: 从 text block 里解析 fake tool_call XML
    text_parts = []
    for block in content:
        block_text = _block_get(block, "text", "")
        if block_text:
            text_parts.append(block_text)
    if not text_parts:
        return tool_uses
    full_text = "\n".join(text_parts)
    return _parse_fake_tool_calls(full_text)


def _parse_fake_tool_calls(text: str) -> list[dict]:
    """2026-06-14 收官：解析 LLM 在 content 里 fake 输出的 tool_call 文本

    背景：CLAUDE_BASE_URL 走代理时，代理不转发 tools 参数（实测），
    导致模型收到 prompt 看不到 tools 列表，只能在 content 里用 XML 文本
    "模拟"工具调用。常见格式有 4 种：

    格式 1（Mistral/Qwen）：<tool_call>{"name": "foo", "arguments": {"k": "v"}}</tool_call>
    格式 2（Anthropic legacy）：<function_calls><invoke name="foo"><k>v</k></invoke></function_calls>
    格式 3（单行简化）：<function=foo><parameter=k>v</parameter></function>
    格式 4（裸 JSON）：{"name": "foo", "arguments": {"k": "v"}}（单行紧跟 ```json fence）

    返回：tool_use 列表，每个含 id (UUID 伪生成) / name / input
    """
    import re
    import uuid as _uuid

    fake_uses = []

    # 格式 1：<tool_call>{...}</tool_call>
    pattern1 = re.compile(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", re.DOTALL)
    for m in pattern1.finditer(text):
        try:
            data = json.loads(m.group(1))
            name = data.get("name") or data.get("function") or data.get("tool")
            args = data.get("arguments") or data.get("parameters") or data.get("input") or {}
            if name:
                fake_uses.append({
                    "id": f"toolu_fake_{_uuid.uuid4().hex[:12]}",
                    "name": name,
                    "input": args if isinstance(args, dict) else {},
                })
        except (json.JSONDecodeError, AttributeError):
            continue

    # 格式 4：裸 JSON {name, arguments} 在 ```json fence 里
    if not fake_uses:
        pattern4 = re.compile(r"```(?:json)?\s*(\{[^{}]*\"(?:name|function|tool)\"[^{}]*\})\s*```", re.DOTALL)
        for m in pattern4.finditer(text):
            try:
                data = json.loads(m.group(1))
                name = data.get("name") or data.get("function") or data.get("tool")
                args = data.get("arguments") or data.get("parameters") or data.get("input") or {}
                if name:
                    fake_uses.append({
                        "id": f"toolu_fake_{_uuid.uuid4().hex[:12]}",
                        "name": name,
                        "input": args if isinstance(args, dict) else {},
                    })
            except json.JSONDecodeError:
                continue

    # 格式 2：<function_calls><invoke name="foo"><k>v</k></invoke></function_calls>
    if not fake_uses:
        pattern2 = re.compile(
            r"<function_calls?\s*>(.*?)</function_calls?\s*>", re.DOTALL
        )
        for fc in pattern2.finditer(text):
            inner = fc.group(1)
            # 单个 invoke 块
            for inv in re.finditer(
                r'<invoke\s+name\s*=\s*["\']([^"\']+)["\']\s*>(.*?)</invoke>',
                inner, re.DOTALL,
            ):
                name = inv.group(1).strip()
                args = _parse_xml_params(inv.group(2))
                fake_uses.append({
                    "id": f"toolu_fake_{_uuid.uuid4().hex[:12]}",
                    "name": name,
                    "input": args,
                })

    # 格式 3：<function=foo><parameter=k>v</parameter></function>（最常见的简化版）
    if not fake_uses:
        pattern3 = re.compile(
            r"<function\s*=\s*([^>\s]+)\s*>(.*?)</function\s*>", re.DOTALL
        )
        for fn in pattern3.finditer(text):
            name = fn.group(1).strip()
            args = _parse_xml_params(fn.group(2))
            fake_uses.append({
                "id": f"toolu_fake_{_uuid.uuid4().hex[:12]}",
                "name": name,
                "input": args,
            })

    # 格式 5（2026-06-14 收官 v5）：<tool_call><function=...><parameter=...>v</parameter></function></tool_call>
    # 混合格式 — LLM 实际最常用。<tool_call> fence 包着 <function=...> XML 体。
    if not fake_uses:
        pattern5 = re.compile(
            r"<tool_call>\s*<function\s*=\s*([^>\s]+)\s*>(.*?)</function\s*>\s*</tool_call>",
            re.DOTALL,
        )
        for fn in pattern5.finditer(text):
            name = fn.group(1).strip()
            args = _parse_xml_params(fn.group(2))
            fake_uses.append({
                "id": f"toolu_fake_{_uuid.uuid4().hex[:12]}",
                "name": name,
                "input": args,
            })

    if fake_uses:
        # Schema-aware 参数名 alias 解析（防模型写错字段名）
        normalized = []
        for u in fake_uses:
            u["input"] = _normalize_fake_tool_input(u["name"], u["input"])
            normalized.append(u)
        fake_uses = normalized
        logger.info(
            f"_parse_fake_tool_calls: recovered {len(fake_uses)} fake tool call(s) "
            f"from content (proxy likely stripped tools param): "
            f"{[u['name'] for u in fake_uses]}"
        )
    return fake_uses


def _strip_fake_tool_calls(text: str) -> str:
    """2026-06-14 收官：把 LLM 在 content 里写的 fake tool_call XML 全部清掉

    防狼：即使 Phase 1 已经 fake → real，Phase 2 synthesis 模型可能再次写出
    这种 XML（因为它在 prompt 里学会了这种格式），要剥掉不让用户看到。

    2026-06-14 v5 收官：加 <tool_call><function=...>...</function></tool_call> 混合格式
    """
    import re
    # 5 种格式的剥除（与 _parse_fake_tool_calls 镜像）
    # 格式 5：<tool_call><function=...><parameter=...>v</parameter></function></tool_call>
    text = re.sub(
        r"<tool_call>\s*<function\s*=[^>]+>.*?</function\s*>\s*</tool_call>",
        "", text, flags=re.DOTALL,
    )
    # 格式 1：<tool_call>{...}</tool_call>
    text = re.sub(r"<tool_call>\s*\{.*?\}\s*</tool_call>", "", text, flags=re.DOTALL)
    # 格式 2：<function_calls>...</function_calls>
    text = re.sub(r"<function_calls?\s*>.*?</function_calls?\s*>", "", text, flags=re.DOTALL)
    # 格式 3：<function=...>...</function> 单独出现
    text = re.sub(r"<function\s*=[^>]+>.*?</function\s*>", "", text, flags=re.DOTALL)
    # 格式 4：```json {name, ...} ```
    text = re.sub(r"```(?:json)?\s*\{[^{}]*\"(?:name|function|tool)\"[^{}]*\}\s*```", "", text, flags=re.DOTALL)
    # 清理残留空行
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


# 元话语前缀模式（2026-06-15 修复，防御 LLM 在正文里写 thinking 独白）
_META_PREFIX_PATTERNS = [
    r"我需要[把将按]?",  # "我需要介绍..." / "我将..." / "我需要按..."
    r"我应该[把将]?",
    r"我会[把将]?",
    r"我要[把将]?",
    r"我先[来按]?",
    r"用户问的?[是什]?",
    r"用户想知道",
    r"用户可能想[要知道]?",
    r"开始回答吧",
    r"现在我需要",
    r"现在让我",
    r"现在[，,]我来",
    r"那么[，,]",
    r"好的[，,。 ]?我来回答",
    r"好的[，,。 ]?让我",
    r"让我[先来整组]?",  # "让我先..." / "让我整理..." / "让我组织..."
    r"首先我需要",
    r"让我整理[一]?下",
    r"让我组织[一]?下[回答]*",
    r"工具返回了",
    r"工具返回[成功后]*",
    r"根据工具返回",
    r"从工具返回来看",
    r"经过思考",
    r"思考后",
    r"经过分析",
    r"按照[一]?[下个]?Synthesis Output Discipline[的，, ]?[要求]*",
    r"现在按照",
    r"现在[，,]?先写",
    r"先写文本[摘回]",
]


def _strip_meta_thinking(text: str) -> str:
    """2026-06-15 修复：剥除 LLM 在正文里写的 thinking/元话语独白

    触发场景：即使 prompts.py 已加硬规则，LLM 偶尔仍会输出：
    "用户问的是 X。我需要介绍她的基本信息。从工具返回来看，她的研究方向是 Y。开始回答吧。X 是我们的成员..."

    剥除策略：
    - 在 text 里**只剥开头的元话语**（前 800 字符范围内）—— 不影响正文中间的元话语引用
    - 每次匹配到元话语句 → 删掉那个元话语开头的句子（到下一个 "。" 句号为止）
    - 最多剥除 3 次（防无限循环）—— 使用 while 循环（不是 for），
      每次剥完重新检测新开头是否还有元话语
    - 不剥除正常回复里的 "我建议" / "我认为" 等**实质**第一人称表达

    边界情况：
    - 如果整段都是元话语（用户看到空文本）→ 保留原文（兜底）
    - 如果剥除后剩余 < 30 字符 → 保留原文（兜底）
    """
    import re
    if not text or len(text) < 10:
        return text

    # 只检查前 800 字符内的元话语
    head = text[:800]
    rest = text[800:]

    new_head = head
    stripped_count = 0
    max_strip = 3

    # 关键：while 而非 for —— 每次剥完重新检测新开头是否还有元话语
    while stripped_count < max_strip:
        matched = False
        for pattern in _META_PREFIX_PATTERNS:
            m = re.match(
                r"^(" + pattern + r")[^。]*?。\s*",
                new_head.lstrip(),
            )
            if m:
                stripped = m.group(0)
                new_head = new_head.lstrip()[len(stripped):]
                stripped_count += 1
                matched = True
                break  # 跳出内层 for，重新 while 检测新开头
        if not matched:
            break  # 没匹配到任何 pattern，退出

    result = new_head + rest
    # 清理残留前导空白
    result = result.lstrip()

    # 兜底：剥除后过短 → 保留原文
    # 但不能把"整个文本都是元话语"的情况也兜底回去（会泄露元话语）
    # 判断：剥除后只剩标点/空白 → 说明原文全是元话语 → 返回空串
    #        剥除后有少量实质内容（如"赵航佳是成员。"）→ 保留
    if stripped_count > 0:
        # 去掉标点和空白后看剩余长度
        meaningful = result.strip().rstrip("。，、；！？ \n\t")
        if len(meaningful) < 2:
            # 全是元话语，不要兜底回原文
            return ""

    return result


# 2026-07-15 #P2: qwen3:8b 走 ollama OpenAI-compat 时, 会把内部 section marker
# (| tool___start | | topic overview | | problem statement | | relevance analysis |
#  | thinking detail |) 写进 content 字段, 直接泄露给用户.
# 修复: 加 _strip_qwen3_section_markers 在 synthesis 文本流式输出前过滤.
_QWEN3_SECTION_MARKER_PATTERNS = [
    # 单独的 `| xxx |` 行（可能是 marker 也可能是 markdown 表格，限定在已知 marker）
    re.compile(r"^\s*\|\s*tool[_ ]?(?:___)?(?:start|context|input|output)\s*\|\s*$", re.IGNORECASE | re.MULTILINE),
    re.compile(r"^\s*\|\s*tool[_ ]?context\s*\|\s*$", re.IGNORECASE | re.MULTILINE),
    re.compile(r"^\s*\|\s*toolcontext\s*\|\s*$", re.IGNORECASE | re.MULTILINE),
    re.compile(r"^\s*\|\s*(?:topic\s+overview|problem\s+statement|relevance\s+analysis|thinking\s+detail|thinking\s+process|thinking\s+summary)\s*\|\s*$", re.IGNORECASE | re.MULTILINE),
    # `< / | toolcontext | >` 注释格式 (截图实测)
    re.compile(r"^\s*<\s*/?\s*\|\s*[a-z_]+\s*\|\s*/?\s*>\s*$", re.IGNORECASE | re.MULTILINE),
    # `//| xxx |` 注释形式
    re.compile(r"^\s*//\s*\|\s*[a-z_]+\s*\|\s*$", re.IGNORECASE | re.MULTILINE),
]


def _strip_qwen3_section_markers(text: str) -> str:
    """2026-07-15 #P2: 剥除 qwen3:8b 内部 section marker（不让泄露给用户）

    触发场景：qwen3:8b 走 ollama OpenAI-compat 时会把内部 prompt 结构
    (| tool___start | | topic overview | 等) 写进 content 字段, 用户直接看到
    内部格式而不是自然语言回答. 这个函数只剥除**整行都是 marker** 的情况
    (保留正常 markdown 表格和带文本的行), 不影响正文内容.

    边界:
    - 只剥除整行 marker, 不影响 `| xxx |` 在句子中间的使用
    - 剥除后剩余 < 10 字符 → 保留原文（防误杀, 兜底）
    - 文本本身 < 30 字符 → 不剥除（短文本不会有 marker）
    """
    import re
    if not text or len(text) < 30:
        return text

    result = text
    for pat in _QWEN3_SECTION_MARKER_PATTERNS:
        result = pat.sub("", result)

    # 清理连续空行（marker 剥除后可能留 3+ 空行）
    result = re.sub(r"\n{3,}", "\n\n", result)

    # 兜底: 剥除后剩余 < 10 字符 → 保留原文（防误杀, 真正短内容不应剥）
    meaningful = result.strip().rstrip("。，、；！？ \n\t")
    if len(meaningful) < 10:
        return text

    return result


# 2026-07-15 #P2 续: LLM synthesis 阶段偶尔会"幻觉"工具返回值格式, 直接把
# {"status":"success","content":"..."} 写进 content 字段 (用户截图实测:
# "{"status":"success","content":"组里最年轻和最年长的成员分别是？\n\n## 最年轻的成员..."}).
# 这个格式**不是** ```json``` fence (rich block 声明), **不是** fake XML tool_call,
# **不是** qwen3 section marker, **不是** meta-thinking 前缀. 4 个 sanitizer 全漏掉.
#
# 修复: 加 _strip_json_envelope 检测 leading raw JSON envelope, 抽取里面的 content/markdown
# 等可读字段, 剥除外层工具返回值结构. 仅处理**文本开头**的 JSON (前 4 KB), 避免误剥
# 正文里嵌入的 JSON 示例.
def _strip_json_envelope(text: str) -> str:
    """2026-07-15 #P2 续: 剥除 LLM 幻觉写出的 raw tool_result JSON envelope.

    触发场景：synthesis 阶段 LLM 把上轮 query 包成 tool_result 格式直接吐到 content 里,
    e.g. {"status":"success","content":"<原 query>\\n\\n## ...正文..."}.
    之前的 4 个 sanitizer (_extract_rich_block_json / _strip_fake_tool_calls /
    _strip_qwen3_section_markers / _strip_meta_thinking) 全部漏掉这种格式.

    剥除策略:
    1. 只看文本前 4 KB (避免误剥正文里嵌入的 JSON 示例代码)
    2. 检测以 `{"` 开头的 raw JSON, 尝试 json.loads
    3. 必须是 dict 且含 status="success" 或 "error" 字段 (tool_result 协议)
    4. 抽取 content / markdown / message 字段拼接为可读文本
    5. 拼接剥除 JSON envelope 后的剩余尾部文本
    6. 剥除后 < 5 字符 → 保留原文 (防误杀)

    边界:
    - 不是所有 leading JSON 都是 envelope: 必须有 status 字段且 status ∈ {"success","error"}
    - 抽出后拼接剩余文本 (envelope 后可能还有 LLM 写的正文尾巴)
    """
    import json as _json
    import re

    if not text or len(text) < 20:
        return text

    # 1. 只扫前 4 KB
    head = text[:4096]
    rest = text[4096:]

    # 2. 必须以 `{` 开头 (允许前导空白)
    stripped_head = head.lstrip()
    if not stripped_head.startswith("{"):
        return text

    # 3. 用栈平衡找匹配的 `}` (避免 regex 在嵌套 JSON 上贪婪失败)
    #    简单平衡计数: 遇到 `{` +1, `}` -1, 引号内忽略
    depth = 0
    in_string = False
    escape = False
    end_idx = -1
    for i, ch in enumerate(stripped_head):
        if escape:
            escape = False
            continue
        if ch == "\\":
            escape = True
            continue
        if ch == '"':
            in_string = not in_string
            continue
        if in_string:
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                end_idx = i + 1
                break
    if end_idx <= 0:
        return text  # 没有完整 JSON envelope → 不动

    json_str = stripped_head[:end_idx]
    # 4. 尝试解析
    try:
        parsed = _json.loads(json_str)
    except _json.JSONDecodeError:
        return text

    if not isinstance(parsed, dict):
        return text

    # 5. 必须是 tool_result 协议: 有 status 字段 ∈ {"success","error"}
    status = parsed.get("status")
    if status not in ("success", "error"):
        return text

    # 6. 抽取可读字段
    extractable_fields = ("content", "markdown", "message", "text", "summary")
    extracted_parts = []
    for field in extractable_fields:
        val = parsed.get(field)
        if isinstance(val, str) and val.strip():
            extracted_parts.append(val.strip())

    # 7. 拼接 envelope 后剩余文本 (可能 LLM 在 JSON 后还写了正文尾巴)
    #    注意: stripped_head 是 lstrip 后的, head 可能有前导空白, 要保留
    leading_ws = head[: len(head) - len(stripped_head)]
    after_envelope = stripped_head[end_idx:].lstrip("\n").lstrip()
    tail = after_envelope + rest  # 后续正文 + 4 KB 外的尾巴

    # 8. 拼接: 抽出的字段 + 尾部
    new_text = "\n\n".join(extracted_parts + ([tail] if tail.strip() else []))

    # 9. 兜底: 剥除后 < 5 字符 → 保留原文 (防误杀, 真正短文不应剥)
    if len(new_text.strip()) < 5:
        return text

    logger.info(
        f"_strip_json_envelope: 剥除 {end_idx} 字符 JSON envelope "
        f"(status={status}, fields={list(parsed.keys())[:5]})"
    )
    return leading_ws + new_text


def _parse_xml_params(xml_str: str) -> dict:
    """从 <parameter=k>v</parameter> 风格 XML 串提取参数 dict"""
    import re
    params = {}
    # 匹配 <parameter name>value</parameter> 或 <parameter=name>value</parameter>
    for m in re.finditer(
        r'<\s*parameter(?:\s+name\s*)?\s*=\s*["\']?([^>"\']+)["\']?\s*>(.*?)<\s*/\s*parameter\s*>',
        xml_str, re.DOTALL,
    ):
        key = m.group(1).strip()
        val = m.group(2).strip()
        # 去尾部 </parameter
        val = re.sub(r"</parameter\s*>\s*$", "", val, flags=re.IGNORECASE).strip()
        params[key] = val
    # 也匹配 <k>v</k> 形式
    if not params:
        for m in re.finditer(r"<([a-zA-Z_][a-zA-Z0-9_]*)>(.*?)</\1>", xml_str, re.DOTALL):
            params[m.group(1).strip()] = m.group(2).strip()
    return params


def _extract_rich_block(tool_name: str, result: dict) -> Optional[RichBlock]:
    """从工具结果中提取 RichBlock（与 chat_engine._extract_rich_block 同源逻辑）"""
    from app.agent.chat_engine import _extract_rich_block as _orig_extract
    return _orig_extract(tool_name, result)


# ============================================================================
# 2026-07-13 #P1: 三档推理模式 helper (MagicMock truthy 但属性不是合法 Literal — 用 isinstance 守卫)
# ============================================================================
from app.agent.thinking_config import ThinkingConfig as _TC


def _has_thinking_config(ctx) -> bool:
    """安全判断 ctx.thinking_config 是不是真 ThinkingConfig 实例。

    普通 ctx 走 True 分支;测试用 MagicMock ctx 走 False 分支,避免 StreamEvent Literal 校验炸测试。
    """
    return isinstance(getattr(ctx, "thinking_config", None), _TC)


class AgenticLoop:
    """真正的多轮工具循环 + 流式综合 + Reflection"""

    def __init__(self):
        pass  # 全部通过 ctx 注入（铁律 1）

    async def run(
        self,
        messages: list[dict],
        system: str,
        intent: IntentResult,
        ctx: ToolContext,
        max_rounds: Optional[int] = None,
    ) -> AsyncIterator[StreamEvent]:
        """主入口 — 5 阶段编排

        Yields StreamEvent:
        - tool_use / tool_result / tool_compressed (循环 N 轮)
        - synthesis_start
        - text_delta (流式)
        - rich_block
        - critique
        - retry (条件性)
        - text_delta (重试流式)
        - done

        2026-07-02 Round 5a 修复：整个生成器外包 try/finally 兜底保证 done event 至少
        yield 一次。否则 CancelledError / Exception 路径只 raise 不 yield done → 前端
        useChatStream.ts:638 text_without_json 替换逻辑不跑 → fake XML 永久泄露
        → qa-bench runner 检测到 stream_no_done 触发 FAIL。
        """
        # 2026-07-13 #P1: deep 模式 rate limit (每用户每小时限 30 次, 防 DeepSeek-R1-Distill 满载)
        if _has_thinking_config(ctx) and ctx.thinking_config.mode == "deep":
            import time as _time
            now = _time.monotonic()
            # sliding window: 保留最近 1 小时
            if not hasattr(ctx, "deep_call_timestamps"):
                ctx.deep_call_timestamps = []
            ctx.deep_call_timestamps = [t for t in ctx.deep_call_timestamps if now - t < 3600]
            if len(ctx.deep_call_timestamps) >= settings.AGENT_THINKING_MODE_DEEP_RATE_LIMIT_PER_HOUR:
                logger.warning(
                    f"deep mode rate limit hit: user_id={ctx.user_id}, "
                    f"calls_in_last_hour={len(ctx.deep_call_timestamps)}"
                )
                yield StreamEvent(
                    type="error",
                    code="RATE_LIMIT_DEEP",
                    message=f"深度模式每小时限 {settings.AGENT_THINKING_MODE_DEEP_RATE_LIMIT_PER_HOUR} 次, 请稍后再试或切换平衡模式",
                    mode="deep",
                    model=ctx.thinking_config.model,
                )
                return  # 不继续执行
            ctx.deep_call_timestamps.append(now)

        if max_rounds is None:
            max_rounds = settings.AGENT_MAX_TOOL_ROUNDS

        # 2026-07-15 #P2: thinking_config.max_tool_rounds 覆盖 (fast 模式旧值 = 0)
        #
        # ⚠️ 2026-11-04 修正 (主指挥拍板「让需要真实数据的意图也能查库」):
        #   fast 的 max_tool_rounds=0 会把**所有意图**的 Phase 1 工具循环钳掉,
        #   于是「谁负责 X」「查一下 Y」只能凭历史编或答「暂未找到」。
        #   ⚠️ 930 行那个白名单是 **Phase 0 强制预派** (skip_plan_step=True 时
        #   根本不执行), 不是工具循环开关 —— 别去改它, 改了不生效还拆掉保护。
        #
        #   这里只给「需要真实数据」的四类意图放行**有限轮** (默认 2),
        #   CASUAL_CHAT / FOLLOW_UP / EXPLAIN_CONCEPT 仍保持 0 ⇒ 闲聊不误调工具,
        #   也保住 fast 的「快」(2 轮 << balanced 的 5 轮)。
        #   设 AGENT_FAST_TOOL_ROUNDS_FOR_DATA_INTENTS=0 即完全回到旧行为。
        if _has_thinking_config(ctx):
            configured = ctx.thinking_config.max_tool_rounds
            if (ctx.thinking_config.mode == "fast"
                    and configured == 0
                    and intent.category in _FAST_DATA_INTENTS):
                configured = min(
                    settings.AGENT_FAST_TOOL_ROUNDS_FOR_DATA_INTENTS,
                    settings.AGENT_MAX_TOOL_ROUNDS,
                )
                logger.info(
                    f"[thinking_config] fast 数据意图放行 tool loop: "
                    f"category={intent.category.value} rounds={configured}"
                )
            max_rounds = min(max_rounds, configured)
            logger.debug(
                f"[thinking_config] max_rounds clamped: "
                f"settings.AGENT_MAX_TOOL_ROUNDS={settings.AGENT_MAX_TOOL_ROUNDS} "
                f"thinking_config.max_tool_rounds={ctx.thinking_config.max_tool_rounds} "
                f"effective={max_rounds} mode={ctx.thinking_config.mode}"
            )

        llm = ctx.llm or LLMClient()
        accumulated_text = ""
        rich_blocks: list[RichBlock] = []
        tool_calls: list[dict] = []
        t0 = time.monotonic()
        done_event_yielded = False  # 2026-07-02 Round 5a: 标记 done 是否已 yield

        # 2026-07-02 Round 5a: 用 _run_inner 包内部逻辑，外层 try/finally 兜底
        async def _run_inner() -> AsyncIterator[StreamEvent]:
            nonlocal done_event_yielded
            async for evt in self._run_legacy(messages, system, intent, ctx, max_rounds,
                                             llm, t0=t0):
                if evt.type == "done":
                    done_event_yielded = True
                yield evt

        try:
            async for evt in _run_inner():
                yield evt
        finally:
            # 2026-07-02 Round 5a: 兜底保证 done event 一定 yield 一次
            # 适用场景: CancelledError / Exception / 任何提前退出的路径
            if not done_event_yielded:
                duration_ms = int((time.monotonic() - t0) * 1000)
                logger.warning(
                    f"agentic_loop run() 流被中断但 done 未 yield，兜底 yield minimal done event "
                    f"(duration_ms={duration_ms})"
                )
                yield StreamEvent(
                    type="done",
                    duration_ms=duration_ms,
                    session_id=ctx.trace.session_id if ctx.trace else None,
                    text_without_json=None,  # 无干净文本，前端不替换 content
                    # 2026-07-13 #P1: cancelled 兜底也带 mode/model
                    mode=(ctx.thinking_config.mode if _has_thinking_config(ctx) else "balanced"),
                    # 从 ctx 推导 model (chosen_model 在 _synthesize_stream 内, finally 不可见)
                    model=(
                        ctx.thinking_config.model
                        if _has_thinking_config(ctx)
                        else (settings.AGENT_SYNTHESIS_MODEL or settings.CLAUDE_MODEL or "mimo-v2.5")
                    ),
                )

    async def _run_legacy(
        self,
        messages: list[dict],
        system: str,
        intent: IntentResult,
        ctx: ToolContext,
        max_rounds: int,
        llm,
        t0: float,
    ) -> AsyncIterator[StreamEvent]:
        """2026-07-02 Round 5a: 原始 run() 逻辑重构到内部方法

        所有原代码不变，仅 try/except/finally 块稍作调整（最外层已包 try/finally）。
        """
        accumulated_text = ""
        rich_blocks: list[RichBlock] = []
        tool_calls: list[dict] = []
        t0 = time.monotonic()

        # 2026-09-10 指代锚定注入: 代词问题 + 上轮有实体 → 追加进本轮 system
        # (ephemeral, 不落库不进 history; 只影响本次 run 的 LLM 调用)
        try:
            _anchor = _pronoun_anchor_note(messages)
            if _anchor:
                logger.info(f"[pronoun-anchor] {_anchor[:80]}...")
                system = system + "\n\n" + _anchor
        except Exception as _e:
            logger.warning(f"[pronoun-anchor] 注入失败 (best-effort 跳过): {_e}")

        # 2026-09-10 反假否认: 上轮写操作成功事实 + 本轮是核验问句 → 注入确定性事实
        # (实测 trace 5697: "刚才那条备注写上了吗" 被模型答"还没写上", 与 DB 事实相反。
        #  fast 路径 follow_up 不进工具循环, 模型只能凭对话历史叙述猜 — 历史里
        #  assistant 说过的话本身可能就是错的, 必须以 session meta 里的工具执行事实为准)
        _fact_note = ""
        try:
            _fact_note = _last_write_fact_note(ctx, messages)
            if _fact_note:
                logger.info(f"[write-fact-anchor] {_fact_note[:80]}...")
                system = system + "\n\n" + _fact_note
        except Exception as _e:
            logger.warning(f"[write-fact-anchor] 注入失败 (best-effort 跳过): {_e}")

        try:
            # ===== Phase 0: 强制 plan_step (#041 - 2026-06-28 chat agent 架构级集成) =====
            # Haiku 输出的 suggested_tools → agentic_loop 主动 dispatch (代码层强制, 不靠 LLM)
            # 仅 deep intent 走 Phase 0: search_info / explain_concept / team_overview
            # (data_query / execute_action / recommend_person / casual_chat 跳过, 避免误调)
            # feature flag AGENT_PLAN_STEP_ENABLED 控制总开关
            # 2026-07-15 #P2: fast mode (thinking_config.skip_plan_step=True) 跳过, 节省 0.5-7.5s
            # 2026-07-15 #P2: 新增 team_overview → 强制 query_members + query_projects + search_knowledge 三件套 (2026-09-09 工具名修正)
            if (not (_has_thinking_config(ctx) and ctx.thinking_config.skip_plan_step)
                and settings.AGENT_PLAN_STEP_ENABLED
                and intent.category in {
                    IntentCategory.SEARCH_INFO,
                    IntentCategory.EXPLAIN_CONCEPT,
                    IntentCategory.TEAM_OVERVIEW,  # 2026-07-15 #P2 新增
                }
                and intent.suggested_tools
                and intent.confidence >= settings.AGENT_PLAN_STEP_MIN_CONFIDENCE):
                # dedup (保留首次出现顺序) + 截断到 AGENT_PLAN_STEP_MAX
                planned = list(dict.fromkeys(intent.suggested_tools))[: settings.AGENT_PLAN_STEP_MAX]

                # ===== #042: explain_concept 4 域代码强制 fan-out =====
                # 仅 explain_concept + flag 开启时, 检测缺 4 域 → 强制补齐
                # (与 #086 prompt 软规则协同, prompt 让 LLM 写得好, 代码保证 context 全)
                if (settings.AGENT_CROSS_DOMAIN_FANOUT_ENABLED
                    and intent.category == IntentCategory.EXPLAIN_CONCEPT):
                    expanded = _expand_concept_to_four_domain(planned)
                    if len(expanded) > len(planned):
                        logger.info(
                            f"#042 fan-out: planned {len(planned)} → {len(expanded)} tools "
                            f"(added: {[t for t in expanded if t not in planned]})"
                        )
                        planned = expanded

                # [snapshot] plan_step pending (让前端先看到意图)
                # W100 +55a: 改用 __plan_summary__ 前缀, 前端按 startsWith('__') 隐藏整行
                # (避免行号 00 显出 + 老消息兼容 — useChatStream fallback 3 仍兜底)
                yield StreamEvent(
                    type="plan_step",
                    step="__plan_summary__",
                    plan_status="pending",
                    label=f"📋 准备执行计划 ({len(planned)} 个工具)...",
                )
                # [snapshot] plan_step running (启动第一个 tool 前)
                yield StreamEvent(
                    type="plan_step",
                    step="__plan_summary__",
                    plan_status="running",
                    label=f"📋 执行计划中 (0/{len(planned)})...",
                )

                plan_step_results: list[dict] = []
                success_count = 0
                for idx, tool_name in enumerate(planned):
                    tool_use_id = f"plan_{idx:02d}_{tool_name}"

                    # 智能补全 tool input (基于 intent.keywords)
                    input_payload = _build_plan_step_input(tool_name, intent, messages)

                    # [snapshot] tool_use
                    yield StreamEvent(
                        type="tool_use",
                        tool_name=tool_name,
                        tool_use_id=tool_use_id,
                        tool_input=input_payload,
                    )

                    # dispatch (dispatch_tool 内置完整错误处理: ToolNotFoundError 会抛, 其他包成 dict)
                    try:
                        result = await dispatch_tool(tool_name, input_payload, ctx)
                    except ToolNotFoundError:
                        # LLM 输出非法工具名 → warning + 跳过, 不阻断 Phase 0
                        logger.warning(f"plan_step tool {tool_name} not found, skip")
                        yield StreamEvent(
                            type="plan_step",
                            # W100 +56: ToolNotFound 错误事件也用 placeholder 前缀,
                            # 前端 PlanSteps template 按 startsWith('__') 隐藏整行
                            # (老消息恢复自 DB step="phase0_plan" 走 fallback 3 兜底)
                            step="__plan_summary__",
                            plan_status="running",
                            label=f"⚠️ 工具 {tool_name} 不存在, 跳过",
                        )
                        continue
                    except Exception as e:
                        result = {"status": "error", "code": "TOOL_EXECUTION_ERROR", "message": str(e)}
                        logger.error(f"plan_step {tool_name} failed: {e}", exc_info=True)

                    # [snapshot] tool_result
                    yield StreamEvent(
                        type="tool_result",
                        tool_name=tool_name,
                        tool_use_id=tool_use_id,
                        tool_output=result if isinstance(result, dict) else {"result": str(result)},
                    )

                    # Rich Block 检测 (复用 Phase 1 同一函数)
                    rb = _extract_rich_block(tool_name, result)
                    if rb:
                        rich_blocks.append(rb)
                        yield StreamEvent(type="rich_block", block=rb)

                    tool_calls.append({"name": tool_name, "input": input_payload, "output": result})
                    plan_step_results.append({
                        "type": "tool_result",
                        "tool_use_id": tool_use_id,
                        "content": json.dumps(result, ensure_ascii=False, default=str),
                    })
                    success_count += 1

                    # [snapshot] plan_step done (W100 +53: 每个 tool_result 后 yield done 原地更新)
                    # 前端 useChatStream 按 tool_use_id 去重, 此处 yield 是对刚 push 的 step 状态更新,
                    # 不再 push 新 step; auto-collapse watcher 才触发 (PlanSteps.vue:77 oldVal>0 guard)
                    yield StreamEvent(
                        type="plan_step",
                        step=tool_name,  # 用 tool_name 作为 step 标识, 便于前端 log
                        tool_name=tool_name,
                        tool_use_id=tool_use_id,  # 关键: 前端按 id 去重
                        plan_status="done",
                        label=f"✓ {tool_name}",
                    )

                # 注入 messages (**不冒充模型工具调用**)
                # ⚠️ 2026-10-14: 这里原先把 plan_step_results 当 Anthropic tool_result 块注入
                # (`{"type":"tool_result","tool_use_id":"plan_00_xxx"}`), 但那个 id 是**本地合成**的
                # (第 979 行 `plan_{idx:02d}_{tool_name}`), 从没经过模型。
                # OpenAI 协议要求 role="tool" 的前一条 assistant 必须带 tool_calls, 而这里前面
                # 只有一条纯 text 的 assistant → 成孤儿 → **MiniMax 直接 400**
                # (`tool result's tool id(plan_00_search_knowledge) not found`)。
                # Ollama 兼容层宽松, 所以这个缺陷长期只在 ollama 后端下隐形。
                # ⇒ 改为**纯文本注入**背景信息, 语义不变但不谎报来源。
                if plan_step_results:
                    _plan_ctx = "\n\n".join(
                        "[%s] %s" % (r.get("tool_use_id", ""), r.get("content", ""))
                        for r in plan_step_results
                    )
                    messages.append({
                        "role": "user",
                        "content": (
                            "[计划阶段] 系统已代为查询 %d 个工具, 结果如下 "
                            "(这些是背景资料, 不是你的工具调用):\n\n%s"
                            % (success_count, _plan_ctx)
                        ),
                    })

                # W100 +53: 不再 yield post-loop plan_step done — 每个 tool_result 后已就地更新 status,
                # 再 yield "phase0_plan done" 会变成孤儿 step (无 tool_use_id 匹配, push 新行).
                # 阶段完成提示改走 thinking 流 (前端 toolTrace 显示), 不污染 plan 数组.
                yield StreamEvent(
                    type="thinking",
                    label=f"📋 计划完成 ({success_count}/{len(planned)})",
                )

            # ===== 2026-09-21: qwen3.8 思考模式根治 =====
            # 默认思考路径会间歇性把整轮生成耗在 reasoning 里且 content 为空
            # (零字回答 + 分钟级挂起 + ollama runner 楔死三次实锤)。快速/平衡
            # 模式用 /no_think 软开关直接出正文 (直接探测实测正文稳定); 深度
            # 模式保留完整思考。对其他模型该 token 无约定语义, 无副作用。
            if not (_has_thinking_config(ctx) and ctx.thinking_config.mode == "deep"):
                if "/no_think" not in system:
                    system = system + " /no_think"

            # ===== Phase 1: 工具循环 =====
            tool_loop_failed = False  # 2026-09-02 P0: LLM 层炸 (如模型无 tools capability) 时置位, synthesis 据此注入反谎报声明
            # 2026-09-09 (实测第 1 组第二轮 R2/R4): qwen3:14b 在 data_query 高置信度下
            # 概率性跳过工具直接综合作答 (trace 5583/5585 NO-TOOLS)。一次性强制 nudge:
            # 首轮 0 tool_use 且 intent 需要实时数据 → 注入指令再跑一轮; 仅 1 次防死循环。
            _nudge_used = False
            for round_idx in range(max_rounds):
                try:
                    # #P5: 用户手动附加文档时屏蔽 RAG 类工具, 强制 LLM 只基于附加文档回答
                    _exclude_tools = None
                    if getattr(ctx, 'attached_knowledge_ids', None):
                        _exclude_tools = {
                            'search_knowledge', 'hybrid_retrieve', 'web_search',
                            'auto_research', 'knowledge_search', 'semantic_search',
                        }
                        logger.info(f"[P5-tools] attached_knowledge_ids={ctx.attached_knowledge_ids}, exclude RAG tools: {_exclude_tools}")

                    # 2026-07-02 Phase I.3 取证: dump LLM 真实输入 (DEBUG_DUMP_LLM_INPUT=1 启用)
                    maybe_dump(
                        messages=messages,
                        system=system,
                        tools=get_all_tool_schemas(exclude_tools=_exclude_tools),
                        model=getattr(settings, "AGENT_SYNTHESIS_MODEL", None)
                            or getattr(settings, "CLAUDE_MODEL", None)
                            or "mimo-v2.5",
                        phase_label=f"phase1-round{round_idx}",
                        extra={"intent_category": str(intent.category) if intent else "unknown"},
                    )
                    response = await llm.complete(
                        messages=messages,
                        system=system,
                        tools=get_all_tool_schemas(exclude_tools=_exclude_tools),
                        max_tokens=(ctx.thinking_config.max_tool_tokens if _has_thinking_config(ctx) else 500),
                        temperature=0.3,
                        # 2026-07-13 #P1: 透传 mode-aware model + thinking (None 时用 LLMClient 默认 fallback chain)
                        model=(ctx.thinking_config.model if _has_thinking_config(ctx) else None),
                        thinking=(ctx.thinking_config.thinking if _has_thinking_config(ctx) else None),
                    )
                except Exception as e:
                    logger.error(f"LLM tool decision round {round_idx} failed: {e}", exc_info=True)
                    tool_loop_failed = True
                    break

                # 提取 tool_use
                tool_uses = _extract_tool_uses(response)
                if not tool_uses:
                    # 2026-09-09 单次强制 nudge: data_query/execute_action 意图 + 全程
                    # 0 工具调用 → 注入一次硬指令再跑一轮 (模型概率性直接综合作答时,
                    # 与其让 synthesis 说"未查询到", 不如逼它真查一次)。二轮仍不调 → 正常 break。
                    _needs_data = intent is not None and getattr(intent, "category", None) in {
                        IntentCategory.DATA_QUERY, IntentCategory.EXECUTE_ACTION,
                    }
                    if _needs_data and not _nudge_used and not tool_calls:
                        _nudge_used = True
                        yield StreamEvent(type="thinking", label="🔄 强制补查: 检测到数据查询未调用工具...")
                        # 2026-09-10 三次实测教训: 文本 nudge ("你必须调用工具") 模型照样不听
                        # (直接输出复述指令的元话术)。改为**代码执行**: suggested_tools 里有
                        # 注册工具就直接 dispatch, 真实结果注入 messages, 模型只需基于数据作答。
                        _exec_tools = [t for t in (getattr(intent, "suggested_tools", None) or [])
                                       if t in TOOL_REGISTRY][:2]
                        if not _exec_tools and "query" in str(getattr(intent, "category", "")):
                            _exec_tools = []  # 无建议工具时不强塞 (避免乱调)
                        if _exec_tools:
                            logger.info(f"[tool-nudge] 代码直接执行建议工具: {_exec_tools}")
                            _inj: list[dict] = []
                            for _j, _tn in enumerate(_exec_tools):
                                _payload = _build_plan_step_input(_tn, intent, messages)
                                try:
                                    _res = await dispatch_tool(_tn, _payload, ctx)
                                    yield StreamEvent(type="tool_use", tool_name=_tn,
                                                      tool_input=_payload, tool_use_id=f"nudge_{_j}")
                                    yield StreamEvent(type="tool_result", tool_name=_tn,
                                                      tool_output=_res if isinstance(_res, dict) else {"result": str(_res)},
                                                      tool_use_id=f"nudge_{_j}")
                                    _rb = _extract_rich_block(_tn, _res)
                                    if _rb:
                                        rich_blocks.append(_rb)
                                        yield StreamEvent(type="rich_block", block=_rb)
                                    tool_calls.append({"name": _tn, "input": _payload, "output": _res})
                                    _inj.append({
                                        "type": "tool_result",
                                        "tool_use_id": f"nudge_{_j}",
                                        "content": json.dumps(_res, ensure_ascii=False, default=str)[:8000],
                                    })
                                except Exception as _e:
                                    logger.warning(f"[tool-nudge] dispatch {_tn} 失败: {_e}")
                            if _inj:
                                # ⚠️ 2026-10-14: 与 Phase 0 同源修复 —— `_inj` 是**本地合成**的
                                # tool_result 块 (`nudge_{j}` 这个 id 从没经过模型), 而前面只有一条
                                # 纯 text 的 assistant 轮。OpenAI 协议要求 role="tool" 必须紧跟
                                # 带 tool_calls 的 assistant, 否则 **MiniMax 直接 400**
                                # (`tool result's tool id(...) not found`)。
                                # ⇒ 改为纯文本注入, 语义不变但不谎报工具来源。
                                _nudge_ctx = "\n\n".join(
                                    "[%s] %s" % (r.get("tool_use_id", ""), r.get("content", ""))
                                    for r in _inj
                                )
                                messages.append({
                                    "role": "user",
                                    "content": (
                                        "[补查] 检测到需要实时数据, 系统已代为查询 %d 个工具, "
                                        "结果如下 (背景资料, 不是你的工具调用):\n\n%s"
                                        % (len(_inj), _nudge_ctx)
                                    ),
                                })
                                continue
                        # 无可执行工具 → 退回文本 nudge (assistant 轮压平纯字符串防 ollama 400)
                        logger.info("[tool-nudge] 无建议工具, 退回文本指令重试")
                        _n_content = getattr(response, "content", None)
                        if not isinstance(_n_content, list):
                            _n_content = []
                        _n_text = "".join(
                            _block_dump(b).get("text", "")
                            for b in _n_content
                            if isinstance(_block_dump(b), dict) and _block_dump(b).get("type") == "text"
                        )
                        _n_text = _strip_fake_tool_calls(_n_text).strip()
                        if _n_text:
                            messages.append({"role": "assistant", "content": _n_text})
                        messages.append({
                            "role": "user",
                            "content": (
                                "系统提示: 你本轮的回答未包含任何工具调用, 但用户问题需要实时系统数据。"
                                "必须先调用合适的工具 (query_meetings / query_tasks / query_members / "
                                "search_knowledge 等) 获取数据, 再组织回答; 禁止跳过工具直接凭记忆或通识作答。"
                            ),
                        })
                        continue
                    # LLM 决定不调工具 → 进入 synthesis
                    break

                # 对每个 tool_use: dispatch + 压缩 + 注入
                round_results: list[dict] = []
                for tu in tool_uses:
                    # [snapshot] tool_use
                    yield StreamEvent(
                        type="tool_use",
                        tool_name=tu["name"],
                        tool_input=tu["input"],
                        tool_use_id=tu["id"],
                    )

                    # 调度
                    try:
                        result = await dispatch_tool(tu["name"], tu["input"], ctx)
                    except Exception as e:
                        logger.error(f"dispatch_tool {tu['name']} failed: {e}", exc_info=True)
                        result = {
                            "status": "error",
                            "code": "TOOL_EXECUTION_ERROR",
                            "message": str(e),
                        }

                    # [snapshot] tool_result
                    yield StreamEvent(
                        type="tool_result",
                        tool_name=tu["name"],
                        tool_use_id=tu["id"],
                        tool_output=result if isinstance(result, dict) else {"result": str(result)},
                    )
                    tool_calls.append({
                        "name": tu["name"],
                        "input": tu["input"],
                        "output": result,
                    })

                    # Rich Block 检测
                    rb = _extract_rich_block(tu["name"], result)
                    if rb:
                        rich_blocks.append(rb)
                        # [snapshot] rich_block
                        yield StreamEvent(type="rich_block", block=rb)

                    # 压缩（如触发条件满足）
                    compression: Optional[CompressionResult] = None
                    try:
                        compression = await compress_tool_result(
                            user_question=_last_user_text(messages),
                            intent=intent,
                            tool_name=tu["name"],
                            raw_result=result if isinstance(result, dict) else {},
                            ctx=ctx,
                        )
                    except Exception as e:
                        # W83 B-1 P1-4: 不再静默吞错. 打 error 级别 (不是 warning,
                        # 压缩失败会让 tool_result 全文塞回 messages → context 爆炸
                        # → 用户看到无意义 token 消耗). 同时标记
                        # ``compression_failed_for_tool`` 让上层/middleware 可观测.
                        logger.error(
                            "compress_tool_result failed (tool=%s, error=%s), fall through with raw result",
                            tu["name"], e,
                            exc_info=True,
                        )
                        # W83 B-1 P1-4 fallback: 把原始 result 标记 ``compression_failed``
                        # 注入 round_results, 让 Phase 2 synthesis / debug endpoint
                        # 能看到"压缩失败, 已 fallback"信号, 而不是无信息丢失.
                        round_results.append({
                            "type": "tool_result",
                            "tool_use_id": tu["id"],
                            "content": json.dumps(
                                {"raw": result, "compression_failed": True, "compression_error": str(e)},
                                ensure_ascii=False, default=str,
                            ),
                        })
                        continue  # 跳过下方"未 fail 路径", 避免 round_results 重复 append

                    if compression:
                        # [snapshot] tool_compressed
                        yield compression_to_sse_event(tu["name"], tu["id"], compression)
                        # 把压缩信息注入 messages
                        inject_compressed_to_messages(messages, tu["name"], tu["id"], compression)
                        # 2026-09-12 trace 观测补洞: 此前无人递增, agent_traces
                        # .compression_applied_count 恒 0
                        if ctx.trace is not None:
                            ctx.trace.compression_applied_count += 1

                    round_results.append({
                        "type": "tool_result",
                        "tool_use_id": tu["id"],
                        "content": json.dumps(result, ensure_ascii=False, default=str),
                    })

                # 把本轮 tool_use + tool_result 灌回 messages
                # 2026-06-14 收官: strip 掉 response content 里的 fake tool_call XML,
                # 否则 Phase 2 synthesis 看到这种 pattern 会复制到最终输出 (fake_xml_leaked)
                # 2026-07-02 Phase I.0 修复: 兼容 Pydantic + dict 两种返回
                if isinstance(response, dict):
                    _resp_content = response.get("content", []) or []
                else:
                    _resp_content = getattr(response, "content", []) or []
                if not isinstance(_resp_content, list):
                    _resp_content = []
                cleaned_content = []
                for b in _resp_content:
                    dumped = _block_dump(b)
                    if isinstance(dumped, dict) and dumped.get("type") == "text":
                        dumped["text"] = _strip_fake_tool_calls(dumped.get("text", ""))
                    cleaned_content.append(dumped)
                messages.append({
                    "role": "assistant",
                    "content": cleaned_content,
                })
                messages.append({"role": "user", "content": round_results})
                # 2026-09-12 trace 观测补洞: 工具轮数此前无人记录, agent_traces
                # .tool_rounds_used 恒 0
                if ctx.trace is not None:
                    ctx.trace.tool_rounds_used = round_idx + 1

            # ===== Phase 1.5: 悬空 tool_use 防御 =====
            _sanitize_pending_tool_uses(messages, reason="max_rounds_reached")

            # ===== 2026-09-02 P0 反谎报防线 =====
            # Phase 1 LLM 层炸掉 (如模型无 tools capability) 或 0 轮工具时, 上下文里没有任何
            # 工具结果, 但 system prompt 里"必须先调 X 工具"的字面要求会诱导 synthesis 谎称
            # "已调用 X" + 编造结果 (trace 5539 实战: 编造 3 场不存在的会议). 注入确定性声明,
            # 让退化路径变成"明说查不了"而不是幻觉.
            # 2026-09-10 扩展 (实测第 4 组 21:25 rerun, trace 5696): execute_action 轮 nudge
            # 只补了只读 query_tasks (白名单全是读工具, 设计如此), 模型见"查到了任务"便输出
            # "已为…添加备注" — 库里根本没写, 且老 guard 条件 `not tool_calls` 不成立, 完全
            # 不触发。新口径: 写操作的成败以 tool_calls 里**成功写工具**记录为准 (registry
            # 单一事实源), 有读无写同样注入硬声明。
            _needs_write = intent is not None and getattr(intent, "category", None) == IntentCategory.EXECUTE_ACTION
            _write_done = has_successful_write(tool_calls)
            if (tool_loop_failed or not tool_calls or (_needs_write and not _write_done)) \
                    and intent is not None and getattr(intent, "category", None) in {
                IntentCategory.DATA_QUERY,
                IntentCategory.EXECUTE_ACTION,
                IntentCategory.TEAM_OVERVIEW,
            }:
                # 2026-09-09 措辞修正 (实测 R2 事故): tool_loop_failed=False 且 0 调用时,
                # 老话术"工具调用暂时失败"与实际不符 — 模型还会从 SSE 渲染学这句,
                # 零调用也谎称失败。区分三种退化态 (第二轮实测 R4 补充"部分成功"态):
                # 有 tool_calls 但 loop 后段炸 → 必须基于已有结果作答, 严禁"没有任何数据";
                # 0 调用且 loop_failed → 才允许"工具调用暂时失败";
                # 0 调用未失败 → "本轮未能查询到相关数据", 严禁说"失败"。
                if _needs_write and not _write_done and tool_calls:
                    # 有读无写: 允许引用查询结果, 严禁声称写操作完成
                    _honest = (
                        "如实告知用户: 本轮**修改操作尚未执行**, 你只查到了数据。"
                        "严禁输出'已添加/已更新/已删除/已保存'等任何完成时表述; 可以展示查询到的"
                        "现状帮助用户确认目标, 或反问澄清, 但必须明说操作还没做, 建议用户重发指令。"
                    )
                elif _needs_write and not _write_done:
                    _honest = (
                        "如实告知用户: 本轮**修改操作未能执行** (没有任何写工具被成功调用), "
                        "严禁输出'已完成/已添加/已更新'等完成时表述"
                    )
                elif tool_calls:
                    _honest = (
                        "请**基于上下文里已成功的工具结果**作答, 并明确标注哪些子问题未能核实。"
                        "严禁声称'本轮未查询到任何数据'或'系统无法调用工具' — 这与上下文矛盾"
                    )
                elif tool_loop_failed:
                    _honest = "如实告知用户: '工具调用暂时失败，暂时无法查询到实时数据，请稍后重试'"
                else:
                    _honest = (
                        "如实告知用户: '本轮未能查询到相关数据'。严禁把未调用说成'工具调用失败', "
                        "也不得暗示查询已执行过"
                    )
                if _needs_write and not _write_done:
                    _state = (
                        "本轮没有任何**写操作**工具执行成功 "
                        + ("(只做了查询, 修改未落地)。" if tool_calls else "。")
                        + "用户要求的创建/修改/删除/保存均未生效。"
                    )
                elif tool_calls:
                    _state = "本轮已有部分工具执行成功 (结果见对话上下文), 但工具循环提前终止。"
                else:
                    _state = "本轮没有任何工具被实际执行, 你手上没有任务/会议/项目/成员等任何系统数据。"
                guard = (
                    "\n\n## ⚠️ 本轮工具执行状态告知 (CRITICAL — 确定性注入, 非建议)\n"
                    f"{_state}\n"
                    "1. 严禁声称'已调用 query_meetings / query_projects 等工具'或'已获取相关信息'（指上下文里不存在的调用）\n"
                    "2. 严禁编造任何会议标题、日期、地点、任务、人名、数字列表\n"
                    f"3. {_honest}\n"
                    "4. 可以基于通用知识回答概念性问题, 但涉及系统内数据的部分必须明确标'无法核实'\n"
                    "5. 严禁引用'长期记忆'里关于会议/任务的具体内容来替代查询 — 未经验证的记忆引用必须明说来源是记忆而非本次查询\n"
                )
                system = system + guard
                logger.warning(
                    "[anti-hallucination-guard] tool_loop_failed=%s tool_calls=%d intent=%s "
                    "write_done=%s → 注入反谎报声明",
                    tool_loop_failed, len(tool_calls), getattr(intent, "category", None), _write_done,
                )

            # ===== Phase 2: Synthesis（流式综合输出） =====
            # [snapshot] synthesis_start
            yield StreamEvent(type="synthesis_start", label="✨ 综合分析中...")

            # ⚠️ 2026-11-04: `final_text` 必须在 **Phase 2 之前**初始化。
            # 原实现在 1535 行 (Phase 4 之后) 才赋 "", 而 except 兜底块
            # (1674 行 `if rich_blocks and not final_text.strip()`) 会引用它 ——
            # 一旦 _synthesize_stream 抛异常 (例: 严格后端 400), 异常路径自己再
            # 抛 UnboundLocalError, 把原始错误盖掉并变成 HTTP 500。
            # 这正是「修上游缺陷会暴露下游缺陷」(类 20.220) 的掩盖层。
            final_text = ""
            synthesis_text = ""
            synthesis_blocks: list[RichBlock] = []
            async for evt in self._synthesize_stream(
                messages=messages,
                system=system,
                llm=llm,
                ctx=ctx,
                thinking_config=ctx.thinking_config,  # 2026-07-13 #P1: 透传
            ):
                if evt.type == "text_delta":
                    synthesis_text += evt.delta or ""
                elif evt.type == "rich_block" and evt.block:
                    synthesis_blocks.append(evt.block)
                    rich_blocks.append(evt.block)
                yield evt

            accumulated_text = synthesis_text

            # ===== Phase 3: Critique =====
            # 2026-07-15 #P2: fast mode (thinking_config.skip_critique=True) 跳过 critique + retry, 节省 0.5-3s
            critique_skipped = _has_thinking_config(ctx) and ctx.thinking_config.skip_critique
            # 2026-09-10 反假否认: 本轮无成功写但有上轮写事实 → 把事实喂给 critic,
            # 否则 follow_up/data_query 轮工具证据恒为"（无工具返回）", critic 无从
            # 核验模型是否否认了本会话里刚执行成功的操作 (trace 5697 自评 9/10 漏判根因)。
            _critic_grounding = ""
            if _fact_note and not has_successful_write(tool_calls):
                _critic_grounding = _fact_note
            if not critique_skipped:
                critique: CritiqueResult = await critique_response(
                    user_question=_last_user_text(messages),
                    intent=intent,
                    response_text=accumulated_text,
                    rich_blocks=rich_blocks,
                    tool_calls=tool_calls,
                    ctx=ctx,
                    extra_grounding=_critic_grounding,
                )
                # [snapshot] critique
                yield critique_to_sse_event(critique)
            else:
                logger.debug("[thinking_config] skip_critique=True, skipping Phase 3 critique")

            # ===== Phase 4: Retry（如需） =====
            retry_count = 0
            while (
                not critique_skipped
                and should_retry(critique)
                and retry_count < settings.AGENT_MAX_REFLECTION_RETRIES
            ):
                retry_count += 1
                # [snapshot] retry
                yield StreamEvent(
                    type="retry",
                    retry_reason=critique.suggestion or f"score {critique.score} < {settings.AGENT_REFLECTION_THRESHOLD}",
                    retry_count=retry_count,
                )
                # 注入建议到 system
                new_system = inject_suggestion_to_system(system, critique.suggestion)
                # 重新 synthesis
                retry_text = ""
                async for evt in self._synthesize_stream(
                    messages=messages,
                    system=new_system,
                    llm=llm,
                    ctx=ctx,
                    thinking_config=ctx.thinking_config,  # 2026-07-13 #P1: 透传
                ):
                    if evt.type == "text_delta":
                        retry_text += evt.delta or ""
                    yield evt
                # 重评
                critique = await critique_response(
                    user_question=_last_user_text(messages),
                    intent=intent,
                    response_text=retry_text,
                    rich_blocks=rich_blocks,
                    tool_calls=tool_calls,
                    ctx=ctx,
                )
                yield critique_to_sse_event(critique)
                accumulated_text = retry_text

            # final_text 已在 **Phase 2 之前**初始化 (2026-11-04): 异常兜底需要在
            # _synthesize_stream 抛错时就能安全访问它。此处不再重复赋值 ——
            # 否则会把 Phase 4 retry 已经写进去的正文又清空。

            # ===== Phase 4.4: 空综合强制重试 (2026-09-20) =====
            # 事故: "搜一下吧" 等 follow_up 轮 synthesis 返回空正文, 且 critique
            # 对空文本打分失败 (score=NULL → should_retry=False) → 重试机制整条
            # 失明, Phase 4.5 兜底只对"有 rich blocks"生效 → 用户看到 0 字回答,
            # 落库被 "content 不能为空" 拒绝 (4 连发实测)。
            # 本兜底确定性触发(不依赖 critique): 空正文强制重 synthesis 一次;
            # 仍空则服务端生成保底文本并补发 text_delta (所见即所存, 落库合法)。
            if not accumulated_text.strip():
                logger.warning("[Phase 4.4] synthesis 空正文, 强制重试一次")
                yield StreamEvent(
                    type="retry",
                    retry_reason="回答正文为空, 重试生成",
                    retry_count=1,
                )
                _empty_retry_system = (
                    system
                    + "\n\n【强制要求】上一轮你没有生成任何可见回答正文。本次必须直接输出给用户阅读的中文回答正文；"
                    "即使要说明限制或反问，也必须写出完整文字，严禁输出空回复。"
                )
                # 2026-09-21 根因实锤: qwen3.8 默认思考路径会间歇性把整轮生成耗在
                # reasoning 里且 content 为空 (直接探测: 默认 → content="", 追加
                # /no_think → 正文正常)。重试时对最后一条 user 消息追加软开关,
                # 强制跳过思考直接出正文 (qwen3 家族约定, 对其他模型无害)。
                retry_messages = list(messages)
                for _i in range(len(retry_messages) - 1, -1, -1):
                    _m = retry_messages[_i]
                    # 2026-09-21 实测: content 可能是 Anthropic 块列表 (非 str), 须防护
                    if _m.get("role") == "user" and isinstance(_m.get("content"), str):
                        _c = _m["content"].rstrip()
                        if "/no_think" not in _c:
                            retry_messages[_i] = {
                                **_m,
                                "content": (_c + " /no_think").strip(),
                            }
                        break
                empty_retry_text = ""
                async for evt in self._synthesize_stream(
                    messages=retry_messages,
                    system=_empty_retry_system,
                    llm=llm,
                    ctx=ctx,
                    thinking_config=ctx.thinking_config,
                ):
                    if evt.type == "text_delta":
                        empty_retry_text += evt.delta or ""
                    yield evt
                if empty_retry_text.strip():
                    accumulated_text = empty_retry_text
                else:
                    accumulated_text = (
                        "抱歉，这一轮我没有生成出回答正文（模型返回为空）。"
                        "你可以点击「重答」再试一次，或者换个问法描述你的需求。"
                    )
                    yield StreamEvent(type="text_delta", delta=accumulated_text)
                    logger.error("[Phase 4.4] 重试仍为空, 已下发服务端保底文本")


            # ===== Phase 4.5: 在 done 之前重算 text_without_json（retry 后文本可能已变）=====
            # 2026-06-15 修复元话语泄露：把"剥除 JSON 段 + fake tool_call + 元话语"的最终干净文本
            # 传给前端，让前端在 done 时**替换** content（流式过程已发出无法撤销）
            # 流程：accumulated_text → 剥 JSON 段 → 剥 fake tool_call → 剥元话语
            # 与 _synthesize_stream 内部后处理**完全镜像**——必须保持一致
            final_text, _ = _extract_rich_block_json(accumulated_text)
            final_text = _strip_fake_tool_calls(final_text)
            # 2026-07-15 #P2: 剥 qwen3:8b 内部 section marker (| tool___start | 等)
            final_text = _strip_qwen3_section_markers(final_text)
            # 2026-07-15 #P2 续: 剥 LLM 幻觉写出的 raw tool_result JSON envelope
            # (e.g. {"status":"success","content":"<原 query>\n\n## ..正文..."})
            # 必须放在 meta_thinking 之前 — envelope 内的 content 字段可能含元话语, 先剥 envelope 再剥 meta
            final_text = _strip_json_envelope(final_text)
            pre_strip_len = len(final_text)
            final_text = _strip_meta_thinking(final_text)
            meta_was_stripped = len(final_text) < pre_strip_len  # 元话语被剥掉了

            # 2026-06-15 兜底：text 为空，或 text 被元话语剥除后只剩残片 → 用 rich blocks 生成摘要
            # 防 LLM synthesis 只输出 ```json[...]``` 或只输出 fake tool_call，正文为空
            # 两个来源：
            # - rich_blocks（Phase 1 工具结果，RichBlock 对象列表）
            # - synthesis_json_blocks（Phase 2 JSON 段解析，dict 列表）
            # 注意：fallback 文本不走 _strip_meta_thinking（它是服务端生成的，不是 LLM 元话语）
            # 触发条件：
            # 1. final_text 为空（LLM 没写正文）
            # 2. meta_was_stripped 且有 rich blocks（LLM 写了"工具返回了..."元话语，剥掉后只剩残片）
            if not final_text.strip() or (meta_was_stripped and rich_blocks):
                _, synthesis_json_blocks = _extract_rich_block_json(accumulated_text)
                all_rb = []
                if rich_blocks:
                    all_rb.extend(rb.model_dump() if hasattr(rb, "model_dump") else rb for rb in rich_blocks)
                if synthesis_json_blocks and isinstance(synthesis_json_blocks, list):
                    all_rb.extend(synthesis_json_blocks)
                if all_rb:
                    fallback = _summarize_rich_blocks_for_empty_text(all_rb)
                    if fallback:
                        logger.info(
                            f"Phase 4.5 兜底：synthesis text 为空但有 {len(all_rb)} 个 rich block，"
                            f"自动生成 {len(fallback)} 字摘要"
                        )
                        # 直接用 fallback 作为 final_text，不走 _strip_meta_thinking
                        # 因为 fallback 是服务端生成的结构化摘要，不是 LLM 的元话语
                        final_text = fallback
                    else:
                        logger.warning(
                            f"Phase 4.5 兜底：{len(all_rb)} 个 rich block 但摘要生成为空"
                        )
                else:
                    logger.warning(
                        f"Phase 4.5 兜底：synthesis text 为空且无 rich blocks"
                        f"（rich_blocks={len(rich_blocks)}，synthesis_json_blocks={len(synthesis_json_blocks) if synthesis_json_blocks else 0}）"
                    )

            # ===== Phase 5: done =====
            duration_ms = int((time.monotonic() - t0) * 1000)
            # 2026-07-13 #P1: 三档 mode 反馈字段 (run 主入口, chosen_model 是 _synthesize_stream 内部变量不可见)
            _tc = ctx.thinking_config if _has_thinking_config(ctx) else None
            _model = (
                _tc.model if _tc and _tc.model
                else (settings.AGENT_SYNTHESIS_MODEL or settings.CLAUDE_MODEL or "unknown")
            )
            yield StreamEvent(
                type="done",
                duration_ms=duration_ms,
                session_id=ctx.trace.session_id if ctx.trace else None,
                text_without_json=final_text,
                mode=(_tc.mode if _tc else "balanced"),
                model=_model,
                thinking_tokens_used=0,
            )

        except asyncio.CancelledError:
            # 铁律 4：用户中断时 sanitize + 同步落库 + re-raise
            logger.warning("agentic_loop cancelled, sanitizing messages")
            _sanitize_pending_tool_uses(messages, reason="cancelled")
            raise  # 让上层 TraceCollector.__aexit__ 收到 exc_value 走同步落库
        except Exception as e:
            logger.error(f"agentic_loop failed: {e}", exc_info=True)
            # 2026-06-15 兜底：即使 synthesis 阶段失败（429/超时等），
            # 如果 Phase 1 工具结果有 rich blocks，仍生成文本摘要给用户
            # 防用户只看到空内容 + rich block 卡片
            if rich_blocks and not final_text.strip():
                rb_dicts = [rb.model_dump() if hasattr(rb, "model_dump") else rb for rb in rich_blocks]
                fallback = _summarize_rich_blocks_for_empty_text(rb_dicts)
                if fallback:
                    logger.info(f"异常兜底：{len(rich_blocks)} 个 rich block，自动生成 {len(fallback)} 字摘要")
                    yield StreamEvent(type="text_delta", delta=fallback)
                    # 2026-12-05 修复: 旧实现引用 thinking_config / chosen_model ——
                    # 两者都是 _synthesize_stream 的**局部名字**, 在 _run_legacy 里根本不存在
                    # ⇒ 兜底分支自己 NameError, 把原始异常盖掉并变成 HTTP 500
                    # (上方 2026-11-04 那条注释记的正是这个掩盖层, 当时只防了 final_text)。
                    # _run_legacy 有 ctx 形参 ⇒ 与正常路径(Phase 5)用同一套推导。
                    _tc = ctx.thinking_config if _has_thinking_config(ctx) else None
                    _model = (
                        _tc.model if _tc and _tc.model
                        else (settings.AGENT_SYNTHESIS_MODEL or settings.CLAUDE_MODEL or "unknown")
                    )
                    yield StreamEvent(
                        type="done",
                        duration_ms=int((time.monotonic() - t0) * 1000),
                        session_id=ctx.trace.session_id if ctx.trace else None,
                        text_without_json=fallback,
                        mode=(_tc.mode if _tc else "balanced"),
                        model=_model,
                    )
                    return  # 兜底成功，不 raise
            yield StreamEvent(type="error", code="AGENTIC_LOOP_ERROR", message=str(e))
            raise

    async def _synthesize_stream(
        self,
        messages: list[dict],
        system: str,
        llm: LLMClient,
        # 2026-12-05 修复: 本函数**需要 ctx** —— 下方 grounding 守卫
        # `_is_rich_block_grounded(rb_data, ctx)` 一直引用它, 而 2026-07-13 那次
        # "把 ctx 换成 thinking_config 形参"的修改漏了这一处 ⇒ ctx 成了未定义名字
        # ⇒ 只要模型在综合阶段吐出 rich_block, 这里就 NameError ⇒ 整次对话 500。
        ctx: ToolContext,
        # 2026-07-13 #P1: 三档 mode 反馈字段 (传 None 时 fallback balanced, 保持向后兼容)
        thinking_config=None,  # ThinkingConfig | None
    ) -> AsyncIterator[StreamEvent]:
        """流式综合输出 — 无 tools，仅生成最终答案

        2026-06-14 方案 C Stage 5 收尾增强：LLM 可在 synthesis 阶段输出
        末尾的 JSON 段（用 ```json fence 包裹）声明 rich_block 列表。
        每个 rich_block 含 type / data / title / summary / collapsed_by_default。

        Yields:
        - text_delta [increment] 流式 token（JSON 段也会被 yield 出来，
          前端 useChatStream 收 done 事件后清理 — 见 _synthesize_stream 末尾的
          post_process 逻辑）
        - rich_block [snapshot] 解析出的 rich_block 列表（LLM-driven collapsed_by_default）
        """
        kwargs = {
            "messages": messages,
            "system": system,
            "max_tokens": settings.AGENT_MAX_SYNTHESIS_TOKENS,
            "temperature": 0.5,
        }
        # 2026-07-13 #P1: 三档 mode — thinking_config 覆盖 settings 默认 (修复 synthesis_model_override 死代码)
        # _synthesize_stream 没 ctx 参数, 直接读 thinking_config 形参
        if thinking_config is not None:
            kwargs["max_tokens"] = thinking_config.max_tokens  # 覆盖 settings 默认
            chosen_model = thinking_config.model
        else:
            chosen_model = settings.AGENT_SYNTHESIS_MODEL or None  # 旧 behavior 向后兼容

        # 在 system 末尾追加 JSON 协议（让 LLM 知道可输出 rich_block 声明）
        # 2026-06-14 收官：4 条铁律防 LLM 凭空捏造 rich_block.data
        json_protocol = """

## 输出格式 (CRITICAL — 2026-06-14 收官)

### 铁律 1：rich_blocks.data 必须 grounded
- 任何 rich_block 的 data 内容必须严格来自本轮工具调用的真实返回结果
- 严禁编造成员姓名 / 研究方向 / 邮箱 / 技能 / 任务标题 / 会议标题 等任何字段
- 严禁使用 "暂无详细信息" / "待补充" / "建议查询" / "请查阅" 等占位符

### 铁律 2：工具返回空/错误时不出 rich_block
- 工具返回 status="error" 或 count=0 或 members=[] 时，**不要**为该工具生成 rich_block
- 用纯文字告诉用户"暂未找到相关信息"，或建议其他查询路径

### 铁律 3：能直接复述的不进 rich_block
- 成员姓名/研究方向等结构化字段已经在正文里说明白时，不要重复进 rich_block
- rich_block 留给"完整列表/可点击卡片/可交互"的场景

### 铁律 4：找不到任何工具结果时不要出 JSON 段
- 整段回答里没调用工具 / 工具全空 / 用户问的是闲聊 → 直接结束回答，**不要**出 ```json fence```

### 铁律 5（2026-06-14 收官）：综合阶段禁止写工具调用
- 不要再写 `<function=...>...`、`<tool_call>{...}</tool_call>`、`<function_calls>...` 等任何"伪工具调用"语法
- 工具调用已在前面阶段完成，本阶段只负责把工具结果**组织成自然语言回复**
- 如果你发现自己在写 `<function` 开头的内容 → 停下来，直接用自然语言写正文

### Schema
在回答末尾可选择性追加 JSON 段（用 ```json fence 包裹）声明结构化富文本块：
```json
{
  "rich_blocks": [
    {
      "type": "member" | "knowledge_ref" | "task_list" | "meeting" | ...,
      "title": "可选标题",
      "summary": "折叠态一行摘要（必填，建议 < 30 字）",
      "collapsed_by_default": false,
      "data": { ... 真实工具返回的字段 ... }
    }
  ]
}
```

注意：除非长列表（> 5 项），否则 collapsed_by_default 设为 false（默认展开，用户第一眼看到真实数据）。
"""
        # 2026-06-14 收官：检查本轮所有工具结果是否都为空
        # 如果是，注入显式"无可用数据"提示，逼模型不要 fake 写 tool_call，直接回答
        empty_tools = []
        for msg in messages[-6:]:  # 只看最后几轮
            if msg.get("role") == "user":
                content = msg.get("content", [])
                if isinstance(content, list):
                    for blk in content:
                        if isinstance(blk, dict) and blk.get("type") == "tool_result":
                            inner = blk.get("content", "")
                            # 检查 tool_result 是否表示"无数据"
                            try:
                                inner_data = json.loads(inner) if isinstance(inner, str) else inner
                                if isinstance(inner_data, dict):
                                    count = inner_data.get("count", 0)
                                    if count == 0 or inner_data.get("status") == "error":
                                        empty_tools.append(blk.get("tool_use_id", "?"))
                            except Exception as e:
                                # W83 B-1 P1-4: 不再静默吞错. json.loads 失败意味着
                                # tool_result 格式异常 — 可能是 LLM 输出 garbage 或
                                # 工具返回非 JSON. 打 warning 暴露给监控,
                                # 但不阻断 (e.g. 单条 inner 不是 JSON 不影响整轮).
                                # W83 B-1 P1-4 累积: empty_tools 解析失败的 tool 也算空,
                                # 让模型看到"数据缺失"警告, 防止编造.
                                logger.warning(
                                    "tool_result inner parse failed (tool_use_id=%s, error=%s), treat as empty",
                                    blk.get("tool_use_id", "?"), e,
                                )
                                empty_tools.append(blk.get("tool_use_id", "?"))
        if empty_tools:
            kwargs["system"] = kwargs["system"] + (
                "\n\n## ⚠️ 数据缺失警告\n"
                f"本轮工具调用（{len(empty_tools)} 个）全部返回空/错误。**严禁**再次 fake 写工具调用语法，"
                "直接告诉用户：本地知识库和联网都没找到相关资料，**不要**编造。\n"
                "如果用户允许，可以把对话保存为新知识。"
            )

        # 2026-11-04 P0: Phase 2 综合调用**不带 tools**(下方 maybe_dump 也注明"Phase 2 没有
        # tools"), 但 system 里的「工具调用黄金规则」仍硬性要求"问成员必须先调
        # query_members"。模型被要求调工具却拿不到任何工具定义时, M3.x 这类 reasoning
        # 模型会按训练格式**把工具调用写成正文**, 用户直接看到乱码标记, 且该文本进入
        # 会话历史后会被当"示范"反复喂给模型 => 自我强化 (实测: 清空历史后
        # tool_rounds_used 从 0 变 2、答案恢复正常)。
        #
        # 上方 1766 的「数据缺失警告」只覆盖"跑过工具但返回空"; 而 recommend_person /
        # data_query / execute_action / casual_chat 这些意图在 930 行**整个跳过 Phase 1**,
        # 走不到那条分支 => 这里无条件补同一类禁令。措辞刻意不写具体标记字面量,
        # 避免这些字符串进入 prompt/日志后被会话净化器 (core/message_sanitizer.py) 命中。
        kwargs["system"] = kwargs["system"] + (
            "\n\n## 本轮不可调用工具\n"
            "本轮**没有任何工具定义可用**（工具调用阶段已结束，或未触发）。\n"
            "**严禁**输出任何形式的工具调用语法、调用标记、或"
            "「函数名 + JSON 参数」这类片段 —— 它们不会被执行，会作为乱码直接呈现给用户。\n"
            "请基于上面已有的上下文与工具结果直接回答；"
            "若上下文不足以回答，如实说明缺少哪类信息并建议下一步动作，"
            "**不要编造，也不要假装调用工具**。"
        )

        try:
            # 2026-07-02 Phase I.3 取证: dump LLM 真实输入 (synthesis 阶段)
            maybe_dump(
                messages=messages,
                system=kwargs.get("system", ""),
                tools=None,  # Phase 2 没有 tools
                model=chosen_model or "unknown",
                phase_label="phase2-synth",
                # 2026-12-05: 综合阶段没有"第几轮"的概念 —— round_idx 是 _run_legacy 的
                # 循环变量, 在本函数里**从未定义**。旧写法 `"round_idx" in dir()` 恒为 False
                # ⇒ 永远写 -1, 却看起来像"有值时用真值"。直接写死, 别用 dir() 探测。
                extra={"round_idx": -1},
            )
            # llm.stream() 是 AsyncIterator（不是 async context manager），
            # 正确用法：async for 拿 stream 后再 async with
            # 2026-06-14 Stage 5 收尾：mimo 等思考型模型显式禁用 thinking（避免只返 thinking）
            # 2026-09-21: ollama 后端综合改走【非流式】— 0.33.3 的 /v1 流式路径忽略
            # think=false 且 reasoning-only 流导致空正文 (实测: 非流式 think=false
            # 0.99s 出正文; 流式同参 7min 挂起)。全文到手后切片成 text_delta 下发,
            # 上游持久化/UI 协议不变。
            if getattr(settings, "LLM_BACKEND", "") == "ollama" and getattr(
                settings, "OLLAMA_DISABLE_THINKING", True
            ):
                resp = await llm.complete(
                    **kwargs,
                    model=chosen_model,
                )
                accumulated = "".join(
                    getattr(_blk, "text", "")
                    for _blk in (getattr(resp, "content", None) or [])
                    if getattr(_blk, "type", "") == "text"
                )
                for _i in range(0, len(accumulated), 32):
                    yield StreamEvent(type="text_delta", delta=accumulated[_i : _i + 32])
                text_without_json, rich_blocks = _extract_rich_block_json(accumulated)
                text_without_json = _strip_fake_tool_calls(text_without_json)
                text_without_json = _strip_qwen3_section_markers(text_without_json)
                text_without_json = _strip_json_envelope(text_without_json)
                text_without_json = _strip_meta_thinking(text_without_json)
                for _rb in rich_blocks:
                    yield StreamEvent(type="rich_block", block=_rb)
                return
            async for stream in llm.stream(
                **kwargs,
                model=chosen_model,
                # thinking_config 形参决定是否开思考; ctx 只用于 grounding 守卫
                thinking=(thinking_config.thinking if thinking_config is not None else {"type": "disabled"}),
            ):
                async with stream as s:
                    accumulated = ""
                    async for event in s:
                        if event.type == "content_block_delta" and event.delta.type == "text_delta":
                            delta = event.delta.text
                            accumulated += delta
                            # [increment] text_delta
                            yield StreamEvent(type="text_delta", delta=delta)

            # ===== 后处理：解析 LLM 末尾的 JSON 段 =====
            # accumulated 来自流式 text_delta（直接累加 token），不走 thinking block
            # 这里的 _extract_rich_block_json 解析末尾 ```json``` 段，与 thinking 无关
            text_without_json, rich_blocks = _extract_rich_block_json(accumulated)
            # 2026-06-14 收官：synthesis 阶段也剥除 fake tool_call XML（防狼到用户看到）
            # Phase 1 已经被 _parse_fake_tool_calls 解析并 dispatch，但模型在 synthesis 阶段
            # 可能再次写出 fake tool_call（从训练里学来的输出格式），必须清掉
            text_without_json = _strip_fake_tool_calls(text_without_json)
            # 2026-07-15 #P2: 剥 qwen3:8b 内部 section marker (| tool___start | 等)
            text_without_json = _strip_qwen3_section_markers(text_without_json)
            # 2026-07-15 #P2 续: 剥 LLM 幻觉写出的 raw tool_result JSON envelope
            # (e.g. {"status":"success","content":"<原 query>\n\n## ..正文..."})
            # 必须放在 meta_thinking 之前 — envelope 内的 content 字段可能含元话语, 先剥 envelope 再剥 meta
            text_without_json = _strip_json_envelope(text_without_json)
            # 2026-06-15 修复：剥除 LLM 写在正文开头的元话语/thinking 文本
            # 即使 prompts.py 加了硬规则，LLM 偶尔仍会输出"我需要..."、"用户问的是..."、
            # "开始回答吧"等内部独白。后端兜底剥除，避免泄露到用户视野
            text_without_json = _strip_meta_thinking(text_without_json)
            # 同步剥除 rich_blocks 里 data 含 fake XML 的（防御性，正常不该有）
            for rb_data in rich_blocks:
                # Grounded 守卫：type=member 必须有真实姓名来自工具结果
                # 2026-06-14 收官：grounding 守卫 — type=member 必须有真实姓名来自工具结果
                if not _is_rich_block_grounded(rb_data, ctx):
                    logger.warning(
                        f"dropping ungrounded rich_block: type={rb_data.get('type')} "
                        f"name={rb_data.get('data', {}).get('name')!r} "
                        f"seen_names={list(ctx.seen_member_names)[:5]}"
                    )
                    continue
                try:
                    rb = RichBlock(
                        type=rb_data.get("type", "fallback"),
                        data=rb_data.get("data", {}),
                        title=rb_data.get("title"),
                        summary=rb_data.get("summary"),
                        # 2026-06-14 收官：默认 False（展开），让用户第一眼看到数据
                        collapsed_by_default=rb_data.get("collapsed_by_default", False),
                    )
                    # [snapshot] rich_block
                    yield StreamEvent(type="rich_block", block=rb)
                    logger.info(
                        f"synthesis 输出 rich_block: type={rb.type} "
                        f"collapsed={rb.collapsed_by_default}"
                    )
                except Exception as e:
                    logger.warning(f"解析 rich_block JSON 失败: {e}")

            # 把 JSON 段从 text 中删掉（前端展示不显示）
            if text_without_json != accumulated:
                # 通过一个特殊 type=text_delta 但 delta 为负长度标识需要清理
                # 前端 useChatStream 在 done 后会用 synthesis_text（来自 to_dict）作为最终展示
                # 流式过程中 text_delta 已发出，无法撤销 — 这是已知限制
                # 兜底：把去掉 JSON 后的纯文本也发一个空 delta 标记
                logger.info(
                    f"synthesis 后处理：删掉 {len(accumulated) - len(text_without_json)} 字符 JSON 段"
                )
        except Exception as e:
            logger.error(f"_synthesize_stream failed: {e}", exc_info=True)
            raise


# ============================================================================
# 辅助函数
# ============================================================================


def _last_user_text(messages: list[dict]) -> str:
    """从最后一条 user 消息提取纯文本"""
    for msg in reversed(messages):
        if msg.get("role") == "user":
            content = msg.get("content", "")
            if isinstance(content, str):
                return content
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "text":
                        return block.get("text", "")
    return ""


# 2026-09-10 指代锚定 (实测第 2 组 R3: 上轮答案是韩重阳, "他手上还有其他任务吗"
# 被模型查成列表第一人胡小琪 — 上下文里有信息但 14b 不去用, 提示词只能压概率)。
# 工程补刀: 从上一轮 assistant 回答里正则抽实体, 显式注入本轮上下文, 把
# "模型自己回看上文找实体" 这一步挪到代码里。
_PRONOUN_RE = re.compile(
    r"(他|她|它|他们|她们|这条|那条|这个任务|那个任务|这位|那人|"
    r"刚才那?个|刚刚那?个|上面那?个|前面那?个|此任务|该任务|它的)"
)
_LAST_RESP_PATTERNS = (
    re.compile(r"负责人[:：]\s*([^\s,，。;；、()（）\[]+)"),
    re.compile(r"【([^】]{2,12})】"),
    re.compile(r"[「【]([^」】]{2,25})[」】]"),
    re.compile(r"\*\*([^*]{2,20})\*\*"),
)
# "负责人：X" / "主持人：X" / "由 X 主持" — 角色标注的人物 (指代最强信号)
_MEMBER_LABEL_RE = re.compile(
    r"(?:负责人|主持人|分配给|经办人|执行人|由)\s*[:：是为]?\s*\**([一-龥]{2,6})"
)


def _extract_prev_round_entities(messages: list[dict]) -> tuple[list[str], list[str]]:
    """从最近最多 3 条 assistant 回答抽 (人物, 任务/标题) 候选实体。

    2026-09-10 e2e 实测纪律:
    - 实体源优先级: tool_trace 里 tool_use.input 的实体 (模型上轮自己解析过的
      权威值, 上轮查了 assignee_name=韩重阳 → "他"几乎必指他) > "负责人：X"
      角色标注 > 文本首现人名。
    - 不能只看最后一条 assistant — R2 答案常是"是否需要查看他…"的元话术轮,
      实体在前面的实质回答里。
    - 更早轮大列表首名≠本轮主语 → 文本兜底只信最近一条 (fail-closed 宁缺勿错)。
    - 收敛为单锚点: 注入多候选 = 没锚 (模型仍挑错)。
    """
    roster = _member_names_cache()
    _title_stop = ("进行中任务", "已完成任务", "待办任务", "任务列表", "无", "暂无")
    _person_keys = ("assignee_name", "member_name", "name")
    _title_keys = ("title_keyword", "keyword", "project_name", "query")
    tool_names: list[str] = []
    tool_titles: list[str] = []
    labeled: list[str] = []
    found: list[tuple[int, int, str]] = []  # (轮距, 首现位置, 名字)
    titles: list[str] = []
    scanned = 0
    src0_checked = False  # 源 0 只看最近一条有 trace 的回答, 查过即关闸 (见下方纪律)
    for msg in reversed(messages):
        if msg.get("role") != "assistant":
            continue
        content = msg.get("content", "")
        if isinstance(content, list):
            content = "".join(
                b.get("text", "") for b in content
                if isinstance(b, dict) and b.get("type") == "text"
            )
        if not isinstance(content, str):
            content = ""
        # 源 0 (最高优先): tool_trace.tool_use.input 实体 (只取最近一条有 trace 的)
        # 2026-09-12 实测 (§7 "他手上" 锚成杜同贺) 双纪律:
        # ① 查过即关闸 — 最近有 trace 的一轮没产出实体也不许继续翻更早轮, 否则
        #    §2 轮的工具入参 (assignee_name=当前用户) 会跨轮污染 §7 的"他";
        # ② 入参实体必须出现在该轮回答文本里 — 代词指代的是用户看到的主题,
        #    模型内部自查过但没写进回答的实体不算 (§2 "你当前没有…" 文本无杜同贺)。
        if not src0_checked:
            tt = msg.get("tool_trace")
            if isinstance(tt, str):
                try:
                    tt = json.loads(tt)
                except Exception:
                    tt = None
            trace = tt.get("trace", []) if isinstance(tt, dict) else []
            if trace:
                src0_checked = True
            for ev in trace:
                if not isinstance(ev, dict) or ev.get("type") != "tool_use":
                    continue
                tin = ev.get("input")
                if not isinstance(tin, dict):
                    continue
                for k, v in tin.items():
                    if not isinstance(v, str) or not v.strip():
                        continue
                    # 引号统一剥掉: 模型有时把标题带引号传参 ("互联网ppt"), 注入时
                    # 保留引号会污染锚定文本 (2026-09-12 回放 §7 titles 带 ASCII 引号)
                    v = v.strip().strip("\"'“”‘’")
                    if not v:
                        continue
                    # 只信"用户看得见"的实体: 该轮回答为空或没提到这个值, 说明是
                    # 模型内部自查 (如 get_member_profile 试探), 不算上轮主题
                    if not content or v not in content:
                        continue
                    if k in _person_keys and v in roster and v not in tool_names:
                        tool_names.append(v)
                    elif (k in _title_keys and v not in tool_titles
                            # 疑问词/碎片不是标题 (stress4 实测 "几个" 被当标题注入)
                            and not re.search(r"哪|几|什么|多少|怎么|如何|谁|吗|呢", v)):
                        tool_titles.append(v.strip("\"'“”‘’"))
        if len(content) < 8:
            continue
        scanned += 1
        labeled += [m.strip(" ：:*") for m in _MEMBER_LABEL_RE.findall(content)]
        if scanned == 1:
            for n in roster:
                p = content.find(n)
                if p >= 0:
                    found.append((scanned, p, n))
        if not titles:
            for pat in _LAST_RESP_PATTERNS:
                for m in pat.findall(content):
                    m = m.strip(" ：:*\"'“”‘’")
                    if (m and m not in roster
                            and not any(s in m for s in _title_stop)
                            and not re.search(r"时间|截止|进度|状态|注[：:]|\d{4}", m)
                            # 计数短语不是任务标题 ("7 项任务"/"2 项已完成" — 加粗样式误抓)
                            and not re.match(r"^\d+\s*[项个条]", m)
                            and 2 <= len(m) <= 25 and m not in titles):
                        titles.append(m)
        if scanned >= 3:
            break
    earliest: dict[str, tuple[int, int]] = {}
    for round_i, p, n in found:
        cur = earliest.get(n)
        if cur is None or (round_i, p) < cur:
            earliest[n] = (round_i, p)
    found_sorted = sorted(earliest, key=lambda n: earliest[n])
    names = [n for n in dict.fromkeys(tool_names + labeled + found_sorted) if n in roster]
    out_titles = list(dict.fromkeys(tool_titles + titles))
    return names[:1], out_titles[:2]


_MEMBER_NAMES: list[str] = []
_MEMBER_NAMES_TS = 0.0


def _member_names_cache() -> list[str]:
    """成员姓名的进程内 10 分钟缓存 (query 时同步取, 避免每轮打库)。

    拉不到 (无 DB/首次) 返 [] → 调用方退化到纯文本模式抽取。
    """
    global _MEMBER_NAMES, _MEMBER_NAMES_TS
    import time as _t
    if _MEMBER_NAMES and _t.time() - _MEMBER_NAMES_TS < 600:
        return _MEMBER_NAMES
    try:
        import psycopg2
        from app.config import settings
        dsn = settings.DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://")
        with psycopg2.connect(dsn, connect_timeout=2) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT name FROM members WHERE is_active = true")
                _MEMBER_NAMES = [r[0] for r in cur.fetchall()]
        _MEMBER_NAMES_TS = _t.time()
    except Exception:
        pass  # best-effort: 拉不到就用旧值或空
    return _MEMBER_NAMES


# 2026-09-10 核验问句触发词: 用户回头确认"上轮那个操作做了吗/写上了吗/原话是什么"。
# 命中且上轮有写操作成功事实 → 注入确定性事实, 防模型凭历史叙述假否认。
_VERIFY_RE = re.compile(
    r"(刚才|刚刚|之前|上(一?次|轮)|那条|那个|那件).{0,12}?"
    r"(写|加|改|删|建|记|更新|设置|添加|提交|保存|删除)"
    r"|(写|加|改|删|建|记|更新|设置|添加|保存).{0,4}(上了|好了|成功|完成|没|没有|了吗|了没|了没有)"
    r"|(操作|修改|变更|备注|任务).{0,6}(成功|完成|生效|执行|落实)(了)?(吗|没|没有)"
    r"|(原话|原文|内容|描述|备注).{0,6}(是|是什么|写)(什么|的什么)"
)


def _looks_like_verification(question: str) -> bool:
    """本轮问题是否在核验上一轮某个写操作是否真的执行了。"""
    q = (question or "").strip()
    if not q:
        return False
    return bool(_VERIFY_RE.search(q))


def _last_write_fact_note(ctx: ToolContext, messages: list[dict]) -> str:
    """上轮写操作成功 + 本轮是核验问句 → 返回确定性事实提示; 否则 ''。

    事实来源 ctx.last_write_fact (micro_bubble_agent 从 session meta 读入并透传),
    不经 LLM 复述, 是对"工具是否真改库"的唯一可信记录。
    """
    fact = getattr(ctx, "last_write_fact", None)
    if not isinstance(fact, dict) or not fact.get("tool"):
        return ""
    if not _looks_like_verification(_last_user_text(messages)):
        return ""
    lines = [
        "[系统确定性事实] 上一轮本会话已成功执行一次写操作 (来自工具执行日志, 非模型复述):",
        f"- 工具: {fact.get('tool')}",
    ]
    for k in ("task_id", "new_status", "description_tail", "title", "message", "note_written"):
        v = fact.get(k)
        if v not in (None, ""):
            lines.append(f"- {k}: {v}")
    lines.append(
        "用户本轮在追问该操作是否完成。**必须以上述事实为准如实回答**: "
        "该操作确已执行成功, 严禁回答'还没写上/没操作/还没来得及/未执行'等否定上轮操作的假否认; "
        "如需复述改动后的原文, 直接引用 description_tail/message 等字段真实内容, 不要臆造。 "
        "若用户改口要'重新加/再改', 则正常走本轮工具流程。"
    )
    return "\n".join(lines)


def _pronoun_anchor_note(messages: list[dict]) -> str:
    """本轮问题含代词且上文有实体 → 返回锚定提示; 否则 ''"""
    q = _last_user_text(messages)
    if not q or not _PRONOUN_RE.search(q):
        return ""
    names, titles = _extract_prev_round_entities(messages)
    if not names and not titles:
        return ""
    parts = []
    if names:
        parts.append(f"人物：{'、'.join(names)}")
    if titles:
        parts.append(f"任务/标题：{'、'.join(titles)}")
    return (
        "[系统锚定] 用户本轮问题含指代词, 上一轮回答中的实体是 "
        + "；".join(parts)
        + "。填工具参数时优先使用上述实体 (如 assignee_name 用上面的人物名), "
        "不要换成列表里其他人名。若指代对象明显不属于上述实体, 直接反问用户澄清。"
    )


def _extract_rich_block_json(accumulated_text: str) -> tuple[str, list[dict]]:
    """从 LLM 输出末尾的 ```json ... ``` 段提取 rich_block 列表

    返回 (text_without_json, rich_blocks)
    - text_without_json: 删除 JSON 段后的纯文本（供前端展示）
    - rich_blocks: 解析出的 rich_block 数据列表

    行为：
    - 找不到 JSON 段：返回 (原文本, [])
    - JSON 解析失败：返回 (原文本, [])  + logger.warning
    - JSON 解析成功：返回 (删掉 JSON 段后的文本, [blocks])
    """
    import json as _json
    import re

    # 匹配末尾的 ```json ... ``` 段（不区分大小写）
    # 允许 JSON 段在文本任意位置但必须以 ```json 开始
    pattern = re.compile(r"```json\s*\n?(.+?)\n?```", re.DOTALL | re.IGNORECASE)
    matches = list(pattern.finditer(accumulated_text))
    if not matches:
        return accumulated_text, []

    # 仅取最后一个 JSON 段（避免误判文本中出现的 ```json 片段）
    last_match = matches[-1]
    json_str = last_match.group(1).strip()
    text_without_json = (
        accumulated_text[: last_match.start()].rstrip()
        + accumulated_text[last_match.end() :]
    )

    try:
        parsed = _json.loads(json_str)
    except _json.JSONDecodeError as e:
        logger.warning(f"_extract_rich_block_json: JSON 解析失败: {e}")
        return accumulated_text, []

    if not isinstance(parsed, dict):
        return text_without_json, []
    blocks = parsed.get("rich_blocks", [])
    if not isinstance(blocks, list):
        return text_without_json, []
    # 给每个 block 补 collapsed_by_default 缺省值（2026-06-14 收官：默认展开）
    for block in blocks:
        if isinstance(block, dict) and "collapsed_by_default" not in block:
            block["collapsed_by_default"] = False

    # 2026-06-15 修复：text 为空但有 rich block → 自动从 rich block 生成文本摘要
    # 防 LLM 把所有内容都塞进 JSON 段，正文一个字不写，用户只看到 "👥 成员 1 人 ▸ 展开"
    if not text_without_json.strip() and blocks:
        fallback = _summarize_rich_blocks_for_empty_text(blocks)
        if fallback:
            logger.info(
                f"synthesis 兜底：text 为空但有 {len(blocks)} 个 rich block，"
                f"自动生成 {len(fallback)} 字摘要"
            )
            text_without_json = fallback

    return text_without_json, blocks


def _summarize_rich_blocks_for_empty_text(blocks: list) -> str:
    """当 LLM 只输出 rich block JSON 没写文本时，从 rich block 数据生成简洁摘要

    覆盖类型（2026-06-15 当前 12 类 Rich Block 中的高频 4 类）：
    - member: "找到 N 位成员：姓名1（方向1）、姓名2（方向2）..."
    - task_list: "有 N 个任务在进行中..."
    - meeting: "找到 N 个相关会议：标题1、标题2..."
    - knowledge_ref: "找到 N 篇相关知识..."

    其他类型（formula/hypothesis/transcript/chart/fallback/project_summary）：
    返回通用提示
    """
    if not blocks:
        return ""
    parts = []
    for block in blocks:
        if not isinstance(block, dict):
            continue
        btype = block.get("type", "")
        bdata = block.get("data") or {}

        if btype == "member":
            members = bdata.get("members") or []
            if not members:
                parts.append("暂未找到相关成员")
                continue
            n = len(members)
            if n == 1:
                m = members[0]
                name = m.get("name", "")
                ra = m.get("research_area") or "未明确研究方向"
                parts.append(f"找到 1 位成员：**{name}**，研究方向是 **{ra}**")
            else:
                names_with_ra = []
                for m in members[:5]:
                    name = m.get("name", "")
                    ra = m.get("research_area") or "未明确"
                    names_with_ra.append(f"**{name}**（{ra}）")
                more = f"等共 {n} 位" if n > 5 else f"共 {n} 位"
                parts.append(f"找到 {more}：" + "、".join(names_with_ra))

        elif btype == "task_list":
            tasks = bdata.get("tasks") or []
            n = len(tasks)
            if not tasks:
                parts.append("暂未找到相关任务")
            else:
                parts.append(f"找到 {n} 个相关任务")

        elif btype == "meeting":
            meetings = bdata.get("meetings") or []
            n = len(meetings)
            if not meetings:
                parts.append("暂未找到相关会议")
            else:
                titles = [m.get("title", "") for m in meetings[:3] if m.get("title")]
                more = f"等共 {n} 个" if n > 3 else f"共 {n} 个"
                if titles:
                    parts.append(f"找到 {more}会议：" + "、".join(f"《{t}》" for t in titles))
                else:
                    parts.append(f"找到 {n} 个相关会议")

        elif btype == "knowledge_ref":
            refs = bdata.get("refs") or bdata.get("items") or []
            n = len(refs)
            if not refs:
                parts.append("暂未找到相关知识")
            else:
                parts.append(f"找到 {n} 篇相关知识")

        elif btype in ("formula", "hypothesis", "transcript", "chart", "fallback", "project_summary"):
            title = block.get("title") or "相关内容"
            parts.append(f"已为您整理：{title}")
        else:
            # 未知类型：给通用提示
            title = block.get("title") or "相关内容"
            parts.append(f"已为您整理：{title}")

    return "\n\n".join(parts) if parts else ""


def _is_rich_block_grounded(rb_data: dict, ctx) -> bool:
    """2026-06-14 收官：校验 LLM 输出的 rich_block.data 是否 grounded in tools

    当前规则（保守）：
    - type=member: data 里的 name 必须在 ctx.seen_member_names 里（防 LLM 编造姓名）
    - type=task_list: 暂放行（任务名幻觉检测成本高，留给 critic 打分）
    - type=meeting / project / knowledge_ref 等: 暂放行
    - type=fallback / 其他: 放行
    """
    if not isinstance(rb_data, dict):
        return True  # 让 Pydantic 构造时自己报错
    rb_type = rb_data.get("type")
    if rb_type != "member":
        return True
    data = rb_data.get("data") or {}
    if not isinstance(data, dict):
        return False
    name = data.get("name")
    mid = data.get("id")
    # 必须有 name 或 id
    if not name and not mid:
        return False
    # 名字必须 grounded（在 ctx.seen_member_names 集合里）
    if isinstance(name, str) and name.strip():
        if ctx is None or not hasattr(ctx, "seen_member_names"):
            return False
        if name.strip() not in ctx.seen_member_names:
            return False
    # id 必须 grounded
    if isinstance(mid, int) and mid > 0:
        if ctx is None or not hasattr(ctx, "seen_member_ids"):
            return False
        if mid not in ctx.seen_member_ids:
            return False
    return True


def _block_dump(block) -> dict:
    """把 Anthropic content block 转 dict"""
    if hasattr(block, "model_dump"):
        return block.model_dump()
    if isinstance(block, dict):
        return block
    return {"type": getattr(block, "type", "unknown"), "text": getattr(block, "text", str(block))}
