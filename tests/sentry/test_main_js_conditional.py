"""W87-B-1 + 2026-12-10: static hard gates for conditional browser reporting.

PWA 已于 2026-12-10 彻底下线：web/src/sw.js 不存在，构建不再产出 SW。
必须保留的两件事：
1. main.js 顶部继续注销浏览器里的老 SW 并清 Cache Storage（迁移期兜底）；
2. main.js 继续监听 SW_INSTALL_FAILED 消息并上报（老客户端残留 SW 仍可能发）。
"""

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
MAIN_JS = (REPO_ROOT / "web/src/main.js").read_text(encoding="utf-8")
SENTRY_UTIL = (REPO_ROOT / "web/src/utils/sentry.js").read_text(encoding="utf-8")


def test_vite_dsn_guard_exists():
    assert "if (import.meta.env.VITE_SENTRY_DSN && !import.meta.env.DEV)" in MAIN_JS
    assert "Sentry.init({" in MAIN_JS


def test_dev_mode_is_rejected_twice():
    assert "!import.meta.env.DEV" in MAIN_JS
    assert "if (import.meta.env.DEV) return null" in MAIN_JS
    assert "beforeSend(event)" in MAIN_JS


def test_no_pii_and_low_trace_sample():
    assert "sendDefaultPii: false" in MAIN_JS
    assert "tracesSampleRate: 0.1" in MAIN_JS


def test_reporting_helpers_are_noops_until_initialized():
    assert "window.__SENTRY_INITIALIZED__ === true" in SENTRY_UTIL
    assert SENTRY_UTIL.count("if (!isSentryInitialized()) return") == 2
    assert "window.__SENTRY_INITIALIZED__ = true" in MAIN_JS


def test_sw_source_is_gone():
    """PWA 永久下线：源码里不得再有 service worker 实现。"""
    assert not (REPO_ROOT / "web/src/sw.js").exists(), (
        "web/src/sw.js 不应存在 —— PWA 已于 2026-07-27 永久禁用，2026-12-10 彻底移除"
    )


def test_legacy_sw_unregister_kept():
    """迁移兜底：老浏览器里的 SW 必须仍被注销，Cache Storage 必须仍被清空。"""
    assert "navigator.serviceWorker.getRegistrations()" in MAIN_JS
    assert "reg.unregister()" in MAIN_JS
    assert "caches.keys()" in MAIN_JS
    assert "caches.delete(k)" in MAIN_JS


def test_sw_failure_bridge_is_connected():
    """老客户端残留 SW 的失败消息仍要上报，测试语义保留。"""
    assert "event.data?.type === 'SW_INSTALL_FAILED'" in MAIN_JS
    assert "reportMessage('SW install failed', 'warning')" in MAIN_JS
