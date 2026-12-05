"""静态门禁的守卫（2026-12-05）

## 守什么

`ruff.toml` + `.github/workflows/static-guard.yml` 是本仓**第一道静态检查**。
在它之前，全仓没有任何工具会报「引用了未定义的名字」——于是 `thumbnail_tasks`
的 NameError 存活了 5 个月、`agentic_loop` 综合阶段的 `ctx` 未定义存活了 5 个月。

门禁本身会腐化（规则被悄悄删掉、workflow 被改成 `continue-on-error`、
或者根本没人跑），所以本文件守三条：

1. **规则集不能被悄悄缩小** —— `F821` / `W605` 必须在；
2. **workflow 必须真的执行 ruff**，且没有 `continue-on-error`；
3. **门禁必须真会红** —— 在临时目录造一个引用未定义名字的文件，断言 ruff 报 F821
   且退出码非 0（类 20.220 / 20.222：门禁必须证明自己挡得住）。

第 3 条需要 `ruff` 可执行；没装时**跳过并说明**（不是静默通过）。

不连 DB / 网络。
"""
from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
RUFF_TOML = REPO_ROOT / "ruff.toml"
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "static-guard.yml"
REQUIREMENTS_DEV = REPO_ROOT / "requirements-dev.txt"

# 必须选中的规则（每条都对应一类真实事故）
REQUIRED_RULES = {
    "F821",  # undefined-name —— thumbnail_tasks / agentic_loop / push_service 三起事故
    "W605",  # invalid-escape-sequence —— 未来 Python 版本会从警告升级为语法错误
}


def _ruff() -> str | None:
    return shutil.which("ruff")


# ============================================================================
# 1. 规则集
# ============================================================================


class TestRuleSet:
    def test_config_exists(self):
        assert RUFF_TOML.is_file(), "ruff.toml 是门禁的唯一判据来源，不能没有"

    def test_required_rules_are_selected(self):
        text = RUFF_TOML.read_text(encoding="utf-8")
        # 只看 `select = [...]` 那一段（不 grep 全文：注释里的提及会假阳性，类 20.225）
        start = text.index("select = [")
        end = text.index("]", start)
        block = text[start:end]
        for rule in REQUIRED_RULES:
            assert f'"{rule}"' in block, f"{rule} 必须在 select 里 —— 它是事故主角"

    def test_excludes_carry_a_reason(self):
        """每条 exclude / per-file-ignore 都必须写理由，否则等于悄悄让门禁变绿。"""
        text = RUFF_TOML.read_text(encoding="utf-8")
        assert "docs/design-proposals/**" in text
        assert "exec(" in text, "docs 的豁免必须写明原因（exec 注入变量）"

    def test_exclude_is_top_level_not_under_lint(self):
        """`exclude` 必须是顶层设置 —— 放在 `[lint]` 下会被当成规则选择器而解析失败。

        2026-12-05 实测：报 `Unknown rule selector: .claude/worktrees`，整个门禁跑不起来。
        用 tomllib 真解析一遍（不是 grep 文本）。
        """
        import tomllib

        cfg = tomllib.loads(RUFF_TOML.read_text(encoding="utf-8"))
        assert isinstance(cfg.get("exclude"), list), (
            "exclude 必须是顶层数组；实际顶层键：" + repr(sorted(cfg))
        )
        assert ".claude/worktrees" in cfg["exclude"]
        assert "exclude" not in cfg.get("lint", {}), "exclude 不得出现在 [lint] 下"
        assert isinstance(cfg["lint"]["select"], list)
        assert isinstance(cfg["lint"].get("per-file-ignores"), dict)

    def test_ruff_version_is_pinned(self):
        # 判据只看**非注释行**：注释里提到 `-r requirements.txt`（解释为什么不用它）
        # 会让 grep 假阳性 —— 这正是类 20.225 的坑（本断言第一版就栽在这里）。
        effective = [
            line.strip()
            for line in REQUIREMENTS_DEV.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        assert any(line.startswith("ruff==") for line in effective), (
            f"lint 规则集随版本漂移 ⇒ 必须钉死版本，实际有效行：{effective}"
        )
        assert not any("requirements.txt" in line for line in effective), (
            f"requirements-dev 不应引全量依赖（会连带装 torch ~2GB），实际有效行：{effective}"
        )


# ============================================================================
# 2. workflow 真的执行 ruff
# ============================================================================


class TestWorkflow:
    def _wf(self) -> dict:
        # ⚠️ 顶层 `on:` 会被 YAML 解析成布尔 True（类 20.225 ⑤）
        return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))

    def test_workflow_exists(self):
        assert WORKFLOW.is_file()

    def test_workflow_runs_ruff(self):
        wf = self._wf()
        steps = wf["jobs"]["ruff"]["steps"]
        runs = "\n".join(s.get("run", "") for s in steps)
        assert "ruff check" in runs, "workflow 必须真的执行 `ruff check`"

    def test_workflow_has_no_continue_on_error(self):
        """`continue-on-error: true` 会让门禁永远绿 —— 禁止出现。"""
        wf = self._wf()
        job = wf["jobs"]["ruff"]
        assert not job.get("continue-on-error"), "job 级 continue-on-error 禁止"
        for step in job["steps"]:
            assert not step.get("continue-on-error"), (
                f"step `{step.get('name')}` 用了 continue-on-error"
            )

    def test_workflow_does_not_install_full_requirements(self):
        wf = self._wf()
        runs = "\n".join(s.get("run", "") for s in wf["jobs"]["ruff"]["steps"])
        assert "requirements-dev.txt" in runs
        assert "requirements.txt\n" not in runs and "-r requirements.txt" not in runs, (
            "静态门禁只装 ruff —— 装全量依赖（torch ~2GB）会让它变成最慢的门禁"
        )

    def test_workflow_proves_the_gate_can_fail(self):
        """workflow 里必须有一步证明「门禁真会红」（类 20.222）。"""
        wf = self._wf()
        runs = "\n".join(s.get("run", "") for s in wf["jobs"]["ruff"]["steps"])
        assert "undefined_name" in runs or "undefined" in runs, (
            "必须有一步造一个引用未定义名字的文件并断言 ruff 非零退出"
        )
        assert "exit 1" in runs, "证明步骤在门禁失效时必须让 workflow 失败"

    def test_runner_is_pinned_ubuntu(self):
        """runner 必须钉死版本（与类 20.230 同族：本仓已把 ubuntu-latest 全部钉死）。"""
        wf = self._wf()
        runs_on = wf["jobs"]["ruff"]["runs-on"]
        assert runs_on.startswith("ubuntu-"), f"runner 必须是 ubuntu，实际 {runs_on}"
        assert runs_on != "ubuntu-latest", "必须钉死版本，不能用浮动 latest"

    def test_push_paths_cover_python_sources(self):
        wf = self._wf()
        on = wf.get(True, wf.get("on")) or {}
        paths = (on.get("push") or {}).get("paths") or []
        for needed in ("app/**", "scripts/**", "tests/**", "alembic/**", "ruff.toml"):
            assert needed in paths, f"push.paths 缺 {needed} ⇒ 改它不会触发门禁"


