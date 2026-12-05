"""单一所有者守卫：``knowledge.analysis_status`` 的**入库终态**只能由入库管线写。

2026-12-05 重写「知识入库」时的核心结构契约。

## 为什么需要这条守卫

重写前的写入方有 **8 处**，各自写子集：

| 写入方 | 写的值 | 后果 |
|---|---|---|
| ``knowledge_polling_service._apply_analysis`` | ``done`` | 只做 LLM 分析就标完成 ⇒ 永远没有 chunk/向量 |
| ``rag_auto_ingest_service._set_ingest_state`` | ``ingesting/done/failed`` | 与上面抢同一批行 |
| ``knowledge_service._run_analyze_and_embed`` | ``analyzing/partial/failed`` | 第三份实现 |
| ``auto_research_service._ingest_knowledge`` | ``done`` | 21 条无 chunk/向量/摘要 |
| ``knowledge_service.create_from_auto_expansion`` | ``done`` | 只补父向量 |
| ``multimodal_extraction_service`` | ``analyzing`` + 恢复 | 手动重跑期间的临时态 |
| ``drive_to_kb_service`` | ``pending`` | 入口 / 重跑重置 |
| ``scripts/ci/import_software_library.py`` | ``done`` | 软件库导入 |

只要「多个写入者各自写子集」这个结构还在，字段就必然漂移 —— 本次实测的
25 条无 chunk / 28 条无摘要 / 20 条永远 pending 都是它的产物。

## 守卫怎么判

扫描 ``app/`` 与 ``scripts/`` 下所有 ``.py`` 的 AST：

* 赋值目标 ``X.analysis_status = <值>``
* ``.values(analysis_status=<值>)``（``update(...).values(...)``）
* 构造参数 ``Knowledge(analysis_status=<值>)``
* 字典字面量 ``{"analysis_status": <字符串常量>}``（**只读**的
  ``{"analysis_status": obj.analysis_status}`` 不算）

**所有者**（可以写终态）：
* ``app/services/rag_auto_ingest_service.py`` —— 状态机 ``transition()`` + 原子认领
* ``app/services/drive_index_service.py`` —— drive 行的生命周期收尾
  （与 kb 管线是互斥的两个 ``storage_mode``，不是同一字段的竞争写入）

**允许的初始值 / 重置**（只允许字面量 ``"pending"``）：
入口建行时声明 pending；``drive_to_kb_service`` 重跑时把孪生 kb 行打回 pending。

**已知的临时态写入方**（不在本任务的文件所有权内，见报告）：
``multimodal_extraction_service`` 在**手动重跑**期间把行翻成 ``analyzing`` 并在
结束时恢复旧值。它只写 ``analyzing``，**绝不许写终态**（done/partial/failed）——
本守卫对它的断言正是这一条。
"""
import ast
import os
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

OWNER_FILES = {
    "app/services/rag_auto_ingest_service.py",
    "app/services/drive_index_service.py",
}

#: 允许在建行/重跑时声明字面量 ``"pending"`` 的入口。
PENDING_ALLOWED = {
    "app/services/knowledge_service.py",
    "app/services/auto_research_service.py",
    "app/services/drive_to_kb_service.py",
    "scripts/ci/import_software_library.py",
}

#: 允许写 ``analyzing``（手动重跑临时态），但**不允许**写终态。
ANALYZING_ONLY = {
    "app/services/multimodal_extraction_service.py",
}

FIELD = "analysis_status"
TERMINAL = {"done", "failed", "partial"}
VOCAB = {"pending", "analyzing", "ingesting", "done", "failed", "partial"}


def _py_files(root: Path):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [
            d for d in dirnames if d not in {"__pycache__", ".git", "node_modules"}
        ]
        for name in filenames:
            if name.endswith(".py"):
                yield Path(dirpath) / name


def _literal(node):
    """返回字符串字面量的值；非字面量返回 None（视为「算出来的」，需要人工看）。"""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _scan(path: Path, rel: str):
    """返回 [(rel, lineno, kind, literal_or_expr)]。"""
    tree = ast.parse(path.read_text(encoding="utf-8-sig"))
    hits = []
    for node in ast.walk(tree):
        # 1) X.analysis_status = ...
        targets = []
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
        for t in targets:
            if isinstance(t, ast.Attribute) and t.attr == FIELD:
                hits.append((rel, node.lineno, "attr-assign", _literal(node.value)))

        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            # 2) .values(analysis_status=...)
            if node.func.attr == "values":
                for kw in node.keywords:
                    if kw.arg == FIELD:
                        hits.append((rel, node.lineno, "values-kw", _literal(kw.value)))
            # 3) Knowledge(analysis_status=...)
            if node.func.attr == "Knowledge" or (
                isinstance(node.func, ast.Name) and node.func.id == "Knowledge"
            ):
                for kw in node.keywords:
                    if kw.arg == FIELD:
                        hits.append((rel, node.lineno, "ctor-kw", _literal(kw.value)))

        # 4) 字典字面量 {"analysis_status": <字符串常量>}（只读的取值不算）
        if isinstance(node, ast.Dict):
            for k, v in zip(node.keys, node.values):
                if isinstance(k, ast.Constant) and k.value == FIELD:
                    lit = _literal(v)
                    if lit is not None and lit in VOCAB:
                        hits.append((rel, node.lineno, "dict-literal", lit))
    return hits


