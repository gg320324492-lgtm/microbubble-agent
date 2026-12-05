"""本机 nginx 容器配置的结构守卫（2026-12-04）。

事故
----
`nginx/conf.d/` 被本机 nginx 容器**整体挂载**进 `/etc/nginx/conf.d`
（`nginx/nginx.conf` 里 `include /etc/nginx/conf.d/*.conf`），同时它又是云端配置的
仓库侧来源（`tunnel.conf` / `releases.conf`）。2026-12-02 往同一个目录加了
`releases.conf`（引用只在 ECS 上存在的证书）⇒ 本机容器**平时不重启所以看不出来**，
Docker 一重启就 `cannot load certificate` 崩溃循环
（实测 2026-12-04 19:07 起 RestartCount 44，`http://127.0.0.1/` 全挂，
而 `127.0.0.1:8000` 一直 200 —— 极易误判成应用故障）。

为什么是结构问题
----------------
一个目录同时承担两个互不相容的职责，迟早会混。修法是物理分离：

* `nginx/cloud/`  —— 云端配置源，`scripts/deploy-auto.sh` 拷贝到 ECS；
* `nginx/conf.d/` —— 本机容器挂载目录，只放本机配置。

本文件守的不变量
----------------
1. 本机目录里不得出现云端专属内容：证书指令、非 compose 服务名的 upstream、
   `https` upstream、云端域名、`/opt/...` root。
   （容器里的 `127.0.0.1` 是**容器自己**，不是宿主、也不是隧道端点。）
2. 云端目录必须正好是 `deploy-auto.sh` 实际拷贝的那些文件，且 `deploy-auto.sh`
   不得再引用旧路径（留一个就是「下次部署静默不同步」）。
3. 本机目录里不得有 nginx 永远不会 include 的文件（只 include `*.conf`）——
   `custom-mime.types` 与 `http-only.conf` 就这样躺了几个月。
4. `docker-compose.yml` 只挂本机目录；证书体检 workflow 的 `paths` 过滤里
   每一条都必须真的匹配得到文件（原来的 `scripts/ops/**` 是个永不触发的死过滤器）。
"""
from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
LOCAL_DIR = REPO_ROOT / "nginx" / "conf.d"
CLOUD_DIR = REPO_ROOT / "nginx" / "cloud"
COMPOSE = REPO_ROOT / "docker-compose.yml"
DEPLOY_AUTO = REPO_ROOT / "scripts" / "deploy-auto.sh"
CERT_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "cert-expiry-check.yml"

# 云端才有的站点（ECS nginx 提供服务；本机容器只服务 127.0.0.1 / localhost）
CLOUD_ONLY_SERVER_NAMES = {"mnb-lab.cn", "www.mnb-lab.cn", "releases.mnb-lab.cn"}

_COMMENT_LINE = re.compile(r"^\s*#")
_SERVICE_KEY = re.compile(r"^  ([A-Za-z0-9][A-Za-z0-9_.-]*):\s*(?:#.*)?$")


def _strip_comments(text: str) -> str:
    """去掉整行注释 —— 判据针对**会被 nginx 解析的内容**，不是注释里的提及（类 20.225）。"""
    return "\n".join(line for line in text.splitlines() if not _COMMENT_LINE.match(line))


def _local_confs() -> list[Path]:
    return sorted(p for p in LOCAL_DIR.iterdir() if p.is_file())


def _compose_services() -> set[str]:
    """从 docker-compose.yml 顶层 `services:` 键里取服务名（不引入 PyYAML 依赖）。"""
    text = COMPOSE.read_text(encoding="utf-8")
    m = re.search(r"(?m)^services:\s*$", text)
    assert m, "docker-compose.yml 找不到顶层 services:"
    names: set[str] = set()
    for line in text[m.end():].splitlines():
        if line and not line.startswith((" ", "\t", "#")):
            break  # 顶层下一个键 ⇒ services 块结束
        mm = _SERVICE_KEY.match(line)
        if mm:
            names.add(mm.group(1))
    assert {"app", "minio"} <= names, f"compose 服务名解析失败: {sorted(names)}"
    return names


def _nginx_service_block() -> str:
    text = COMPOSE.read_text(encoding="utf-8")
    m = re.search(r"(?m)^  nginx:\s*$", text)
    assert m, "docker-compose.yml 找不到 nginx 服务"
    block: list[str] = []
    for line in text[m.end():].splitlines():
        if re.match(r"^  \S", line):
            break
        block.append(line)
    return "\n".join(block)


def _push_paths(text: str) -> list[str]:
    """取 `on.push.paths` 的条目（列表里夹着注释行也要能取全）。"""
    lines = text.splitlines()
    start = None
    for n, line in enumerate(lines):
        if line.strip() == "paths:" and n > 0 and lines[n - 1].strip() == "push:":
            start = n
            break
    if start is None:
        return []
    out: list[str] = []
    for line in lines[start + 1:]:
        if not line.startswith(("    ", "\t")):
            break
        m = re.match(r'^\s+-\s*"?([^"#]+?)"?\s*(?:#.*)?$', line)
        if m:
            out.append(m.group(1).strip())
    return out


# ---------------------------------------------------------------------------
# 1. 本机目录不得混入云端内容
# ---------------------------------------------------------------------------
def test_local_dir_is_not_empty():
    assert _local_confs(), f"{LOCAL_DIR} 里没有任何配置 —— 本机 nginx 会 404"


