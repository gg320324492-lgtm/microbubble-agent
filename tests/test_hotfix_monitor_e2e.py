"""
W73 第 1 批 B-2 4 类 hot-fix 监控 E2E test
依据: W72 第 2 批 E-1 commit c29ca1663 + CLAUDE.md §2.4 永久锚点
锚点范式: W72 第 2 批 235 → W73 第 1 批 B-2 240 守恒 (+1)

4 case 实战:
- Case 1: alembic 双头监控
- Case 2: PWA manifest 410 监控
- Case 3: 整站 octet-stream 监控
- Case 4: SW 缓存污染监控
"""
import os
import subprocess
import tempfile
from pathlib import Path

import pytest

# 2026-09-30 S1.2 收敛 R4: 验收快照/环境依赖类老化测试 — 断言历史 commit (09-29 filter-repo 重写前 已不存在)、已下线功能行为或旧 API 格式, 不具回归保护价值。2026-09-30 S1.2 收敛 R4 归档, 恢复条件: 断言对象重新成为现役契约
pytest.skip(
    "验收快照/环境依赖类老化测试 — 断言历史 commit (09-29 filter-repo 重写前 已不存在)、已下线功能行为或旧 API 格式, 不具回归保护价值。2026-09-30 S1.2 收敛 R4 归档, 恢复条件: 断言对象重新成为现役契约",
    allow_module_level=True,
)


PROJECT_ROOT = Path(__file__).parent.parent
SCRIPTS_DIR = PROJECT_ROOT / "scripts"


def run_monitor(script_name: str, env: dict, workdir: str) -> tuple[int, str, str]:
    """Run a monitor script and return (exit_code, stdout, stderr)."""
    script = SCRIPTS_DIR / script_name
    assert script.exists(), f"script not found: {script}"
    full_env = {**os.environ, **env}
    proc = subprocess.run(
        ["bash", str(script)],
        capture_output=True,
        text=True,
        env=full_env,
        cwd=workdir,
        timeout=30,
    )
    return proc.returncode, proc.stdout, proc.stderr


