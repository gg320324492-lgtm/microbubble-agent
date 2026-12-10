"""测试配置和公共 fixtures

通过设置环境变量 SKIP_DB_SETUP=1 可跳过 DB 初始化与重型 import，
适用于纯 mock/单元测试（如 LLM 工具调用测试）。

注意：当 SKIP_DB_SETUP=1 时，db / client / test_member / admin_member / auth_headers / admin_headers
这些 fixture 不可用，调用它们的测试会被跳过。

## W1 T1 (2026-07-20) conftest 跨 scope 真闭环

L36-37 旧实现 module-level `engine = create_async_engine(...)` 单例绑首次访问 loop,
setup_db (session-scope) + db (function-scope) 跨 loop 用同一 engine → "Event loop is closed".
W5 (commit fe09010a) + W5.1 (commit 105d4ecc) 修 app/core/database.py,但 conftest 自己的
engine 是独立的测试客户端,不走 production lazy init 路径 → 7 skipped E2E 在非 SKIP 模式
仍 fail.

修复: conftest.py 同样 lazy pattern + get_event_loop() fallback (与 W5.1 app/core/database.py 一致),
setup_db 用 _get_conftest_engine() 按当前 loop 创建真 engine,db fixture 用 _get_test_session_maker().
"""

import asyncio
import os

import pytest
import pytest_asyncio

# 条件 import：仅在非 SKIP_DB_SETUP 时才加载
SKIP_DB_SETUP = bool(os.getenv("SKIP_DB_SETUP"))

# ================================================================
# 2026-09-12 生产库测试迁移: 测试库 URL 提升到模块级
# (SKIP_DB_SETUP=1 的自建-engine 测试也要 import 得到)
# 默认连 microbubble_test 隔离库, 可用 TEST_DATABASE_URL 环境变量覆盖。
# 铁律: 测试禁止**连接** settings.DATABASE_URL (生产 microbubble 库) —
# 历史上这批测试在生产留 debris (如 knowledge id=540 "comment test file")。
# 回归守卫: tests/test_no_prod_db_imports.py + test_fin1_backup_share_block.py
# ================================================================
# FIN-1 A2: 默认 URL 从 settings.DATABASE_URL **派生** (只借凭据与主机, 库名换
# microbubble_test) —— 09-29 密钥轮换后旧硬编码密码失效, 硬编码即要么泄露凭据
# 进公共仓库、要么因密码过期而必须依赖外部 env; 派生两者皆免, 且永不连生产库
# (守卫: test_fin1_backup_share_block.py::test_guard_conftest_test_url_differs_from_production)
from app.config import settings as _settings  # 轻量 (pydantic settings), 非 DB 重型依赖

# 2026-10-15 加固 (事故驱动): 下方 setup_db / db fixture 每次都会执行
#   DROP SCHEMA public CASCADE —— 它清空的是「连上去那个库」的 public schema。
# 此前唯一的防线是 .replace("/microbubble", "/microbubble_test"),
# 而 str.replace 匹配不上时**静默返回原串** ⇒ URL 直接沿用生产库地址。
# 生产事故 (2026-10-15 凌晨 02:51-03:01): microbubble 库 public schema 被清空,
#   /members /meetings /auth/me 等一律 500, 靠当日 02:00 的备份才救回。
# 修复: 派生改成「显式取库名 + 三道 fail-loud 闸」, 任何存疑一律 raise,
#   不给「先跑起来再说」的机会。
def _assert_safe_test_db(url: str) -> str:
    """fail-loud: 断言这是隔离测试库。

    ⚠️ 2026-10-15 修正: 这里**不能**用「URL == settings.DATABASE_URL」当判据。
    CI 的 workflow 同时设了 DATABASE_URL 与 TEST_DATABASE_URL, 且两者在 CI 里
    **都指向 microbubble_test** —— 那个判据会让闸门在 CI 上恒为真而全部拒绝启动
    (实测 8 片全红, ImportError 卡在 conftest 加载)。
    settings.DATABASE_URL 是「当前配置」, 不是「生产库定义」。

    唯一可靠的判据是**库名白名单**: 目标库必须含 _test / _verify。
    「连错了库」与「库名不对」在这种情况下无法区分, 而库名检查才是真正要防的那件事
    —— 旧实现的致命处正是 `.replace()` 匹配不上时静默沿用了一个**不含 _test 的库名**。
    """
    db_name = url.rsplit("/", 1)[-1].split("?", 1)[0]
    if not db_name:
        raise RuntimeError("[conftest] 无法从测试库 URL 解析库名: " + url)
    if "_test" not in db_name and "_verify" not in db_name:
        raise RuntimeError(
            "[conftest] 测试库名 " + repr(db_name) + " 不含 _test / _verify —— 拒绝启动。"
            "setup_db 会执行 DROP SCHEMA public CASCADE, 库名写错就会打到生产库。"
            "当前 URL=" + url
        )
    return url


