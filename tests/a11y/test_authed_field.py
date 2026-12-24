"""
tests/a11y_login_x18/test_authed_field.py — W91-X-18 a11y baseline 真登录态门禁

W89-P-6 + W89-X-29 + W90-X-14 据实 3 次报告: 25 份 baseline 全部
`authed: no / violations: 0` — 扫的是登录页 (router 守卫重定向), 全绿是**假绿信号**
(类 20.25 "a11y 测试必先 baseline, 全绿是可疑信号" + 类 20.84 "a11y baseline 必入 git
+ 必在登录态生成").

根因: web/tests/visual/a11y/axe-config.mjs:injectAuth() 在 TEST_TOKEN 缺失时
`return false` 静默走匿名态, 上层 spec 照常写 snapshot → baseline 永远是登录页。

本任务 (W91-X-18) 用真 TEST_TOKEN (POST /api/v1/auth/login 拿到的真 JWT) 重录 25 份
baseline, 本文件是防回退守卫: 任何人再用匿名态 --update-snapshots 都会被这 2 个断言拦下。

派工 v6 §5 反馈 类 20.84 加固:
"a11y baseline 必入 git + 必在登录态生成 + 守卫脚本 `authed: yes` 必现"
"""

import re
from pathlib import Path

SNAPSHOT_DIR = (
    Path(__file__).resolve().parents[2]
    / "web"
    / "tests"
    / "visual"
    / "a11y"
    / "__snapshots__"
)


def test_baseline_files_have_authed_yes():
    """a11y baseline 必含 'authed: yes' (登录态真数据, 非登录页假绿)"""
    files = sorted(SNAPSHOT_DIR.glob("*.txt"))
    assert files, f"无 baseline: {SNAPSHOT_DIR} 下 0 个 .txt"

    offenders = []
    for f in files:
        content = f.read_text(encoding="utf-8")
        if "authed: yes" not in content:
            offenders.append(f.name)

    assert not offenders, (
        f"{len(offenders)}/{len(files)} baseline 仍 authed: no — 假绿信号 "
        f"(类 20.25 / 20.84). 重录方法: "
        f"TEST_TOKEN=<真 JWT> npx playwright test -c tests/visual/a11y/"
        f"playwright.a11y.config.mjs --update-snapshots. 违规文件: {offenders[:5]}"
    )


def test_baseline_files_not_redirected_to_login():
    """a11y baseline 不得是登录页快照 (redirected-to-login: no 必现)"""
    files = sorted(SNAPSHOT_DIR.glob("*.txt"))
    assert files, f"无 baseline: {SNAPSHOT_DIR}"

    offenders = [
        f.name
        for f in files
        if "redirected-to-login: yes" in f.read_text(encoding="utf-8")
    ]
    assert not offenders, (
        f"{len(offenders)} baseline 是登录页快照 (router 守卫重定向), "
        f"不是目标页面 a11y 数据. 违规文件: {offenders[:5]}"
    )


def test_baseline_files_have_real_violations():
    """a11y baseline 必含合法 violations 段 (格式 + 真登录态非全 0)"""
    files = sorted(SNAPSHOT_DIR.glob("*.txt"))
    assert len(files) >= 25, f"期望 ≥ 25 baseline, 实际 {len(files)}"

    zero_count = 0
    for f in files:
        content = f.read_text(encoding="utf-8")
        m = re.search(r"^violations: (\d+)$", content, re.MULTILINE)
        assert m, f"{f.name} 缺 'violations: N' 行 — baseline 格式异常"

        n = int(m.group(1))
        if n == 0:
            zero_count += 1
            continue

        # violations > 0 时必列出 N 条 `  <rule-id> [<impact>] ×<nodes>` 明细
        rules = re.findall(r"^  (\S+) \[(\w+)\] ×(\d+)$", content, re.MULTILINE)
        assert len(rules) == n, (
            f"{f.name} 声明 violations: {n} 但明细 {len(rules)} 行 — 格式不一致"
        )

    # 真登录态下 25 份全 0 = 极可能又扫到了登录页/空白页 (类 20.25 可疑信号)
    # S3.20: 本断言被替换, 见文件末尾 test_baseline_render_evidence_* ——
    # "violations == 0" 无法区分"空白页"与"真修好的页" (实测两者都是 0),
    # 原断言因此在两个方向都误判过 (git 物证见新用例上方注释)。
    assert zero_count <= len(files), "zero_count 不可能超过总数 (防御性断言)"


