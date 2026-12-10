"""PWA 永久下线契约测试（2026-12-10 收口，取代 W80 A-2 快照断言）。

历史：PWA 于 2026-07-27 由 ``36b0b2ec9`` 强制注销（``VitePWA({ disable: true })``），
2026-12-10 把源码（``web/src/sw.js``）、构建插件、manifest / 离线页 / 图标、
以及配套的 monitor 脚本全部移除。本文件把「下线」固化为**可执行不变量**，
不再断言任何「PWA 应工作」的行为：

1. nginx（80 / 443 两个 server block）对 ``/manifest.webmanifest``、
   ``/manifest.<hash>.webmanifest``、``/sw.js``、``/registerSW.js`` 一律 410；
2. ``web/dist`` 不产出任何 PWA 产物；
3. vite 配置不再出现 ``VitePWA`` / ``vite-plugin-pwa``；
4. ``package.json`` 的 build 是纯 ``vite build``，无 PWA 变体脚本；
5. 监控脚本以「PWA 不存在」为判据。

原 W80 的「hashed manifest 应 200」「disable: true 兼容」「build 必含
postbuild-fix-manifest.js」等断言随下线作废，不得恢复。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
WEB_DIST = REPO_ROOT / "web" / "dist"


def _read_tunnel_conf() -> str:
    """读取云端 nginx 配置 (tunnel.conf)."""
    conf_path = REPO_ROOT / "nginx" / "cloud" / "tunnel.conf"
    assert conf_path.exists(), f"nginx 配置不存在: {conf_path}"
    return conf_path.read_text(encoding="utf-8")


# ----- nginx 410 防护态 (80 + 443 两个 block) -----


def test_case_1_unhashed_manifest_410_protection():
    """Case 1: unhashed manifest.webmanifest 两个 block 都 410。"""
    conf = _read_tunnel_conf()
    matches = re.findall(
        r"location\s+=\s+/manifest\.webmanifest\s*\{[^}]*return\s+410;",
        conf,
    )
    assert len(matches) >= 2, (
        f"应有 80/443 两个 server block 的 unhashed manifest 410 防护，实际仅 {len(matches)} 处"
    )


def test_case_2_swjs_410_protection():
    """Case 2: sw.js 两个 block 都 410 + no-store（强制浏览器卸载残留 SW）。"""
    conf = _read_tunnel_conf()
    matches = re.findall(
        r"location\s+=\s+/sw\.js\s*\{[^}]*Cache-Control[^}]*no-store[^}]*return\s+410;",
        conf,
    )
    assert len(matches) >= 2, (
        f"应有 80/443 两个 server block 的 sw.js 410 + no-store，实际仅 {len(matches)} 处"
    )


def test_case_3_registerSW_410_protection():
    """Case 3: registerSW.js 两个 block 都 410。"""
    conf = _read_tunnel_conf()
    matches = re.findall(
        r"location\s+=\s+/registerSW\.js\s*\{[^}]*return\s+410;",
        conf,
    )
    assert len(matches) >= 2, (
        f"应有 80/443 两个 server block 的 registerSW.js 410，实际仅 {len(matches)} 处"
    )


def test_case_4_hashed_manifest_410_regex():
    """Case 4: hashed manifest 正则两个 block 都 410（旧书签必须拿到明确 410）。"""
    conf = _read_tunnel_conf()
    matches = re.findall(
        r"location\s+~\s+\^/manifest\\\.\[a-f0-9\]\+\\\.webmanifest\$\s*\{[^}]*return\s+410;",
        conf,
    )
    assert len(matches) >= 2, (
        f"应有 80/443 两个 server block 的 hashed manifest 410 正则，实际仅 {len(matches)} 处"
    )


# ----- dist 与构建配置 -----


def test_case_5_dist_has_no_pwa_artifacts():
    """Case 5: dist 根目录不得有任何 PWA 产物。"""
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


def test_case_6_vite_config_has_no_pwa_plugin():
    """Case 6: vite 配置不得再引用 VitePWA / vite-plugin-pwa。"""
    vite_conf = (REPO_ROOT / "web" / "vite.config.js").read_text(encoding="utf-8")
    # 剔除注释行后再断言（文件里有「PWA 已永久下线，VitePWA 插件已删除」的说明性注释）
    code = "\n".join(
        ln for ln in vite_conf.splitlines() if not ln.lstrip().startswith(("//", "*", "/*"))
    )
    assert "VitePWA" not in code, "vite.config.js 仍引用 VitePWA"
    assert "vite-plugin-pwa" not in code, "vite.config.js 仍 import vite-plugin-pwa"


def test_case_7_build_script_is_plain_vite():
    """Case 7: package.json build 是纯 vite build，无 PWA 变体脚本。"""
    pkg = json.loads((REPO_ROOT / "web" / "package.json").read_text(encoding="utf-8"))
    scripts = pkg["scripts"]
    assert scripts["build"].strip() == "cross-env NODE_ENV=production vite build", (
        f"build 必须只剩纯 vite build，实际: {scripts['build']!r}"
    )
    for obsolete in ("build:raw", "build:pwa", "postbuild:fix-manifest"):
        assert obsolete not in scripts, f"package.json 仍保留已废弃脚本 {obsolete}"
    deps = {**pkg.get("dependencies", {}), **pkg.get("devDependencies", {})}
    assert "vite-plugin-pwa" not in deps, "依赖里仍保留 vite-plugin-pwa"
    assert "workbox-window" not in deps, "依赖里仍保留 workbox-window"


# ----- 运维脚本契约 -----


def test_case_8_monitor_scripts_assert_pwa_absent():
    """Case 8: 监控脚本以「PWA 永久下线」为判据，不再要求 hashed manifest 200。"""
    for name in ("monitor-pwa-manifest.sh", "monitor-sw-cache.sh"):
        script = (REPO_ROOT / "scripts" / name).read_text(encoding="utf-8")
        assert "PWA 永久下线" in script, f"{name} 未写明 PWA 永久下线的判据"
        assert "hashed manifest 应返 200" not in script, f"{name} 仍要求 hashed manifest 200"
        assert "application/manifest+json" not in script, f"{name} 仍在验证 manifest MIME"