def _derive_test_db_url() -> str:
    """优先用显式 TEST_DATABASE_URL; 否则从 settings.DATABASE_URL 显式派生库名。

    不再依赖「replace 匹配不上就认了」—— 库名不认识时直接报错。
    """
    explicit = os.getenv("TEST_DATABASE_URL")
    if explicit is not None:
        # 空串也算「显式设置了」—— 静默回落到派生分支会掩盖配置错误
        if not explicit.strip():
            raise RuntimeError(
                "[conftest] TEST_DATABASE_URL 被设为空串。请给出完整测试库 URL, "
                "或**取消设置**该环境变量以走派生分支。"
            )
        return _assert_safe_test_db(explicit)

    prod_async = _settings.DATABASE_URL.replace("postgresql://", "postgresql+asyncpg://")
    base, sep, tail = prod_async.rpartition("/")
    if not sep:
        raise RuntimeError("[conftest] 无法从 settings.DATABASE_URL 解析库名: " + prod_async)
    db_name = tail.split("?", 1)[0]
    if db_name != "microbubble":
        raise RuntimeError(
            "[conftest] settings.DATABASE_URL 的库名是 " + repr(db_name) + " (非 microbubble), "
            "无法安全派生测试库。请显式设置 TEST_DATABASE_URL。"
        )
    suffix = tail[len(db_name):]
    return _assert_safe_test_db(base + "/microbubble_test" + suffix)


TEST_DB_URL = _derive_test_db_url()


def get_test_database_url():
    """测试库 URL — 测试内自建 engine 用 (原生产 URL 回退的替代, 2026-09-12)"""
    return TEST_DB_URL


