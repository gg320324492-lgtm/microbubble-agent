"""检索层索引补建：knowledge 标题/正文 trgm + chat_messages 正文 trgm（2026-12-10）

## 为什么

底层审计（2026-12-10）发现两条检索热路径仍是 `ILIKE '%kw%'` 全表扫描：

1. `GET /knowledge?keyword=`（`app/api/v1/knowledge.py::list_knowledge`）以及
   `KnowledgeService.get_knowledge_list` / `_search_keyword_fallback` ——
   `title ILIKE ... OR content ILIKE ...`。生产库 962 行 knowledge 实测
   seq scan **43-45ms / ~1500 shared buffers**（content 列大，缓冲命中也要全读）。
2. `search_sessions`（`app/services/chat_history_service.py`）——
   `ChatMessage.content ILIKE`，且**同一组 join+ILIKE 条件原来跑两遍**
   （列表 + COUNT）。

迁移 089 声明过 `ix_knowledge_search_text_trgm` 与
`ix_knowledge_content_tsvector`，但**本库这两个索引都不存在**（`pg_indexes`
实测 knowledge 只有 pk / embedding_mm hnsw / file_request_id；chat_messages
只有 pkey —— 与类 20.256 记录的「data-only 恢复丢索引」一致）。089 把它们
塞进 DO 块里 `EXECUTE 'CREATE INDEX CONCURRENTLY ...'`，而 PG 实测报
`CREATE INDEX CONCURRENTLY cannot be executed from a function`（本库 16.14）⇒
089 在全新库上根本建不出这两个索引。本迁移用 `autocommit_block()` 把 089
声明的两个索引一并幂等补回（`IF NOT EXISTS`，不覆盖已有）。

## 为什么不是「改用 search_text ILIKE / tsvector」

`search_text` 是 jieba 切词后空格拼接的 token 串（`split_for_tsvector`），
子串语义与 `content` 不同。生产库实测：

| 关键词 | `content ILIKE` 命中 | `search_text ILIKE` 命中 |
|---|---|---|
| 水处理 | 248 行 | 114 行 |
| 知识图谱 | 3 行 | 0 行 |

且 169/962 行的 `search_text` 为空。列表 keyword 过滤若改走 search_text
会**改变返回结果**，违反「保持返回语义不变」的要求 ⇒ 本迁移直接给真正被
ILIKE 的 `title` / `content` 建 trgm GIN 索引，SQL 谓词一字不改。

## 实测（生产库副本 perf_scratch，962 行）

| 查询 | 改前 | 改后 |
|---|---|---|
| keyword `水处理`（248 命中）COUNT | 43.3ms seq scan | 23.1ms BitmapOr（title+content trgm） |
| keyword `知识图谱`（3 命中）COUNT | 43ms seq scan | **0.55ms** Bitmap Heap + trgm |
| chat `zeta`（23 命中）列表+窗口 COUNT | 2.97ms + 2.40ms（两条 SQL） | 2.08ms（单条） |
| chat `会议`（13 命中，选择性低） | 2.97ms + 2.40ms | 3.38ms 单条；planner 正确选 seq |

## 并发与幂等

`CREATE INDEX CONCURRENTLY` 必须跑在事务外 ⇒ 用
`op.get_context().autocommit_block()`；配合 `IF NOT EXISTS` 可重放
（类 20.256 ②，不 DROP、不覆盖已有索引）。knowledge 962 行 /
chat_messages 249 行，构建秒级；仍用 CONCURRENTLY 避免部署窗口阻塞写入。

## down

只删本迁移新增的 3 个索引；089 的两个索引**故意保留** —— 它们是 089 的
契约，本迁移只是补建，降级不应撤掉别人声明的索引。

revision: 163_retrieval_trgm_indexes (28 字符 ≤ 32，类 20.227 ③)
down_revision: 162_thumb_pending_drive_only
"""
from alembic import op

revision = "163_retrieval_trgm_indexes"
down_revision = "162_thumb_pending_drive_only"
branch_labels = None
depends_on = None

# 本迁移新增（downgrade 删）
_NEW_INDEXES = (
    ("ix_knowledge_title_trgm",
     "knowledge", "gin (title gin_trgm_ops)"),
    ("ix_knowledge_content_trgm",
     "knowledge", "gin (content gin_trgm_ops)"),
    ("ix_chat_messages_content_trgm",
     "chat_messages", "gin (content gin_trgm_ops)"),
)

# 089 声明但本库缺失的索引（downgrade 保留）
_RESTORED_089_INDEXES = (
    ("ix_knowledge_search_text_trgm",
     "knowledge", "gin (search_text gin_trgm_ops)"),
    ("ix_knowledge_content_tsvector",
     "knowledge", "gin (content_tsvector)"),
)


def _create_index_concurrently(name: str, table: str, using: str) -> None:
    op.execute(
        f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} "
        f"ON {table} USING {using}"
    )


def upgrade() -> None:
    # pg_trgm 扩展幂等守卫（089 已装过；全新库需先有扩展才能建 gin_trgm_ops）
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm;")

    # CONCURRENTLY 不能在 alembic 默认事务里执行（089 的 DO 块写法实测报
    # "cannot be executed from a function"）。autocommit_block 会先提交当前事务。
    with op.get_context().autocommit_block():
        for name, table, using in (*_NEW_INDEXES, *_RESTORED_089_INDEXES):
            _create_index_concurrently(name, table, using)


def downgrade() -> None:
    with op.get_context().autocommit_block():
        for name, _table, _using in _NEW_INDEXES:
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
        # 089 的两个索引保留（见 docstring down 段）