def _classify(rel: str, kind: str, value):
    """返回 None = 放行；否则返回拒绝理由。"""
    if rel in OWNER_FILES:
        return None
    if value == "pending" and rel in PENDING_ALLOWED:
        return None
    if rel in ANALYZING_ONLY:
        if value == "analyzing":
            return None
        # ``.values(analysis_status=prior_status)`` 是「恢复重跑前的值」：
        # 值不是字面量，且 UPDATE 的 WHERE 里带 ``analysis_status='analyzing'``
        # 守卫（只有本模块自己翻出来的临时态才会被恢复）。放行，但要求它出现在
        # values-kw 形态里 —— 直接赋值终态仍然报错。
        if kind == "values-kw" and value is None:
            return None
        return f"{rel} 只允许写 analyzing，禁止写终态 {value!r}"
    return f"{rel} 无权写 analysis_status（{kind}={value!r}）"


def _collect_offenders():
    offenders = []
    for base in ("app", "scripts"):
        for path in _py_files(REPO_ROOT / base):
            rel = path.relative_to(REPO_ROOT).as_posix()
            for rel_, lineno, kind, value in _scan(path, rel):
                reason = _classify(rel_, kind, value)
                if reason:
                    offenders.append(f"{rel_}:{lineno} {kind}={value!r} — {reason}")
    return offenders


def test_only_the_owner_modules_write_terminal_analysis_status():
    offenders = _collect_offenders()
    assert not offenders, (
        "analysis_status 被非所有者写入（终态只能由 rag_auto_ingest_service.transition() "
        "或 drive_index_service 的 drive 收尾写）：\n" + "\n".join(offenders)
    )


def test_owner_actually_writes_the_field():
    """守卫的反面：所有者必须真的写这个字段，否则守卫是空的。"""
    owner = (REPO_ROOT / "app/services/rag_auto_ingest_service.py").read_text(
        encoding="utf-8"
    )
    tree = ast.parse(owner)
    found = False
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Attribute) and t.attr == FIELD:
                    found = True
    assert found, "所有者里找不到对 analysis_status 的赋值 —— 守卫失效"

    drive = (REPO_ROOT / "app/services/drive_index_service.py").read_text(
        encoding="utf-8"
    )
    assert FIELD in drive, "drive 行生命周期所有者必须写状态"


def test_transition_is_the_only_writer_inside_the_owner():
    """所有者内部也必须收敛到 ``transition()`` —— 除它和认领 UPDATE 外不许散写。"""
    src = (REPO_ROOT / "app/services/rag_auto_ingest_service.py").read_text(
        encoding="utf-8"
    )
    tree = ast.parse(src)
    assigns = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        for t in node.targets
        if isinstance(t, ast.Attribute) and t.attr == FIELD
    ]
    assert len(assigns) <= 1, f"所有者内出现多处直接赋值: {assigns}"


def test_entrypoints_only_declare_pending():
    """入口建行时只能声明 pending；写 done 会让行跳过整条管线。"""
    for rel in PENDING_ALLOWED:
        path = REPO_ROOT / rel
        if not path.exists():
            continue
        for rel_, lineno, kind, value in _scan(path, rel):
            if kind in {"ctor-kw", "attr-assign"} and value is not None:
                assert value == "pending", (
                    f"{rel_}:{lineno} 入口/重置声明了非 pending 的初始状态: {value}"
                )


def test_no_module_outside_the_pipeline_calls_the_old_private_writer():
    """``_set_ingest_state`` / ``_apply_analysis`` 这类旧私有写入器不得再被别处调用。"""
    forbidden = ("_set_ingest_state", "_apply_analysis")
    offenders = []
    for base in ("app", "scripts"):
        for path in _py_files(REPO_ROOT / base):
            rel = path.relative_to(REPO_ROOT).as_posix()
            src = path.read_text(encoding="utf-8-sig")
            for name in forbidden:
                if f"{name}(" in src and rel != "app/services/rag_auto_ingest_service.py":
                    offenders.append(f"{rel}: 调用了 {name}()")
    assert not offenders, "\n".join(offenders)
