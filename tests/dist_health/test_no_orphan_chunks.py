"""dist 健康 e2e (W87-X-2 沉淀 + 2026-12-10 PWA 永久下线).

dist 产物必须：
1. 无 orphan index chunk —— dist/index.html 引用的 index-*.js 必须存在，反向也成立；
2. 无任何 PWA 产物 —— sw.js / registerSW.js / manifest*.webmanifest /
   offline.html / pwa-*.png 都不允许出现在 dist；
3. index.html 不得引用 manifest 或注册 SW。

PWA 自 2026-07-27 被强制注销（36b0b2ec9），2026-12-10 源码与构建配置整体移除。
「dist 里没有 PWA 产物」是永久不变量，不是可跳过项。
"""

from __future__ import annotations

import re
from pathlib import Path

WEB_DIST = Path(__file__).resolve().parents[2] / "web" / "dist"


def _read(p: Path) -> str:
    return p.read_text(encoding="utf-8")


def test_no_orphan_index_chunks() -> None:
    """dist/index.html 引用的 index-*.js 必须全部存在, 且无 orphan (W87 B-1 案)."""
    index_html = _read(WEB_DIST / "index.html")
    referenced = set(re.findall(r"index-([a-f0-9]+)\.js", index_html))

    actual: set[str] = set()
    for f in WEB_DIST.glob("assets/index-*.js"):
        m = re.match(r"index-([a-f0-9]+)\.js", f.name)
        if m:
            actual.add(m.group(1))

    orphans = actual - referenced
    assert not orphans, f"orphan index chunks (在 dist 但 index.html 未引用): {orphans}"
    missing = referenced - actual
    assert not missing, f"missing index chunks (index.html 引用但 dist 不存在): {missing}"


def test_no_pwa_artifacts_in_dist() -> None:
    """PWA 永久下线：dist 根目录不得有任何 PWA 产物（无跳过分支）。"""
    forbidden = [
        "sw.js",
        "registerSW.js",
        "manifest.webmanifest",
        "offline.html",
        "pwa-192.png",
        "pwa-512.png",
        "pwa-512-maskable.png",
    ]
    found = [name for name in forbidden if (WEB_DIST / name).exists()]
    found += [p.name for p in WEB_DIST.glob("manifest.*.webmanifest")]
    assert not found, f"dist 中仍存在 PWA 产物（PWA 已永久下线）: {found}"


def test_index_html_does_not_reference_pwa() -> None:
    """index.html 不得引用 manifest、不得注册 service worker。"""
    index_html = _read(WEB_DIST / "index.html")
    assert 'rel="manifest"' not in index_html, "index.html 仍引用 web app manifest"
    assert "registerSW" not in index_html, "index.html 仍尝试注册 service worker"
    assert "serviceWorker" not in index_html, "index.html 仍包含 serviceWorker 代码"