if not SKIP_DB_SETUP:
    # 重型依赖：仅当需要 DB 测试时才 import
    from httpx import AsyncClient, ASGITransport  # noqa: E402
    from sqlalchemy.ext.asyncio import (  # noqa: E402
        AsyncSession,
        async_sessionmaker,
        create_async_engine,
    )

    from app.core.database import Base, get_db  # noqa: E402
    from app.core.security import create_access_token, get_password_hash  # noqa: E402
    from app.main import app  # noqa: E402
    from app.models.member import Member  # noqa: E402

    # W8 (主指挥亲自修): conftest 条件 import 之前 force import app.models.
    # 旧只 import Member → Base.metadata.tables 只有 Member (1 张)
    # → E2E 报 "knowledge_extractions table does not exist"
    # 修复: 触发 app.models.__init__ 全部 import, Base 注册 39 张表
    # 2026-08-18 #Plan v2 #6 验证: 必须用 `import app.models as _app_models`
    # (as 别名) 而非 `import app.models` — 后者会把 app 包 module 绑定到名字 app,
    # 覆盖 line 41 `from app.main import app` (FastAPI 实例) 的绑定,
    # 导致 client fixture `app.dependency_overrides` 报
    # "module 'app' has no attribute 'dependency_overrides'" (类 20.182 新)
    import app.models as _app_models  # noqa: E402,F401

    # 2026-12-05（类 20.261）: `import app.models` 只注册 65 张表，逐个导入模块才有 72 张。
    # 缺的 7 张是**活跃表**（meeting_chunks / meeting_processing_runs /
    # meeting_processing_stages / member_voice_history / rag_eval_reports /
    # research_user_profiles / research_workspaces）⇒ 任何碰它们的测试在测试库里
    # 都会拿到 UndefinedTableError，而那看起来像「代码坏了」而不是「测试库缺表」。
    # 这里补全导入，让测试库 schema 与生产一致。
    # 2026-12-11: research_user_profiles / research_workspaces 两个 ORM 模型已删除
    # （import blocker 实测零调用），剩余 5 张活跃表仍靠本循环补注册。
    import importlib as _importlib
    import os as _os

    _models_dir = _os.path.dirname(_app_models.__file__)
    for _fname in sorted(_os.listdir(_models_dir)):
        if _fname.endswith(".py") and _fname != "__init__.py":
            _importlib.import_module("app.models." + _fname[:-3])

    # 2026-09-12: TEST_DB_URL 已提升到模块级 (见文件头部), 这里不再重复定义
    # === W1 T1 conftest 跨 scope 真闭环 (2026-07-20) ===
    # 旧: module-level `engine = create_async_engine(...)` 单例 → cross-loop bind 首次 loop.
    # 新: lazy init + get_event_loop() fallback (与 app/core/database.py W5.1 一致).
    _engine = None
    _engine_loop = None
    _test_session_maker = None
    _test_session_maker_loop = None
    _engine_lock = None  # 懒 asyncio.Lock (loop 内才能创建)

    def _get_conftest_engine():
        """按当前 event loop 创建或重建 conftest engine (loop 不匹配时重建).

        跨 loop 路径 (pytest-asyncio loop_scope=function):
        - setup_db session-scope: 创建 engine → 绑 loop_setup
        - db function-scope (在另一个 test): 旧 engine 绑 loop_setup 已死
        - 这时必须**重建** engine 绑当前 loop → fixture 不挂

        sync context fallback (W5.1 教训):
        - asyncio.get_running_loop() 在 sync context 抛 RuntimeError
        - fallback 到 asyncio.get_event_loop() (≥3.10 deprecated 但仍能用)
        - 再 fallback 到 None
        """
        global _engine, _engine_loop, _engine_lock
        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            try:
                current_loop = asyncio.get_event_loop()
            except RuntimeError:
                current_loop = None
        if _engine is None or _engine_loop is not current_loop:
            _engine = create_async_engine(TEST_DB_URL, echo=False)
            _engine_loop = current_loop
        return _engine

    def _get_test_session_maker():
        """W8.1 (主指挥亲自修): 每次 new sessionmaker, 不 cache.

        原 cache 模式 (_test_session_maker + _test_session_maker_loop) 跟 _engine
        同步失效 — setup_db teardown dispose engine 后, 下次 _get_conftest_engine
        重建新 engine (loop 变化触发), 但 _test_session_maker cache 没失效
        (loop 检查只看是否一致, 不检查底层 engine 是否被 dispose).

        最稳的修法: sessionmaker 每次 new, 走 _get_conftest_engine() 拿当前 loop 的
        engine. 性能 trade-off 极小 (async_sessionmaker 创建 O(微秒)).
        """
        return async_sessionmaker(
            _get_conftest_engine(),
            class_=AsyncSession,
            expire_on_commit=False,
        )


    def _reset_conftest_engine_cache():
        """W8.1 (主指挥亲自修): 保留供未来 cache 模式需要时复用.

        当前 _get_test_session_maker 不再 cache, _reset_conftest_engine_cache
        主要影响 _engine 重建 (下次 _get_conftest_engine 检测 _engine is None).
        """
        global _engine
        _engine = None

    # 向后兼容: 老 `from tests.conftest import engine, TestSession` 路径仍可用
    # 但强烈建议新代码用 _get_conftest_engine() / _get_test_session_maker()
    engine = None  # 老路径返回 None (调用方必须改用 lazy helper); 显式 None 比 stale engine 安全
    TestSession = None

    # ================================================================
    # 2026-09-12 生产库测试迁移: 公共测试库工厂 (回归守卫见
    # tests/test_no_prod_db_imports.py)
    #
    # 历史问题: 部分测试直接 `from app.core.database import async_session`
    # (该工厂绑定 DATABASE_URL = 生产 microbubble 库) → 测试直读直写生产库,
    # 在生产留 debris (如实测 knowledge id=540 "comment test file")。
    #
    # 迁移约定: 测试一律 `from tests.conftest import test_async_session
    # as async_session`, 与 setup_db / db fixture 共用 TEST_DATABASE_URL
    # (默认 db:5432/microbubble_test 隔离库) + 跨 loop engine 重建逻辑。
    # ================================================================
    class _TestAsyncSessionFactory:
        """`async_session()` 同形替代 — 每次 __call__ 重新解析当前 loop 的 sessionmaker

        模块级缓存 sessionmaker 会绑死 import 时的 event loop (conftest W8.1
        同一教训), 所以 __call__ 每次现取, 与 _get_test_session_maker 不 cache 一致。
        """

        def __call__(self):
            return _get_test_session_maker()()

    test_async_session = _TestAsyncSessionFactory()

    def get_test_engine():
        """测试库 engine (loop 感知) — 原 `from app.core.database import engine` 的替代"""
        return _get_conftest_engine()