def test_local_dir_has_no_files_nginx_would_never_load():
    stray = [p.name for p in _local_confs() if p.suffix != ".conf"]
    assert not stray, f"本机目录里有 nginx 永远不会 include 的死文件: {stray}"


def test_local_conf_has_no_cloud_only_content():
    services = _compose_services()
    problems: list[str] = []
    for path in _local_confs():
        body = _strip_comments(path.read_text(encoding="utf-8"))
        if re.search(r"(?m)^\s*ssl_certificate(_key)?\b", body):
            problems.append(
                f"{path.name}: 引用了 ssl_certificate —— 本机容器加载不到云端证书会直接启动失败"
            )
        for m in re.finditer(r"(?m)^\s*proxy_pass\s+(\w+)://([^/;\s]+)", body):
            scheme, target = m.group(1), m.group(2)
            host = re.sub(r":\d+$", "", target)
            if scheme != "http":
                problems.append(f"{path.name}: proxy_pass 用了 {scheme}:// —— 本机 upstream 只允许 http")
            if host not in services:
                problems.append(
                    f"{path.name}: proxy_pass 指向 {host!r} —— 不在 compose 服务名 {sorted(services)} 里"
                    "（容器内 127.0.0.1 是容器自己，不是宿主也不是隧道端点）"
                )
        for m in re.finditer(r"(?m)^\s*server_name\s+([^;]+);", body):
            for name in m.group(1).split():
                if name in CLOUD_ONLY_SERVER_NAMES:
                    problems.append(f"{path.name}: server_name {name} 是云端站点，本机容器不服务它")
        for m in re.finditer(r"(?m)^\s*root\s+(\S+);", body):
            if m.group(1).startswith("/opt/"):
                problems.append(f"{path.name}: root {m.group(1)} 是云端路径")
    assert not problems, "本机 nginx 配置里混进了云端专属内容:\n" + "\n".join(problems)


# ---------------------------------------------------------------------------
# 2. 云端目录 == deploy-auto.sh 实际拷贝的集合
# ---------------------------------------------------------------------------
def test_cloud_dir_is_exactly_what_deploy_script_copies():
    text = DEPLOY_AUTO.read_text(encoding="utf-8")
    sources = re.findall(r'cp\s+"\$PROJECT_DIR/([^"]+)"\s+/etc/nginx/conf\.d/', text)
    assert sources, "deploy-auto.sh 里找不到任何 cp 到 /etc/nginx/conf.d/ 的配置同步"
    for src in sources:
        assert src.startswith("nginx/cloud/"), f"deploy-auto.sh 拷贝的是 {src} —— 云端配置只能放在 nginx/cloud/"
        assert (REPO_ROOT / src).is_file(), f"deploy-auto.sh 拷贝的 {src} 不存在"
    # 只看仓库侧来源路径 `$PROJECT_DIR/nginx/conf.d/...`；目标侧
    # `/etc/nginx/conf.d/releases.conf` 本来就含这个子串，不是旧引用（类 20.225）。
    stale = re.findall(r'\$PROJECT_DIR/nginx/conf\.d/\S+', text)
    assert not stale, f"deploy-auto.sh 仍引用旧的仓库侧路径 {stale}（下次部署会静默不同步）"
    on_disk = {p.relative_to(REPO_ROOT).as_posix() for p in CLOUD_DIR.iterdir() if p.is_file()}
    assert on_disk == set(sources), (
        f"nginx/cloud/ 的内容 {sorted(on_disk)} 与 deploy-auto.sh 实际拷贝的 {sorted(set(sources))} 不一致"
    )


def test_compose_mounts_only_the_local_dir():
    # 判据只看 volumes 的条目：注释里解释「云端配置在 nginx/cloud/」会被纯文本匹配误伤
    # （类 20.225：注释里的提及 ≠ 配置）。
    block = _strip_comments(_nginx_service_block())
    mounts = re.findall(r"(?m)^\s+-\s*(\./nginx/\S+?):(\S+?):ro\s*$", block)
    assert ("./nginx/conf.d", "/etc/nginx/conf.d") in mounts, f"nginx 服务必须挂载本机配置目录: {mounts}"
    for src, _dst in mounts:
        assert not src.startswith("./nginx/cloud"), f"nginx 服务不得挂载云端配置目录: {src}"


# ---------------------------------------------------------------------------
# 3. 证书体检 workflow 的 paths 过滤不许有死条目
# ---------------------------------------------------------------------------
def test_cert_workflow_paths_all_match_real_files():
    """paths 里有一条永远匹配不到的路径 = 看着在监听、实际监听不到（原 `scripts/ops/**`）。"""
    entries = _push_paths(CERT_WORKFLOW.read_text(encoding="utf-8"))
    assert entries, "cert-expiry-check.yml 找不到 on.push.paths"
    assert "nginx/cloud/**" in entries, "改了云端 nginx 配置必须触发证书体检"
    for entry in entries:
        if any(c in entry for c in "*?["):
            hits = list(REPO_ROOT.glob(entry))
        else:
            hits = [REPO_ROOT / entry]
        assert any(h.exists() for h in hits), f"paths 条目 {entry!r} 匹配不到任何文件 —— 永不触发的死过滤器"
