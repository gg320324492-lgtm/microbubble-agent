"""知识图谱域工具（v3 迁移）

迁移自 core.py._execute_tool：
- explore_knowledge_graph (line 1058)
"""

import logging
from typing import Optional

from pydantic import BaseModel, Field

from app.agent.tool_registry import ToolContext, tool

logger = logging.getLogger("microbubble.agent.tools.graph")


class ExploreKnowledgeGraphInput(BaseModel):
    entity_name: str = Field(..., min_length=1, description="实体名称（如'微纳米气泡'、'zeta电位'）")
    hops: int = Field(1, ge=1, le=3, description="遍历跳数（默认 1，最大 3）")


class ExploreKnowledgeGraphOutput(BaseModel):
    status: str
    entity: Optional[str] = None
    nodes: list[dict] = Field(default_factory=list)
    edges: list[dict] = Field(default_factory=list)
    rich_block_type: Optional[str] = None


@tool(
    name="explore_knowledge_graph",
    description="探索知识图谱。当用户询问实体之间的关系、某个概念的关联知识、多跳推理等时使用。",
    input_model=ExploreKnowledgeGraphInput,
    output_model=ExploreKnowledgeGraphOutput,
)
async def explore_knowledge_graph(input: ExploreKnowledgeGraphInput, ctx: ToolContext) -> dict:
    """知识图谱查询（PostgreSQL knowledge_entities + entity_co_occurrence）

    2026-12-17: 图谱链路统一到 PostgreSQL：
    - knowledge_entities 存 SPO 三元组（2126 行）
    - entity_co_occurrence 存共现边（5874 行）
    - hops 只用于扩大返回规模；PG 实现提供 1 跳共现邻域。
    """
    from app.services.entity_service import EntityService

    svc = EntityService(ctx.db)
    found = await svc.search_entities(
        keyword=input.entity_name,
        page=1,
        page_size=5,
    )
    items = found.get("items") or []
    if not items:
        return {
            "status": "success",
            "entity": input.entity_name,
            "nodes": [],
            "edges": [],
        }

    graph = await svc.get_entity_graph(
        entity_id=items[0]["id"],
        limit=min(100, max(20, input.hops * 25)),
    )
    return {
        "status": "success",
        "entity": input.entity_name,
        "nodes": graph.get("nodes", []),
        "edges": graph.get("edges", []),
    }