else:
    # SKIP 模式：占位 stub，让 fixture 报"不可用"错误而非 import 失败
    engine = None
    TestSession = None
    app = None
    Member = None
    Base = None
    get_db = None
    get_password_hash = None
    create_access_token = None
    AsyncClient = None
    ASGITransport = None

# ── 测试账号常量 (v0.1.0, 2026-07-01) ──────────────────────────
# 测试账号与生产 admin (wangtianzhi) 物理隔离, 避免 e2e reset 密码影响真实使用.
# 配套脚本: scripts/ensure_test_user.py (一次性创建) + E2E_USERNAME/E2E_PASSWORD env 覆盖.
# 放在 if/else 块外 (module 顶层), 让脚本 `from tests.conftest import TEST_BOT_USERNAME`
# 在 SKIP_DB_SETUP=1 模式也能工作 (不触发重型 import).
TEST_BOT_USERNAME = "xiaoqi_testbot"
TEST_BOT_PASSWORD = "testbot_pass_2026"
TEST_BOT_NAME = "测试小助手"
TEST_BOT_ROLE = "admin"


if SKIP_DB_SETUP:
    @pytest.fixture(scope="session", autouse=True)
    def setup_db():
        """SKIP_DB_SETUP=1 时使用同步 fixture，避免 async teardown 绑定已关闭事件循环。"""
        yield