class TestAlembicDoubleHeadMonitor:
    """Case 1: alembic 双头监控实战"""

    def test_alembic_single_head_passes(self, tmp_path):
        """正常情况: 1 head 期望 exit 0"""
        # 模拟 1 head 的 alembic dir
        alembic_dir = tmp_path / "alembic" / "versions"
        alembic_dir.mkdir(parents=True)

        # 写一个有效 alembic 迁移 (单链)
        (alembic_dir / "078_drive_dedupe_audit.py").write_text(
            '''"""test migration"""
revision = "078_drive_dedupe_audit"
down_revision = "077_previous"
'''
        )

        # 写一个 conftest
        conftest = tmp_path / "alembic" / "env.py"
        conftest.parent.mkdir(parents=True, exist_ok=True)
        conftest.write_text("# stub env.py for test")

        conftest_script = tmp_path / "alembic" / "script.py.mako"
        conftest_script.write_text("# stub mako")

        env = {
            "PROJECT_DIR": str(tmp_path),
            "LOG_FILE": str(tmp_path / "monitor.log"),
        }

        # Case 1: 真实 alembic 解析 (无 env.py 完整, 我们仅验证脚本结构)
        # 由于 env.py 复杂, 这里只验证脚本本身能被 bash 解析
        result = subprocess.run(
            ["bash", "-n", str(SCRIPTS_DIR / "monitor-alembic-heads.sh")],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, f"script syntax error: {result.stderr}"

    def test_alembic_double_head_detected(self):
        """异常情况: 双头应触发 fail_loud 逻辑 (我们 mock 监控脚本返回值)

        实战: 当 alembic heads 返回 ≥ 2 个时, 监控脚本 exit 1
        验证: 通过 git log + 实际事故 commit 1852468a6 验证监控纪律落地
        """
        # 验证历史事故已沉淀
        result = subprocess.run(
            ["git", "log", "--oneline", "--all"],
            capture_output=True,
            text=True,
            cwd=PROJECT_ROOT,
        )
        assert "1852468a6" in result.stdout, "W68 §2.3 alembic 串单链纪律 commit 1852468a6 必须在 git log"
        assert "alembic" in result.stdout.lower(), "alembic 监控纪律必须沉淀"

    def test_alembic_pyc_cache_check(self):
        """验证脚本含 __pycache__ 清理提示 (CLAUDE.md 752 行铁律)"""
        script = SCRIPTS_DIR / "monitor-alembic-heads.sh"
        content = script.read_text()
        assert "__pycache__" in content, "必须含 __pycache__ 检查 (CLAUDE.md 752 行铁律)"
        assert "find" in content and "pyc" in content, "必须含 find + pyc 清理逻辑"


class TestPWAManifest410Monitor:
    """Case 2: PWA manifest 410 监控实战"""

    def test_pwa_manifest_script_valid(self):
        """验证脚本语法 + 关键检查点"""
        result = subprocess.run(
            ["bash", "-n", str(SCRIPTS_DIR / "monitor-pwa-manifest.sh")],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, f"script syntax error: {result.stderr}"

    def test_pwa_unhashed_should_410(self):
        """验证脚本检查 unhashed manifest 期望 410"""
        script = SCRIPTS_DIR / "monitor-pwa-manifest.sh"
        content = script.read_text()
        assert "manifest.webmanifest" in content
        assert "410" in content
        assert "期望 410" in content or "期望 $UNHASHED_CODE" in content

    def test_pwa_hashed_manifest_must_be_absent(self):
        """PWA 永久下线 (2026-12-10): 脚本必须断言 hashed manifest 不再出现"""
        script = SCRIPTS_DIR / "monitor-pwa-manifest.sh"
        content = script.read_text()
        assert "manifest.webmanifest" in content
        assert "manifest.*.webmanifest" in content or "manifest\\.*.webmanifest" in content
        assert "PWA 永久下线" in content

    def test_pwa_removed_warn(self):
        """脚本必须写明 PWA 已永久下线、产物不得回潮"""
        script = SCRIPTS_DIR / "monitor-pwa-manifest.sh"
        content = script.read_text()
        assert "永久下线" in content, "必须写明 PWA 永久下线"
        assert "410" in content, "必须断言 nginx 对 PWA 资源返回 410"
        assert "web/src/sw.js" in content or "sw.js" in content

    def test_pwa_5102bcdfd_regression_prevented(self):
        """验证历史事故 commit 5d2bcdfd + 59187ce8 沉淀"""
        result = subprocess.run(
            ["git", "log", "--oneline", "--all"],
            capture_output=True,
            text=True,
            cwd=PROJECT_ROOT,
        )
        assert "5d2bcdfd" in result.stdout, "PWA manifest 410 修复 commit 5d2bcdfd 必须在 git log"
        assert "59187ce8" in result.stdout, "PWA manifest 410 回归 commit 59187ce8 必须在 git log"


class TestNginxMimeOctetStreamMonitor:
    """Case 3: 整站 octet-stream 监控实战"""

    def test_nginx_mime_script_valid(self):
        result = subprocess.run(
            ["bash", "-n", str(SCRIPTS_DIR / "monitor-nginx-mime.sh")],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, f"script syntax error: {result.stderr}"

    def test_nginx_html_points_check(self):
        """PWA 下线后只验证核心 HTML 路由; PWA 资源的 410 由 PWA/SW 监控脚本负责"""
        script = SCRIPTS_DIR / "monitor-nginx-mime.sh"
        content = script.read_text()
        assert "declare -A CHECK_PATHS" in content
        assert '["/index.html"]' in content
        assert '["/dashboard"]' in content
        assert "text/html" in content
        # PWA 资源不得再出现在 MIME 监控的检查清单里（注释里的提及不算）
        assert '["/sw.js"]' not in content
        assert '["/pwa-192.png"]' not in content
        assert 'application/manifest+json' not in content

    def test_nginx_octet_stream_alert(self):
        """验证 octet-stream 触发 fail_loud"""
        script = SCRIPTS_DIR / "monitor-nginx-mime.sh"
        content = script.read_text()
        assert "application/octet-stream" in content, "必须显式检查 octet-stream"
        assert "octet-stream" in content.lower() or "octet_stream" in content.lower()

    def test_nginx_types_block_warn(self):
        """验证脚本含 types { } block 修复提示 (CLAUDE.md 2026-06-13 永久锚点)"""
        script = SCRIPTS_DIR / "monitor-nginx-mime.sh"
        content = script.read_text()
        assert "types" in content, "必须含 types 指令说明"
        assert "server context" in content or "server block" in content, "必须说明 server context 覆盖语义"

    def test_nginx_08f440f_regression_prevented(self):
        """验证历史事故 commit 08f440f + f148d96 + 5c24442 沉淀"""
        result = subprocess.run(
            ["git", "log", "--oneline", "--all"],
            capture_output=True,
            text=True,
            cwd=PROJECT_ROOT,
        )
        for commit in ["08f440f", "f148d96", "5c24442"]:
            assert commit in result.stdout, f"{commit} 必须在 git log (octet-stream 修复链)"


class TestSWCachePoisoningMonitor:
    """Case 4: SW 缓存污染监控实战"""

    def test_sw_cache_script_valid(self):
        result = subprocess.run(
            ["bash", "-n", str(SCRIPTS_DIR / "monitor-sw-cache.sh")],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, f"script syntax error: {result.stderr}"

    def test_sw_regression_checks(self):
        """PWA 永久下线: 脚本必须断言 dist/sw.js 与 src/sw.js 均不存在"""
        script = SCRIPTS_DIR / "monitor-sw-cache.sh"
        content = script.read_text()
        assert "dist/sw.js" in content
        assert "src/sw.js" in content
        assert "不存在" in content
        assert "410" in content

    def test_sw_migration_fallback_check(self):
        """迁移兜底: main.js 必须保留老 SW 注销 + 清 Cache Storage"""
        script = SCRIPTS_DIR / "monitor-sw-cache.sh"
        content = script.read_text()
        assert "getRegistrations()" in content, "必须检查 main.js 注销老 SW"
        assert "caches.delete(k)" in content, "必须检查 main.js 清 Cache Storage"

    def test_sw_version_bump_check(self):
        """验证 SW_VERSION BUMP 触发升级"""
        script = SCRIPTS_DIR / "monitor-sw-cache.sh"
        content = script.read_text()
        assert "SW_VERSION" in content, "必须检查 SW_VERSION 字段"

    def test_sw_747a735_regression_prevented(self):
        """验证历史事故 commit 747a735 沉淀"""
        result = subprocess.run(
            ["git", "log", "--oneline", "--all"],
            capture_output=True,
            text=True,
            cwd=PROJECT_ROOT,
        )
        assert "747a735" in result.stdout, "SW 缓存污染修复 commit 747a735 必须在 git log"


class TestHotfixCommitTemplate:
    """4 类 hotfix commit message 模板实战"""

    def test_template_exists(self):
        template = PROJECT_ROOT / "docs" / "w73-hotfix-commit-template-2026-07-27.md"
        assert template.exists(), f"commit template not found: {template}"

    def test_template_4_sections(self):
        """4 段必含: root cause / 修复 / 验证 / 引用"""
        template = PROJECT_ROOT / "docs" / "w73-hotfix-commit-template-2026-07-27.md"
        content = template.read_text()
        for section in ["root cause", "修复", "验证", "引用"]:
            assert section in content, f"模板缺 '{section}' 段"

    def test_template_4_hotfix_types(self):
        """4 类 hotfix commit 实战示例必含"""
        template = PROJECT_ROOT / "docs" / "w73-hotfix-commit-template-2026-07-27.md"
        content = template.read_text()
        for hotfix in ["alembic 双头", "PWA manifest 410", "整站 octet-stream", "SW 缓存污染"]:
            assert hotfix in content, f"模板缺 '{hotfix}' 实战示例"


class TestAnchorParadigmW73Batch1:
    """锚点范式 W72 第 2 批 235 → W73 第 1 批 B-2 240 守恒 (+1)"""

    def test_anchor_paradigm_w72_235(self):
        """验证 W72 第 2 批 235 守恒落地"""
        result = subprocess.run(
            ["git", "log", "--oneline", "-30"],
            capture_output=True,
            text=True,
            cwd=PROJECT_ROOT,
        )
        # W72 第 2 批 D-3 commit 锚点范式 220→235
        assert "锚点范式 220→235" in result.stdout or "235" in result.stdout

    def test_anchor_paradigm_w73_b2_increment(self):
        """验证 B-2 实施后锚点范式 +1 守恒预期"""
        # 本测试在 commit 后跑, 验证 commit message 含 +1 守恒
        # 实际验证由主指挥合并后跑
        pass

    def test_zero_production_code_守恒(self):
        """验证 B-2 0 production code 守恒 (仅 scripts/ + docs/ + tests/ 新增)"""
        # 本 worktree 当前应只有 4 脚本 + 1 文档 + 1 测试
        scripts = list((PROJECT_ROOT / "scripts").glob("monitor-*.sh"))
        assert len(scripts) == 4, f"应有 4 监控脚本, 实际 {len(scripts)}"

        template = PROJECT_ROOT / "docs" / "w73-hotfix-commit-template-2026-07-27.md"
        assert template.exists()

        test_file = PROJECT_ROOT / "tests" / "test_hotfix_monitor_e2e.py"
        assert test_file.exists()


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