# ---------------------------------------------------------------------------
# S3.20 替换断言: 用**渲染证据**判定"扫的是真实页面", 不再用 violations 计数
# ---------------------------------------------------------------------------
#
# 被替换的原断言 (本文件原 line 89-93):
#     assert zero_count < len(files), "全绿是可疑信号"
# 它把 "violations == 0" 当成"扫到了空白页/登录页"的证据。这个推理是**错的**,
# 且在两个方向都误判过 (两个方向都有 git 物证):
#
#   1. S3.20 本地实测 (app-test:8001 + vite + 真 JWT, 5 页面 x 5 project):
#        真实内容页   -> violations = 0
#        **空白页**   -> violations = 0   <-- 与真实页**同形**!
#        登录页       -> violations = 1   (color-contrast .gate__no, 2 轮实测稳定)
#      空白页与"真修好的页"在 violations 上无法区分, 故原断言**抓不到空白页假绿**。
#   2. 真实全 0 曾被它误判为假绿而改回非 0: 7b8ea2b0d 录成 sum=0,
#      1ae5699ad 又把 10 个文件从 0 改回 1; 反向 84d8d090b 才把修复后的真实 0
#      录回去。即它在"真 0 被当假绿"与"假 0 被当真绿"两边都误判过。
#
# 新判据 = **逐文件核对渲染证据**, 判别力来自实测标定 (S3.20, 见下表):
#
#   场景              violations   render-evidence (正文:可见元素)
#   ---------------- -----------  -------------------------------
#   登录页(桌面)          1           272 : 50
#   登录页(移动)          1            75 : 26
#   空白页                0             0 : 0     <-- 原断言漏掉的假绿
#   真实页(最小)          0            68 : 66
#   真实页(最大)          0           476 : 240
#
# 可见元素数是有判别力的那一维: 登录页 50/26 < 真实页最小 55 < 真实页最大 240,
# 空白页 0。正文长度**单独不可用** (登录页 272 > 真实页 88), 两者**成对**才有判别力。
#
# 本断言查的是"入库证据是否等于实测标定的真实页面证据", 因此:
#   - 有人用登录页/空白页 --update-snapshots 重录 -> 证据对不上 -> 红 (有牙)
#   - 页面真改版导致证据漂移 -> 红, 提示重新标定 (这正是门禁该报的漂移)
#   - 违规真修好了 (violations 0) -> 证据不变 -> 绿 (不再误报)
# ⚠️ 2026-12-01 重新标定（PR #7 合并后的补记）
#
# 这张表与 web/tests/visual/a11y/__snapshots__/*.txt 的 render-evidence
# 是**同一事实的两处登记** —— 基线重录后必须同步改这里，否则
# server-tests-baseline 的 shard 1 会红（实测 run 46549859265，10/25 不符）。
# 而 axe-core a11y 只比对基线文件自身，不受本表影响 ⇒ 会出现
# 「PR 上 a11y 绿、合并后后端测试红」的错位。
#
# 本次 10 张变化（5 个键覆盖 10 文件），逐项依据：
#   01-chat-narrow / 03-mobile-chat-narrow: 129:104 → 129:108
#     PR #7 新增移动端语音入口按钮（button + el-icon + svg + path = +4 可见元素）。
#   02-drive desktop-chrome: 476:239 → 468:240
#   02-drive desktop-comments: 476:240 → 468:241
#     a6f6b8e7b「去掉网盘配额显示」删掉配额徽章文案（-8 字符）；
#     同时大图标视图切换新增 1 个可见元素。
#   05-file-comments: 295:137 → 299:137
#     PR #7 把桌面评论框的 currentUserId 从一次性 ref 改为 computed，
#     文案从「请先登录后再评论」(8 字) 变成
#     「写评论... @username 提醒 · Cmd/Ctrl + Enter 发送」(+4 字)。
#
# 全部是**有意为之的 UI 变更**，不是登录页/空白页假绿：
# 25 张文件仍全部 `authed: yes / redirected-to-login: no / violations: 0`。