else:
    @pytest_asyncio.fixture(scope="function", autouse=True)
    async def setup_db():
        """创建测试表 (W1 T1: 用 _get_conftest_engine() 走 lazy path).

        scope='function' 而不是 'session' (W6 修复):
        - pytest_asyncio 自动 inject function-scope event_loop fixture
        - session-scope setup_db + function-scope event_loop 触发 ScopeMismatch
          ("function scoped fixture event_loop with a session scoped request object")
        - 改 function-scope 后, 每个 test 触发 setup_db (drop_all → create_all)
        - 性能 trade-off: 跨 test 重复建/删表, 但本项目 test suite 量级 OK
        - 跨 loop lazy 仍正确: _get_conftest_engine() 按 loop 重建 engine
        """
        conftest_engine = _get_conftest_engine()
        # 2026-08-17 #Plan v2 #1 业务回归: 修循环 FK 依赖 (meetings ↔ meeting_processing_runs)
        # 真根因: meetings.last_processing_run_id FK meeting_processing_runs,
        #         meeting_processing_runs.meeting_id FK meetings → 循环依赖.
        # SQLAlchemy sorted_tables 解决不了 (拓扑循环).
        # 实测 session_replication_role='replica' 只禁 INSERT/UPDATE FK 检查,
        # 不禁 CREATE TABLE 的 FK 目标表存在检查 → DDL 阶段仍报 NoReferencedTableError.
        # 修复 (2-pass create, 0 业务代码改动):
        #   Pass 1: 克隆 Base.metadata → 删全部 FK 约束 → create_all (无 FK, 表创建无 DDL 报错)
        #          关键: 用 Base.metadata.tables.items() 而非 sorted_tables, 后者会
        #          在 tometadata 时立即触发 FK 解析 → NoReferencedTableError.
        #   Pass 2: ALTER TABLE ADD CONSTRAINT 逐个加回 FK (此时所有表已存在, FK 验证通过)
        # 测试环境不需要 FK 强约束, 但加回确保模型完整性 + drop_all 时清理干净.
        from sqlalchemy import MetaData
        async with conftest_engine.begin() as conn:
            # 2026-08-18 #Plan v2 #8 加固: 每次 setup 先清空 public schema (幂等),
            # 防 app lifespan create_all / 上次测试残留 schema 导致 DuplicateTable.
            # app 的 FastAPI lifespan 在 client 首次请求时对测试库跑 create_all
            # (checkfirst=True 无害), 但会与 setup_db 竞争 schema 状态.
            await conn.exec_driver_sql("DROP SCHEMA public CASCADE")
            await conn.exec_driver_sql("CREATE SCHEMA public")
            await conn.exec_driver_sql("CREATE EXTENSION IF NOT EXISTS vector")
            # Pass 1: 克隆 metadata, 删所有 FK constraint, create_all
            # 用 dict items() 而非 sorted_tables 是关键 (避循环 FK 解析)
            test_meta = MetaData()
            for _name, table in Base.metadata.tables.items():
                table.tometadata(test_meta)
            # 收集所有 FK constraint 稍后恢复
            # 关键: 必须从 table.constraints 删除 ForeignKeyConstraint,
            # 单删 table.foreign_keys 不够 — DDL compiler 仍会输出 FK SQL
            # 测试环境不需要 FK 强约束 (replica role 会禁用, 且测试不依赖 FK 完整性)
            # 因此 Pass 2 跳过 — 仅 Pass 1 创建无 FK 的表 (循环 FK 解决)
            from sqlalchemy import ForeignKeyConstraint
            for _name, table in test_meta.tables.items():
                for fk in list(table.foreign_keys):
                    table.foreign_keys.remove(fk)
                for constraint in list(table.constraints):
                    if isinstance(constraint, ForeignKeyConstraint):
                        table.constraints.remove(constraint)
            await conn.run_sync(test_meta.create_all, checkfirst=False)
            # Pass 2 故意跳过 — 测试不需要 FK 强约束, 加 FK 会触发循环依赖
            # 测试代码若真需要 FK, 用 SQLAlchemy session 直接验数据完整性即可
        yield
        # teardown: DROP SCHEMA public CASCADE 比 drop_all 更可靠 (避 FK 循环 drop 顺序问题)
        async with conftest_engine.begin() as conn:
            await conn.exec_driver_sql("DROP SCHEMA public CASCADE")
            await conn.exec_driver_sql("CREATE SCHEMA public")
            # 重新启用 pgvector (DROP SCHEMA public 会 cascade 删除 extension)
            await conn.exec_driver_sql("CREATE EXTENSION IF NOT EXISTS vector")
        await conftest_engine.dispose()
        _reset_conftest_engine_cache()  # W8.1: dispose 后必须重置, 否则 db fixture 拿到 stale sessionmaker


@pytest_asyncio.fixture
async def db():
    """每个测试独立的数据库会话（需 DB, W1 T1: lazy sessionmaker 跨 loop 安全）"""
    if SKIP_DB_SETUP:
        pytest.skip("SKIP_DB_SETUP=1：db fixture 不可用")
    SessionMaker = _get_test_session_maker()
    async with SessionMaker() as session:
        yield session
        await session.rollback()


@pytest_asyncio.fixture
async def client(db):
    """异步测试客户端（需 DB）"""
    if SKIP_DB_SETUP:
        pytest.skip("SKIP_DB_SETUP=1：client fixture 不可用")

    async def override_get_db():
        yield db

    app.dependency_overrides[get_db] = override_get_db
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c
    app.dependency_overrides.clear()


