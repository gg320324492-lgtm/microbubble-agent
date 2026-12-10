"""PWA 永久下线静态守门（2026-12-10）。

PWA 于 2026-07-27 由 ``36b0b2ec9`` 强制注销，2026-12-10 彻底移除。
本文件用纯静态断言防止回潮，不依赖任何运行中的服务：

- ``web/src`` 下不存在 service worker 源文件；
- 仓库里不存在 manifest / offline 页 / PWA 图标；
- ``web/src/main.js`` 不再 import ``virtual:pwa-register``，也不注册 SW；
- ``web/index.html`` 不引用 manifest、不注册 service worker；
- ``CLAUDE.md`` 与 ``web/vite.config.js`` 都写明「PWA 永久下线」。

迁移兜底（注销老 SW + 清 Cache Storage + SW_INSTALL_FAILED 上报）保留在
``web/src/main.js``，由 ``tests/sentry/test_main_js_conditional.py`` 单独守。
"""
from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
WEB = REPO_ROOT / "web"


def test_no_service_worker_source() -> None:
    assert not (WEB / "src" / "sw.js").exists(), "web/src/sw.js 不应存在"
    assert not (WEB / "public" / "sw.js").exists(), "web/public/sw.js 不应存在"


def test_no_pwa_static_assets() -> None:
    for rel in (
        "public/manifest.webmanifest",
        "public/offline.html",
        "public/pwa-192.png",
        "public/pwa-512.png",
        "public/pwa-512-maskable.png",
    ):
        assert not (WEB / rel).exists(), f"web/{rel} 不应存在（PWA 已永久下线）"


def test_main_js_does_not_register_service_worker() -> None:
    main_js = (WEB / "src" / "main.js").read_text(encoding="utf-8")
    # 判据是「用法」不是「提及」：注释里说明「不再引入 virtual:pwa-register」不算违规
    assert not re.search(r"""(?:from|require\()\s*['"]virtual:pwa-register""", main_js), (
        "main.js 仍 import virtual:pwa-register"
    )
    # 只允许注销（unregister），不得注册：匹配 register(，但排除 unregister(
    assert not re.search(r"(?<!un)register\(", main_js), (
        "main.js 仍出现 serviceWorker.register(...) 调用"
    )
    # 迁移兜底仍必须在：注销老 SW + 清 Cache Storage
    assert "navigator.serviceWorker.getRegistrations()" in main_js
    assert "reg.unregister()" in main_js
    assert "caches.delete(k)" in main_js


def test_index_html_does_not_reference_pwa() -> None:
    index_html = (WEB / "index.html").read_text(encoding="utf-8")
    assert 'rel="manifest"' not in index_html, "index.html 仍引用 web app manifest"
    assert "serviceWorker" not in index_html, "index.html 仍包含 serviceWorker 代码"
    assert "registerSW" not in index_html, "index.html 仍引用 registerSW.js"


def test_pwa_removal_is_documented() -> None:
    claude_md = (REPO_ROOT / "CLAUDE.md").read_text(encoding="utf-8")
    assert "PWA 永久下线" in claude_md or "PWA 已永久下线" in claude_md, (
        "CLAUDE.md 未记录 PWA 永久下线"
    )
    vite_conf = (WEB / "vite.config.js").read_text(encoding="utf-8")
    assert "PWA 已永久下线" in vite_conf, "vite.config.js 未写明 PWA 已永久下线"