# ============================================================================
# 3. 门禁真会红（需要 ruff 可执行）
# ============================================================================


@pytest.mark.skipif(_ruff() is None, reason="未安装 ruff（pip install -r requirements-dev.txt）")
class TestGateActuallyFails:
    def test_undefined_name_is_reported_and_exit_nonzero(self, tmp_path):
        bad = tmp_path / "bad.py"
        bad.write_text("def f():\n    return undefined_name_xyz\n", encoding="utf-8")
        shutil.copy(RUFF_TOML, tmp_path / "ruff.toml")
        proc = subprocess.run(
            [_ruff(), "check", "--no-cache", str(bad.name)],
            cwd=tmp_path, capture_output=True, text=True,
        )
        assert proc.returncode != 0, (
            f"门禁失效：引用未定义名字的文件没有让 ruff 报错\n{proc.stdout}\n{proc.stderr}"
        )
        assert "F821" in proc.stdout, f"必须报 F821，实际：\n{proc.stdout}"

    def test_invalid_escape_is_reported(self, tmp_path):
        bad = tmp_path / "bad_escape.py"
        bad.write_text('x = "\\d"\n', encoding="utf-8")
        shutil.copy(RUFF_TOML, tmp_path / "ruff.toml")
        proc = subprocess.run(
            [_ruff(), "check", "--no-cache", str(bad.name)],
            cwd=tmp_path, capture_output=True, text=True,
        )
        assert proc.returncode != 0
        assert "W605" in proc.stdout, f"必须报 W605，实际：\n{proc.stdout}"

    def test_clean_file_passes(self, tmp_path):
        good = tmp_path / "good.py"
        good.write_text("def f():\n    return 1\n", encoding="utf-8")
        shutil.copy(RUFF_TOML, tmp_path / "ruff.toml")
        proc = subprocess.run(
            [_ruff(), "check", "--no-cache", str(good.name)],
            cwd=tmp_path, capture_output=True, text=True,
        )
        assert proc.returncode == 0, f"干净文件不该红：\n{proc.stdout}\n{proc.stderr}"

    def test_repo_is_currently_clean(self):
        """全仓在选定规则下必须 0 命中（门禁上线即绿；红了的门禁会被绕过）。"""
        proc = subprocess.run(
            [_ruff(), "check", "--no-cache", "--statistics", "."],
            cwd=REPO_ROOT, capture_output=True, text=True,
        )
        assert proc.returncode == 0, (
            "仓库在静态门禁下不干净 —— 要么修掉，要么确认是既有欠债并显式豁免：\n"
            f"{proc.stdout}\n{proc.stderr}"
        )