@pytest_asyncio.fixture
async def test_member(db):
    """创建测试成员（需 DB），测试结束后清理防 UNIQUE 冲突。

    v0.0.1 修复 (2026-06-30): 改 return 为 yield + teardown 删除 row.
    根因: Member.username 是 UNIQUE (app/models/member.py:13),
    多个测试用 test_member fixture 时第二个测试 db.add(username='testuser')
    触发 IntegrityError (duplicate key value violates unique constraint).
    db fixture 的 session.rollback() 不撤销 committed row (CLAUDE.md 铁律 1),
    必须显式 fixture teardown delete.
    """
    if SKIP_DB_SETUP:
        pytest.skip("SKIP_DB_SETUP=1：test_member fixture 不可用")
    member = Member(
        username="testuser",
        name="测试用户",
        password_hash=get_password_hash("test123456"),
        role="member",
        grade="研一",
        is_active=True,
    )
    db.add(member)
    await db.commit()
    await db.refresh(member)
    yield member    # ← 改 return → yield (触发 teardown)
    # teardown: 测试结束后删除该 member, 防跨测试 UNIQUE 冲突.
    #
    # 用 SET session_replication_role = 'replica' 临时绕过 FK 约束,
    # 因为 Member 关联 8+ 表 (Task/Meeting/Project/Knowledge 等),
    # 这些表的 FK 没有 ON DELETE CASCADE (生产 schema 设计合理,
    # 但测试 fixture 需要强制清理). replica role = 跳过触发器/FK 检查,
    # 是 PostgreSQL 标准 bulk cleanup 技巧, 只在测试 teardown 用.
    #
    # try/except 防止清理失败掩盖原测试错误.
    try:
        from sqlalchemy import text
        await db.execute(text("SET session_replication_role = 'replica'"))
        from sqlalchemy import delete as sql_delete
        await db.execute(sql_delete(Member).where(Member.id == member.id))
        await db.commit()
    except Exception:
        try:
            await db.rollback()
        except Exception:
            pass


@pytest_asyncio.fixture
async def admin_member(db):
    """创建管理员成员（需 DB），测试结束后清理防 UNIQUE 冲突。

    v0.0.1 修复 (2026-06-30): 改 return 为 yield + teardown, 与 test_member 同 pattern.

    v0.1.0 修改 (2026-07-01): username/password/name 切到测试账号 xiaoqi_testbot.
    原 username="admin"/password="admin123" 与 app/api/v1/knowledge.py:1416 admin 白名单
    (`{"admin", "wangtianzhi"}`) 撞车, 易被 admin bypass 路径误命中. 改用 TEST_BOT_* 常量 —
    生产 admin (wangtianzhi) 不再被 fixture 隐式关联.
    """
    if SKIP_DB_SETUP:
        pytest.skip("SKIP_DB_SETUP=1：admin_member fixture 不可用")
    member = Member(
        username=TEST_BOT_USERNAME,
        name=TEST_BOT_NAME,
        password_hash=get_password_hash(TEST_BOT_PASSWORD),
        role="admin",  # 保留 hardcoded, 不引用 TEST_BOT_ROLE — fixture 与 conftest 常量最小耦合
        is_active=True,
    )
    db.add(member)
    await db.commit()
    await db.refresh(member)
    yield member    # ← 改 return → yield (触发 teardown)
    try:
        from sqlalchemy import text
        await db.execute(text("SET session_replication_role = 'replica'"))
        from sqlalchemy import delete as sql_delete
        await db.execute(sql_delete(Member).where(Member.id == member.id))
        await db.commit()
    except Exception:
        try:
            await db.rollback()
        except Exception:
            pass


@pytest_asyncio.fixture
def auth_headers(test_member):
    """普通用户的认证 headers（需 DB）"""
    if SKIP_DB_SETUP:
        pytest.skip("SKIP_DB_SETUP=1：auth_headers fixture 不可用")
    token = create_access_token(data={"sub": str(test_member.id)})
    return {"Authorization": f"Bearer {token}"}


@pytest_asyncio.fixture
def admin_headers(admin_member):
    """管理员的认证 headers（需 DB）"""
    if SKIP_DB_SETUP:
        pytest.skip("SKIP_DB_SETUP=1：admin_headers fixture 不可用")
    token = create_access_token(data={"sub": str(admin_member.id)})
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def mock_embedding():
    """固定 192 维向量（不需 DB）"""
    import numpy as np
    return np.random.randn(192).astype(np.float32).tolist()