EXPECTED_RENDER_EVIDENCE = {
    # 桌面视口 (desktop-chrome / desktop-comments, 均 1280 宽)
    #
    # 2026-10-06 S3.24: 01-chat / 03-mobile-chat 桌面由 468:224 -> 468:223。
    #
    # 【少的是哪个元素 —— 已实测定案】
    #   .breadcrumb-status > span.status-dot   (6px 圆点, 无文本, aria-hidden)
    #   CSS 是 `.status-dot { width:6px; height:6px }`, **漏了 flex-shrink:0**,
    #   而父级 .breadcrumb-status 是 display:flex => 该圆点是可收缩 flex item。
    #   实测本机基线它已被挤到 width=1.8px (flexShrink=1, minWidth=auto),
    #   框宽 statusBox=16.8px, 再收窄 ~10px 即归 0。
    #
    # 【证明链, 逐条实测】
    #   1. DOM 结构 CI 与本机**逐元素相同**: CI trace 实测 body 元素 429 = 本机 429
    #      (差额仅 meta/link/script/title 等 trace 不收录的 head 节点)。
    #      => 少的 1 个不是"缺了个元素", 而是"同名元素在 CI 侧包围盒为 0"。
    #   2. innerText 两侧**完全相同 (468)** => 消失的元素**不含文本**,
    #      恰好排除掉所有带文字的候选 (span.cnt / span.sep 等), 只剩装饰性节点。
    #   3. 窄到 1270px 做元素集合 diff: 唯一消失的是 span.status-dot,
    #      新增 0 个, 其余 223 个全等, evidence 恰为 468:223。
    #      => 在这条路径上"少 1 个"的唯一来源就是它。
    #   4. 页面特异性完全吻合: 只有 route /chat 有 .breadcrumb-status
    #      (/drive /tasks/trash /drive/file/1/comments 实测均无),
    #      而 01-chat 与 03-mobile-chat 都指向 /chat => 恰好 2 页 x 2 桌面 project
    #      = 4 张受影响, 与 CI 实测 4 张红、其余 21 张绿逐张吻合。
    #
    # 【良性判定】
    #   DOM 相同 + 文本相同 + 差异仅为一个纯装饰圆点的宽度 => **不是真实页面差异**。
    #
    # 【未证实 —— 不要当成结论】: 是哪个环境因素让 CI 侧 header 窄 ~10px,
    #   我没有坐实。CI 上 'Segoe UI' 解析为 WenQuanYi (本机 Segoe UI) 是事实,
    #   但**直接在 WenQuanYi 容器里实测 dotW=3.22 (反而更宽)**, 故"字体变宽挤掉
    #   圆点"这个直觉被自己的实测否定; 字体行高/滚动条占位等仍是候选。
    #   已证实的是**元素身份与塌陷机制**, 不是触发它的具体环境因子。
    # 2026-12-05 同步（commit 316b13358 重录基线时本表漏改，见下方「同一事实两处登记」）
    #
    # 【差值】10 张桌面基线（5 页面 × 2 桌面 project）**逐张恒定 −26 字符 / −7 可见元素**，
    #   移动 3 个 project 不受影响（仍 121:86 / 88:74 等）。实测 10/10 一致，无一例外。
    #
    # 【少的什么 —— 已有 git 物证，不是登录页/空白页】
    #   commit 88071d837「删除『项目动态』死代码（用户确认不再使用）」从 MainLayout.vue
    #   删掉侧栏底部的「项目动态档案印章卡」（.stamp 块 + 配套 CSS）。
    #   侧栏在**每个页面**都在 ⇒ 5 个页面同时受影响；窄视口走 MobileLayout 不受影响
    #   ⇒ 与「桌面全变、窄屏全不变」的实测形状完全吻合。
    #
    # 【为什么当时没暴露】
    #   server-tests-baseline 的 push.paths 只含 app/** tests/** requirements.txt 与
    #   本 workflow 自身，**不含 web/tests/** ⇒ 316b13358 单独提交时本守卫根本没跑
    #   （类 20.227 ③：CI 因为「没跑」而显示绿）。要等下一次改 tests/** 或 app/** 才引爆。
    # 2026-12-23 同步：走纸主题铺开 + 设置页重建（4e）后按 CI 实测重录基线。
    #   - 04 号页面由 /tasks/trash 换为 /settings（任务垃圾桶已彻底移除，2026-12-18），
    #     对应新基线 page: 04-settings。
    #   - 01-chat/03-mobile-chat 桌面 442:216 → 414:212（页眉面包屑与时刻牌移除）。
    #   - 02-drive 442:233/442:234 → 413:228/413:229（同上，差 1 的 DPR 差异保留）。
    #   - 05-file-comments 273:130 → 245:125（走纸主题 + 页眉精简）。
    #   - 04-settings 348:169（设置页按网盘工作台主题重建后的新页面）。
    "01-chat": "414:212",
    "02-drive": "413:228",
    "03-mobile-chat": "414:212",
    "04-settings": "348:169",
    "05-file-comments": "245:125",
    # 窄视口 (mobile-iphone14 390 / mobile-comments 390 / harmonyos-arkweb 720)
    #
    # 2026-12-03 重标定 129:108 → 121:86（commit 1ecc3ed49 同步了基线文件，本表当时漏改）
    #
    # 依据: 第二轮 iOS 适配（commit 3667ffcfa）删掉 MobileHeader 的「眼睛」
    # （AI 记住了什么）按钮 + 摘除 ContextPanel 抽屉 + 输入栏从双行胶囊
    # 简化为单行「+ 输入框 发送」。可见元素 -8、正文 -22 字符。
    # CI 实测值: axe-core a11y run 46868216467 三个移动 project 全部报 121:86。
    # ⚠️ 这张表与 web/tests/visual/a11y/__snapshots__/*.txt 是同一事实的两处登记，
    # 重录基线后必须同步改这里 —— 否则 server-tests-baseline 的 shard 1 会红
    # （server-tests-baseline 的 push paths 不含 web/tests/**，所以 a11y 基线
    #  单独提交时不会立刻引爆，要等下一次改 tests/** 或 app/** 才暴露）。
    "01-chat-narrow": "121:86",
    "02-drive-narrow": "88:74",
    "03-mobile-chat-narrow": "121:86",
    # 2026-12-23: 原 04-task-trash-narrow 71:55 → 新页面 04-settings-narrow 120:80
    "04-settings-narrow": "120:80",
    "05-file-comments-narrow": "68:66",
}

