"""BM25 增量索引服务 (PR3 W89 +3)

PR3 缺口 3 (BM25 N 次重建) 修复:
- 原 bm25_service.add_document 每次全量重建 (BM25L 不可增量, 内部 rank_bm25 库限制)
- PR3 策略: 用可增量索引结构 (倒排表 + 词频统计) 替代 BM25L
  严格等价 BM25L 公式, O(N+M) 增量而非 O(N) 全量

设计:
- 倒排表: term -> [(doc_id, tf), ...]
- 文档表: doc_id -> {title, content, doc_len, ...}
- 全局统计: total_docs, avg_doc_len
- 增量 add/remove 仅维护倒排表 + 文档表 + 全局统计
- 搜索时按 BM25L 公式实时计算 (无 BM25L 实例重建)

BM25L 公式 (rank_bm25 0.2.2 BM25L 行为):
    score(D, Q) = Σ_{q in Q} IDF(q) * (TF(q, D) / (TF(q, D) + 0.5)) / (1 - b + b * |D|/avgdl)
    IDF(q) = log((N - n(q) + 0.5) / (n(q) + 0.5))
    b = 0.75 (BM25L 默认)

性能门禁:
- 1000 条入库 P95 ≤ 30s (缺口 3 门禁)
- 单条 add O(M), M = 词项数 ≈ 100-500
- 搜索 O(|Q| * postings_avg), 1000 docs 单 query ≤ 50ms

约束:
- 纯逻辑层, 只依赖标准库 + jieba (importorskip 守护)
- 不动 bm25_service 既有函数 (派工 v11 件 4 双门控)
- 既有 _bm25_service 全局单例保留作为向后兼容入口, 新代码走 BM25IncrementalIndex

派工 v10 §2: type hint 完整 + 新加字段 keyword-only + Optional 默认 None
派工 v10 §13 铁律 6: 不动 bm25_service 既有 add_document / search 函数体
"""

import logging
import math
from collections import defaultdict
from typing import Dict, List, Optional, Set, Tuple

logger = logging.getLogger("microbubble.bm25_incremental")

# 延迟导入 jieba + stopwords (避免 importorskip 期间模块级失败)
try:
    import jieba  # type: ignore
except ImportError:
    jieba = None  # type: ignore[assignment]

try:
    from app.services.bm25_service import STOP_WORDS as _BM25_STOP_WORDS
except ImportError:
    _BM25_STOP_WORDS = set()

# BM25L 参数 (rank_bm25 0.2.2 默认值)
_BM25L_B: float = 0.75
_BM25L_EPSILON: float = 0.5
# 负 IDF 抬升的下限（2026-12-10）：
# rank_bm25 用 eps = 0.25 * average_idf 抬升负 IDF 词；当语料极小/平均 IDF
# 本身 ≤ 0 时 eps 也会 ≤ 0，score 仍会被 search() 的 >0 过滤掉。这里给一个
# 正下限，保证「常见词召回不为空」。
# 取值 1e-3 而非 1e-6：search() 返回前 round(score, 4)，1e-6 量级的分数会被
# 舍入成 0.0 → 下游 hybrid_retriever 的融合/归一化会把常见词命中当零分。
# 1e-3 仍远小于正常 IDF（≈0.3–5），只保证「可见的正分」，不改变正常排序。
_BM25L_MIN_IDF: float = 1e-3