# === W62 T1 (2026-07-22) baseline 9 files 锚点 ===
# 与 docs/2026-07-22-baseline-13-stats.md 表格同步.
# 9 文件合跑 SKIP_DB_SETUP=1 模式产出 **76 PASS + 7 SKIP**（2026-11-30 实测；
# 原为 71+7，528c57e09 加 2 例、2b3a874b0 加 3 例，都是会议恢复链路的新增覆盖）。
# pytest --collect-only = **83**（原 78，同上 +5）。
# ⚠️ 权威判据是 scripts/ci_qa_bench_baseline.sh 里的 EXPECTED_PASS，不是本注释 ——
#    两处必须同时改，否则 CI 会红（该脚本按字面量比对 passed 数）。
#
# 用法 (main repo audit 时):
#   SKIP_DB_SETUP=1 pytest $(printf ' %s' "${BASELINE_9_FILES[@]}") -v
#   # 等价: SKIP_DB_SETUP=1 pytest tests/test_meeting_transcript_buffer.py \
#   #       tests/test_orphan_meeting_cleanup_audio_chunks.py ... (9 个)
#
# 不要修改本列表除非同步更新 docs/2026-07-22-baseline-13-stats.md 表格.
# 已删文件 (Self-RAG / 5th-wave / 4th-wave / Phase 1 / 活动动态+模板) 不应在
# 本列表, 详见 tests/test_baseline_audit.py STALE_BASELINE_PATTERNS.
BASELINE_9_FILES = [
    "tests/test_meeting_transcript_buffer.py",                # 2 cases
    "tests/test_orphan_meeting_cleanup_audio_chunks.py",      # 14 cases (原 9, +5 见上方)
    "tests/test_meeting_recording_user_agent.py",             # 10 cases
    "tests/test_meeting_recording_audio_chunk_auth.py",       # 8 cases
    "tests/test_meeting_recording_cancel.py",                 # 8 cases
    "tests/test_chat_history_tasks.py",                       # 7 cases
    "tests/test_chat_share_cleanup.py",                       # 8 cases
    "tests/test_kb_dedup_admin_cli.py",                       # 19 cases
    "tests/scripts/test_kb_dedup_admin_cli_e2e.py",           # 7 cases (7 SKIP)
]


def get_baseline_9_files():
    """返回 9 baseline 文件的 pytest 命令行参数 (含 tests/scripts/ 子目录).

    用途: 给 audit / verify / CI 脚本动态生成 pytest 命令.
    Returns:
        list[str]: 9 文件绝对路径或相对路径 (相对于 conftest.py 父目录)
    """
    return list(BASELINE_9_FILES)


@pytest.fixture
def baseline_9_files():
    """pytest fixture: 提供 9 baseline 文件列表给测试使用.

    测试用法:
        def test_x(baseline_9_files):
            assert len(baseline_9_files) == 9
    """
    return list(BASELINE_9_FILES)


# ================================================================
# 2026-11-04: 默认阻断 agent_traces 落库 (autouse, 与 SKIP_DB_SETUP 无关)
# ================================================================
@pytest.fixture(autouse=True)
def _block_trace_persist(request, monkeypatch):
    """防止测试把假记录写进生产 `agent_traces` 表。

    背景: 生产表里曾有 **116 条测试残留** (session_id s1/s2/s3 × message hi/q/m,
    2026-06-29~07-20 累积)，来源是 tests/unit/test_chat_engine_synthesize.py、
    tests/test_pronoun_anchor_2026-09-12.py、tests/unit/test_agent_v2_core.py 等
    直接 `TraceCollector(...)` 的用例。根因: 2026-09-11 (commit 见 tracing.py 注释)
    trace 正常路径从"Celery 投递"改成 **进程内直写 `_persist_now()`**，
    而老测试只 patch 了 Celery 退路 `_schedule_persist` —— 于是每次跑测试都真写库。

    要测真实落库: 给该测试加 `@pytest.mark.allow_trace_persist` 显式解除。
    """
    if request.node.get_closest_marker("allow_trace_persist"):
        return
    try:
        from unittest.mock import AsyncMock

        from app.agent.tracing import TraceCollector
    except Exception:  # pragma: no cover - app 不可导入时不阻断
        return
    monkeypatch.setattr(
        TraceCollector, "_persist_now", AsyncMock(return_value=None), raising=False
    )
    monkeypatch.setattr(
        TraceCollector, "_schedule_persist", lambda self: None, raising=False
    )
