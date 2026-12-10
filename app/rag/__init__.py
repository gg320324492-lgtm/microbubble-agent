"""app/rag — Hybrid RAG Stack 能力层

在现有手写 RAG 栈 (app/services/knowledge_qa_service.py 等 Layer 1)
之上提供一组框架能力配置与 Intent 路由。

⚠️ 本层**不依赖 LangChain，也不依赖 LlamaIndex**：
- langchain 四包已于 2026-10-12 整体移除 (见 requirements.txt「LangChain 家族」段)；
- LlamaIndex 五包已于 2026-12-11 整体移除 —— 唯一使用者
  dense_sparse_routing.py / multimodal_parser.py 经 import blocker 实测零调用方后删除，
  本文件早期 docstring 的「LlamaIndex 仍在用」已不再成立。

模块:
- config.py — 框架能力开关 + 框架配置 (LangFuse / Reranker / Query Cache 等)
- intent_classifier.py — Query 意图分类 (hybrid_retriever 使用)
- intent_router.py — 意图 → 召回权重路由 (hybrid_retriever 使用)
"""