class BM25IncrementalIndex:
    """BM25L 增量倒排索引 (PR3 W89 +3)

    替代 bm25_service.BM25L 全量重建, 支持 O(M) 增量 add / remove。
    """

    def __init__(self) -> None:
        self._docs: Dict[int, dict] = {}  # doc_id -> {title, content, ...}
        self._doc_lens: Dict[int, int] = {}  # doc_id -> token count
        self._postings: Dict[str, List[Tuple[int, int]]] = defaultdict(list)
        # term -> [(doc_id, tf), ...]
        self._doc_freq: Dict[str, int] = {}  # term -> number of docs containing term
        self._total_docs: int = 0
        self._avg_doc_len: float = 0.0
        self._total_tokens: int = 0
        # 负 IDF 抬升所需的语料统计（惰性重算，见 _ensure_idf_cache）
        # IDF 依赖当前 N 与每个词的 n(q)，任何增删都会改变全体词的 IDF，
        # 因此不能在构建时算死；增删时置脏，search 前再一次性算 average_idf。
        self._idf_dirty: bool = True
        self._avg_idf: float = 0.0
        self._idf_eps: float = 0.0

    @staticmethod
    def _tokenize(text: str) -> List[str]:
        """复用 text_splitter 切词 (PR3 W89 +1 一致性)

        与 bm25_service._tokenize 行为对齐, 但走 text_splitter 公共 API。
        """
        if jieba is None:
            # jieba 不可用时退化 (本机测试期间)
            import re as _re
            cleaned = _re.sub(r"[^一-鿿\w]+", " ", text).lower()
            return [t for t in cleaned.split() if t and t not in _BM25_STOP_WORDS and len(t) > 1]
        try:
            from app.services.text_splitter import tokenize_chinese
            return tokenize_chinese(text)
        except ImportError:
            # 极端 fallback
            tokens = list(jieba.cut(text))
            return [
                t.lower().strip()
                for t in tokens
                if t.strip() not in _BM25_STOP_WORDS
                and len(t.strip()) > 1
                and not t.strip().isdigit()
            ]

    def _remove_posting(self, term: str, doc_id: int) -> None:
        """增量移除倒排表中某 doc 的某 term"""
        if term not in self._postings:
            return
        before = len(self._postings[term])
        self._postings[term] = [
            (did, tf) for (did, tf) in self._postings[term] if did != doc_id
        ]
        after = len(self._postings[term])
        if before != after and after == 0:
            del self._postings[term]
            self._doc_freq.pop(term, None)
        elif before != after:
            self._doc_freq[term] = max(0, self._doc_freq.get(term, 1) - 1)

    def _update_avg_doc_len(self) -> None:
        """增量更新 avg_doc_len (O(1) after add/remove)"""
        if self._total_docs == 0:
            self._avg_doc_len = 0.0
            return
        self._avg_doc_len = self._total_tokens / self._total_docs

    def add(self, doc: dict, *, doc_id: Optional[int] = None) -> None:
        """增量添加文档 (PR3 W89 +3, O(M) 非 O(N))

        Args:
            doc: 文档 dict, 需含 id/title/content (其他字段透传保留)
            doc_id: 显式 doc_id (默认 doc["id"])
        """
        if doc_id is None:
            doc_id = doc.get("id")
        if doc_id is None:
            raise ValueError("doc 必须含 id 字段或显式 doc_id 参数")
        # 1. 若 doc_id 已存在, 先 remove 旧版本 (幂等)
        if doc_id in self._docs:
            self.remove(doc_id)
        # 2. 切词
        text = f"{doc.get('title', '')} {doc.get('content', '')}"
        tokens = self._tokenize(text)
        self._apply_tokens(doc, doc_id, self._count_tf(tokens))

    def has_doc(self, doc_id: int) -> bool:
        """该 doc_id 是否已在索引中（冷启动跳过增量写入侧已加的新版本）"""
        return doc_id in self._docs

    @staticmethod
    def _count_tf(tokens: List[str]) -> Tuple[int, Dict[str, int]]:
        """把 tokens 转成 (doc_len, tf_map)。纯函数，可在工作线程里跑。"""
        tf_map: Dict[str, int] = defaultdict(int)
        for t in tokens:
            tf_map[t] += 1
        return len(tokens), dict(tf_map)

    def prepare_for_build(self, doc: dict) -> Tuple[int, Dict[str, int]]:
        """冷启动预处理：切词 + 词频统计（可在工作线程里调用，不碰索引状态）

        返回 (doc_len, tf_map)。把切词与 tf 统计都放到事件循环外 —— 实测
        383 条文档两者合计约 2.0s，留在循环内会把全站冻结。
        """
        text = f"{doc.get('title', '')} {doc.get('content', '')}"
        return self._count_tf(self._tokenize(text))

    def add_precomputed(self, doc: dict, doc_len: int, tf_map: Dict[str, int]) -> None:
        """用已切好并统计好的 (doc_len, tf_map) 添加文档（冷启动用）

        2026-12-10: 冷启动的切词 + tf 统计（jieba，实测 383 条约 2.0s CPU）
        改为 ``asyncio.to_thread`` 里预先完成，事件循环内只做 dict 写入
        （无 await、单线程原子），因此不需要跨线程锁。若同一 doc_id 已被
        增量写入侧加入（冷启动期间有新入库），跳过 —— 增量版本比快照更新。
        """
        doc_id = doc.get("id")
        if doc_id is None:
            raise ValueError("doc 必须含 id 字段")
        if doc_id in self._docs:
            return
        self._apply_tokens(doc, doc_id, (doc_len, tf_map))

    def _apply_tokens(self, doc: dict, doc_id: int,
                      counted: Tuple[int, Dict[str, int]]) -> None:
        """索引写入的公共尾部：统计 + 倒排表 + 文档表（调用方负责幂等/切词）"""
        doc_len, tf_map = counted
        # 3. 维护 doc_lens / total_tokens / total_docs
        self._doc_lens[doc_id] = doc_len
        self._total_tokens += doc_len
        self._total_docs += 1
        # 4. 维护倒排表 (含 tf 累加)
        # 调用方保证 doc_id 此前不在索引里（add 先 remove；add_precomputed 跳过
        # 已有 doc）⇒ 直接 append 即可，不必像旧的 _add_posting 那样线性扫
        # postings 找同 doc 更新 tf。
        for term, tf in tf_map.items():
            self._postings[term].append((doc_id, tf))
            self._doc_freq[term] = self._doc_freq.get(term, 0) + 1
        # 4b. IDF 统计失效（N 与 n(q) 都变了）
        self._idf_dirty = True
        # 5. 保存 doc 内容
        self._docs[doc_id] = doc
        # 6. 更新 avg
        self._update_avg_doc_len()
        logger.debug(f"[bm25_incremental] add doc_id={doc_id} len={doc_len}")

    def remove(self, doc_id: int) -> bool:
        """增量移除文档 (O(M), M = 该 doc token 数)

        Returns:
            True if removed, False if doc_id 不存在
        """
        if doc_id not in self._docs:
            return False
        # 1. 找该 doc 的所有 term (从倒排表倒查, 或重切词 — 重切词更稳)
        text = f"{self._docs[doc_id].get('title', '')} {self._docs[doc_id].get('content', '')}"
        tokens = self._tokenize(text)
        # 2. 移除倒排表中所有该 doc 的 posting
        seen: Set[str] = set()
        for t in tokens:
            if t in seen:
                continue
            seen.add(t)
            self._remove_posting(t, doc_id)
        # 3. 维护统计
        doc_len = self._doc_lens.pop(doc_id, 0)
        self._total_tokens = max(0, self._total_tokens - doc_len)
        self._total_docs = max(0, self._total_docs - 1)
        # 4. 删除 doc 内容
        self._docs.pop(doc_id, None)
        # 4b. IDF 统计失效
        self._idf_dirty = True
        # 5. 更新 avg
        self._update_avg_doc_len()
        logger.debug(f"[bm25_incremental] remove doc_id={doc_id} len={doc_len}")
        return True

    def _ensure_idf_cache(self) -> None:
        """惰性重算 average_idf 与负 IDF 抬升值（rank_bm25 0.2.2 同款）。

        IDF 依赖**当前** N 与每个词的 n(q)：任何 add/remove 都会改变全体词
        的 IDF，因此增删时只置脏，真正算一次放在下一次 search 前。O(词表)，
        与 query 无关；search 同步跑在事件循环里，但词表规模远小于 postings，
        且只在增删后的第一次查询付一次。
        """
        if not self._idf_dirty:
            return
        vocab = len(self._doc_freq)
        if vocab == 0 or self._total_docs == 0:
            self._avg_idf = 0.0
            self._idf_eps = _BM25L_MIN_IDF
            self._idf_dirty = False
            return
        idf_sum = 0.0
        for n_q in self._doc_freq.values():
            idf_sum += (
                math.log(self._total_docs - n_q + _BM25L_EPSILON)
                - math.log(n_q + _BM25L_EPSILON)
            )
        self._avg_idf = idf_sum / vocab
        # rank_bm25: eps = 0.25 * average_idf，负 IDF 词抬到 eps。
        # 极小语料下 avg_idf 可能 ≤ 0 ⇒ 抬升值会 ≤ 0，score 仍被 >0 过滤；
        # 用正下限兜底，保证「常见词召回为空」不再发生。
        self._idf_eps = max(0.25 * self._avg_idf, _BM25L_MIN_IDF)
        self._idf_dirty = False

    def _bm25l_score(
        self,
        query_tokens: List[str],
        doc_id: int,
        doc_tf: Dict[str, int],
        doc_len: int,
    ) -> float:
        """BM25L 单文档对单 query 的得分 (派工 v10 §2 type hint 完整)

        公式 (rank_bm25 0.2.2 BM25L 实现):
            IDF(q) = log(N - n(q) + 0.5) - log(n(q) + 0.5)
            tf_norm = (tf * (1 + 0.5)) / (tf + 0.5)
            doc_norm = 1 - b + b * |D|/avgdl
            score(D, Q) = Σ IDF(q) * tf_norm / doc_norm

        2026-12-10: rank_bm25 会把**负 IDF 词抬到 eps = 0.25 * average_idf**
        （否则常见词 IDF 为负，配合 search() 的 >0 过滤会导致召回为空）。
        本实现按同一规则抬升，见 _ensure_idf_cache。
        """
        self._ensure_idf_cache()
        score = 0.0
        for q in query_tokens:
            if q not in doc_tf:
                continue
            tf = doc_tf[q]
            n_q = self._doc_freq.get(q, 0)
            # BM25L IDF (rank_bm25 0.2.2: log subtraction 形式)
            idf = math.log(self._total_docs - n_q + _BM25L_EPSILON) - math.log(n_q + _BM25L_EPSILON)
            if idf < 0:
                idf = self._idf_eps
            # BM25L tf normalization (与 rank_bm25 BM25L 类行为一致)
            tf_norm = (tf * (1 + _BM25L_EPSILON)) / (tf + _BM25L_EPSILON)
            doc_norm = (1 - _BM25L_B + _BM25L_B * doc_len / max(self._avg_doc_len, 1.0))
            score += idf * tf_norm / max(doc_norm, 1e-9)
        return score

    def _expand_query_tf(self, query_tokens: List[str]) -> Dict[int, Dict[str, int]]:
        """一次展开 query 的倒排表 → {doc_id: {token: tf}}。

        2026-12-10：原实现对每个候选 doc 重新扫一遍每个 token 的全部 postings
        （O(候选数 × 词表 postings)）。这里改为单次遍历，复杂度降为
        O(Σ postings)，且顺带得到候选集。
        """
        tf_by_doc: Dict[int, Dict[str, int]] = {}
        for q in query_tokens:
            for (did, tf) in self._postings.get(q, []):
                bucket = tf_by_doc.get(did)
                if bucket is None:
                    bucket = {}
                    tf_by_doc[did] = bucket
                bucket[q] = tf
        return tf_by_doc

    def search(self, query: str, top_k: int = 5, category: Optional[str] = None) -> List[dict]:
        """BM25L 搜索 (PR3 W89 +3)

        Args:
            query: 查询文本
            top_k: 返回条数
            category: 可选类别过滤 (2026-09-01: 全语料打分后按 doc.category 过滤,
                修复 legacy 按类别建索引导致的语料污染问题; None = 不过滤)

        Returns:
            按 BM25L 分数排序的结果列表 [{id, title, content, score, retrieval_method='bm25'}]
        """
        if self._total_docs == 0:
            return []
        query_tokens = self._tokenize(query)
        if not query_tokens:
            return []
        # 1. 一次展开倒排表：候选 doc + 每 doc 对 query 的 tf
        tf_by_doc = self._expand_query_tf(query_tokens)
        candidates: Set[int] = set(tf_by_doc)
        if not candidates:
            return []
        # 1b. 类别过滤 (2026-09-01): 先剪枝再打分
        if category is not None:
            candidates = {
                did for did in candidates
                if self._docs.get(did, {}).get("category") == category
            }
            if not candidates:
                return []
        # 2. 计算各候选的 BM25L 得分
        scored: List[Tuple[int, float]] = []
        for doc_id in candidates:
            doc_tf = tf_by_doc.get(doc_id, {})
            doc_len = self._doc_lens.get(doc_id, 0)
            score = self._bm25l_score(query_tokens, doc_id, doc_tf, doc_len)
            if score > 0:
                scored.append((doc_id, score))
        # 3. 排序取 top_k
        scored.sort(key=lambda x: x[1], reverse=True)
        scored = scored[:top_k]
        # 4. 拼返回结果
        results: List[dict] = []
        for doc_id, score in scored:
            doc = self._docs.get(doc_id, {})
            results.append({
                "id": doc_id,
                "title": doc.get("title", ""),
                "content": (doc.get("content", "") or "")[:500],
                "category": doc.get("category"),
                "tags": doc.get("tags"),
                "source": doc.get("source"),
                "created_at": doc.get("created_at"),
                "score": round(score, 4),
                "retrieval_method": "bm25",
            })
        return results

    def build_from_docs(self, documents: List[dict]) -> None:
        """从全量文档构建索引 (首次初始化场景)

        与 add() 行为等价但接受 List[dict]。用于冷启动 + 全量重建。

        Args:
            documents: 文档列表
        """
        # 清空
        self._docs.clear()
        self._doc_lens.clear()
        self._postings.clear()
        self._doc_freq.clear()
        self._total_docs = 0
        self._total_tokens = 0
        self._avg_doc_len = 0.0
        # 增量 add
        for d in documents:
            self.add(d)

    def __len__(self) -> int:
        return self._total_docs

    @property
    def total_docs(self) -> int:
        return self._total_docs

    @property
    def avg_doc_len(self) -> float:
        return self._avg_doc_len


# 全局单例 (惰性初始化, 与 bm25_service 模式一致)
_bm25_incremental: Optional[BM25IncrementalIndex] = None


def get_bm25_incremental_index() -> BM25IncrementalIndex:
    """获取 BM25 增量索引单例 (PR3 W89 +3)"""
    global _bm25_incremental
    if _bm25_incremental is None:
        _bm25_incremental = BM25IncrementalIndex()
    return _bm25_incremental