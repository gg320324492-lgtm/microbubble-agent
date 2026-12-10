"""BM25L 负 IDF 抬升回归（2026-12-10）

背景：bm25_incremental 的 IDF = log(N-n+0.5) - log(n+0.5) 在词出现于超过
半数文档时为负，而 search() 用 score > 0 过滤 ⇒「常见词召回为空」。
rank_bm25 0.2.2 会把负 IDF 词抬到 eps = 0.25 * average_idf；本文件锁住
这一行为与增量索引的缓存失效。

不连 DB / Redis，不依赖网络；用英文 token 让切词结果稳定。
"""
import math

import pytest

from app.services.bm25_incremental import (
    BM25IncrementalIndex,
    _BM25L_EPSILON,
    _BM25L_MIN_IDF,
)


def _make_docs(common_docs: int, uniques_per_doc: int = 3):
    """每篇都含 alpha（常见词），另有互不重复的 uniq 词把平均 IDF 拉正。"""
    docs = []
    for i in range(common_docs):
        uniques = " ".join(f"uniq{i}x{j}" for j in range(uniques_per_doc))
        docs.append({
            "id": i + 1,
            "title": f"alpha {uniques}",
            "content": f"alpha {uniques}",
            "category": "x",
        })
    return docs


def _expected_eps(idx: BM25IncrementalIndex) -> float:
    n_docs = idx._total_docs
    idf_sum = sum(
        math.log(n_docs - n_q + _BM25L_EPSILON) - math.log(n_q + _BM25L_EPSILON)
        for n_q in idx._doc_freq.values()
    )
    avg_idf = idf_sum / len(idx._doc_freq)
    return max(0.25 * avg_idf, _BM25L_MIN_IDF)


def test_common_word_recall_not_empty():
    """alpha 出现在全部 3 篇文档（原始 IDF 为负），仍必须召回。"""
    idx = BM25IncrementalIndex()
    idx.build_from_docs(_make_docs(3))

    assert idx._doc_freq["alpha"] == 3
    # 原始 IDF 确实为负（证明本用例落在缺陷区间）
    raw_idf = math.log(3 - 3 + _BM25L_EPSILON) - math.log(3 + _BM25L_EPSILON)
    assert raw_idf < 0

    results = idx.search("alpha", top_k=10)
    assert results, "常见词召回为空：负 IDF 未抬升"
    assert {r["id"] for r in results} == {1, 2, 3}
    assert all(r["score"] > 0 for r in results)


def test_negative_idf_clamped_to_rank_bm25_eps():
    """负 IDF 的抬升值 == 0.25 * average_idf（且不低于正下限）。"""
    idx = BM25IncrementalIndex()
    idx.build_from_docs(_make_docs(3))
    idx._ensure_idf_cache()

    assert idx._idf_eps == pytest.approx(_expected_eps(idx))
    assert idx._idf_eps > 0


def test_incremental_add_invalidates_idf_cache():
    """alpha 由罕见变普遍后，缓存失效且仍然可召回。"""
    idx = BM25IncrementalIndex()
    idx.add(_make_docs(1)[0])
    assert idx.search("alpha"), "初始应可召回"
    assert idx._doc_freq["alpha"] == 1

    # 再加 10 篇都含 alpha ⇒ n=11 / N=11，原始 IDF 转负
    for i in range(2, 12):
        idx.add({
            "id": i,
            "title": f"alpha uniqadd{i}",
            "content": f"alpha uniqadd{i}",
        })
    assert idx._doc_freq["alpha"] == 11
    results = idx.search("alpha", top_k=20)
    assert len(results) == 11, f"增量 add 后常见词召回不完整: {len(results)}/11"


def test_incremental_remove_invalidates_idf_cache():
    """删除到只剩一篇后，常见词变回罕见词，仍能正确召回。"""
    idx = BM25IncrementalIndex()
    idx.build_from_docs(_make_docs(5))
    assert len(idx.search("alpha", top_k=10)) == 5

    for doc_id in (2, 3, 4, 5):
        assert idx.remove(doc_id)
    results = idx.search("alpha", top_k=10)
    assert [r["id"] for r in results] == [1]


def test_empty_index_still_returns_empty():
    idx = BM25IncrementalIndex()
    assert idx.search("alpha") == []
    idx._ensure_idf_cache()
    assert idx._idf_eps > 0  # 正下限，不会出现 <=0 的抬升值
