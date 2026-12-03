"""会议纪要（summary / key_points / decisions）的**覆盖守卫**。

为什么需要（2026-12-04 事故）
------------------------------
重跑 `analysis` 阶段会**无条件覆盖**已有纪要。实测重生成 3 场会议时，
12 与 85 的新纪要退化（决议 5→0 / 6→0、要点 7→3 / 19→3），
**旧纪要就此丢失**（只能靠备份表手工恢复）。

⇒ 规则：**任何会覆盖已有纪要的路径，都必须先过 `degraded_reason`**；
判定为退化就**保留旧纪要并失败退出**（fail-loud），不要「先写进去再说」。

判据（按顺序，首个命中即返回）
------------------------------
1. 旧有决议、新决议为 0 → 决议全丢；
2. 旧有要点、新要点为 0 → 要点全丢；
3. 旧摘要非空、新摘要为空 → 摘要全丢；
4. 新纪要总字数 < 旧总字数的 `LOSS_RATIO`（50%）→ 内容腰斩。

前三条是**结构性**判据（整类内容消失），不依赖任何调参；
第四条是粗粒度的兜底线 —— LLM 输出天然有波动，轻微变短不算退化。

守卫故意**偏向保留旧内容**：宁可这次重跑失败让人来看，也不要静默毁掉纪要。
确实需要接受更短的纪要时，调用方必须显式传 `allow_degraded=True`。
"""
from __future__ import annotations

from typing import Any, Optional, Sequence

LOSS_RATIO = 0.5


def _chars(summary: Any, key_points: Any, decisions: Any) -> int:
    total = len((summary or "").strip()) if isinstance(summary, str) else 0
    for item in list(key_points or []) + list(decisions or []):
        total += len(str(item).strip())
    return total


def degraded_reason(
    old_summary: Any,
    old_key_points: Optional[Sequence[Any]],
    old_decisions: Optional[Sequence[Any]],
    new_summary: Any,
    new_key_points: Optional[Sequence[Any]],
    new_decisions: Optional[Sequence[Any]],
) -> Optional[str]:
    """新纪要相对旧纪要是否**实质性退化**；是则返回原因，否则 None。"""
    old_dec, new_dec = list(old_decisions or []), list(new_decisions or [])
    if old_dec and not new_dec:
        return f"决议从 {len(old_dec)} 条变成 0 条"
    old_kp, new_kp = list(old_key_points or []), list(new_key_points or [])
    if old_kp and not new_kp:
        return f"讨论要点从 {len(old_kp)} 条变成 0 条"
    if (old_summary or "").strip() and not (new_summary or "").strip():
        return "摘要变成空"
    old_total = _chars(old_summary, old_kp, old_dec)
    new_total = _chars(new_summary, new_kp, new_dec)
    if old_total and new_total < old_total * LOSS_RATIO:
        return f"纪要总字数从 {old_total} 降到 {new_total}（低于 {LOSS_RATIO:.0%}）"
    return None