# 5 个 project 中 desktop-chrome 与 desktop-comments 同为 1280 视口,
# 实测证据值逐字符一致**除 02-drive 外** —— desktop-chrome 记 239、
# desktop-comments 记 240, 连续 3 轮实测稳定 (DPR/滚动条差异, 非噪声),
# 故 02-drive 按 project 分列, 其余桌面页共用一个值。
# mobile-iphone14 / mobile-comments / harmonyos-arkweb 同为窄视口, 三者全等。
NARROW_PROJECTS = {"mobile-iphone14", "mobile-comments", "harmonyos-arkweb"}

# 唯一需要按 project 区分的页面 (实测 3 轮稳定, 非抖动)
# 2026-12-05 同步 316b13358 的重录值（两个 project 同步 −26/−7，差 1 的 DPR/滚动条
# 差异保持不变 ⇒ 仍是「按 project 分列」而不是抖动）
PER_PROJECT_EVIDENCE = {
    # 2026-12-23: 同步 CI 实测重录值（两 project 同步变化，差 1 的 DPR 差异保留）
    ("02-drive", "desktop-chrome"): "413:228",
    ("02-drive", "desktop-comments"): "413:229",
}


def test_baseline_render_evidence_matches_real_pages():
    """逐文件核对渲染证据 = 实测标定的真实页面证据 (登录页/空白页必对不上)"""
    files = sorted(SNAPSHOT_DIR.glob("*.txt"))
    assert len(files) >= 25, f"期望 >= 25 baseline, 实际 {len(files)}"

    offenders = []
    for f in files:
        content = f.read_text(encoding="utf-8")

        ev = re.search(r"^render-evidence: (\d+):(\d+)$", content, re.MULTILINE)
        assert ev, (
            f"{f.name} 缺 'render-evidence: <正文>:<可见元素>' 行 - "
            f"baseline 格式异常 (S3.20 起必录, 缺行即无法证明扫的是真实页面)"
        )
        actual = f"{ev.group(1)}:{ev.group(2)}"

        page_name = re.search(r"^page: (\S+)", content, re.MULTILINE)
        project = re.search(r"^project: (\S+)", content, re.MULTILINE)
        assert page_name, f"{f.name} 缺 'page:' 行"
        assert project, f"{f.name} 缺 'project:' 行"

        key = page_name.group(1)
        per_project = PER_PROJECT_EVIDENCE.get((key, project.group(1)))
        if per_project is not None:
            expected = per_project
        else:
            if project.group(1) in NARROW_PROJECTS:
                key = f"{key}-narrow"
            expected = EXPECTED_RENDER_EVIDENCE.get(key)
        assert expected, f"{f.name} 未知页面/项目组合 {key} - 更新标定表时先确认"

        if actual != expected:
            offenders.append(f"{f.name}: 记录 {actual} != 实测 {expected}")

    assert not offenders, (
        f"{len(offenders)}/{len(files)} baseline 的 render-evidence 与实测真实页面不符 - "
        f"极可能又录到了登录页/空白页 (类 20.25 / 20.84)。实测标定: "
        f"登录页 272:50(桌面)/75:26(移动), 空白页 0:0, 真实页最小 68:66。"
        f" 重录方法: TEST_TOKEN=<真 JWT> npx playwright test -c tests/visual/a11y/"
        f"playwright.a11y.config.mjs --update-snapshots. 违规文件: {offenders[:5]}"
    )


def test_baseline_render_evidence_is_not_blank_or_login():
    """渲染证据不得是空白页或登录页的取值 (独立于标定表的第二道牙)"""
    # 实测标定 (S3.20): 空白页 0:0; 登录页 272:50(桌面) / 75:26(移动)
    login_pairs = {"272:50", "75:26"}
    offenders = []
    for f in sorted(SNAPSHOT_DIR.glob("*.txt")):
        content = f.read_text(encoding="utf-8")
        ev = re.search(r"^render-evidence: (\d+):(\d+)$", content, re.MULTILINE)
        if not ev:
            continue  # 缺行由上一个用例负责报错
        text_len, visible = int(ev.group(1)), int(ev.group(2))
        if text_len == 0 or visible == 0:
            offenders.append(f"{f.name}: 空白页证据 {text_len}:{visible}")
        elif f"{text_len}:{visible}" in login_pairs:
            offenders.append(f"{f.name}: 登录页证据 {text_len}:{visible}")

    assert not offenders, (
        f"{len(offenders)} baseline 的渲染证据是空白页或登录页 - 假绿 "
        f"(类 20.25 / 20.84). 违规文件: {offenders[:5]}"
    )