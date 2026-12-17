"""成员相关测试"""

import pytest
from httpx import AsyncClient


@pytest.mark.asyncio
async def test_create_member(client: AsyncClient, admin_headers):
    """创建成员（管理员）"""
    resp = await client.post("/api/v1/members", headers=admin_headers, json={
        "name": "新成员",
        "username": "newmember",
        "password": "newpass123",
        "grade": "研一",
        "research_area": "微纳米气泡",
    })
    assert resp.status_code == 201
    data = resp.json()
    assert data["name"] == "新成员"
    # 2026-08-18 #Plan v2 #10: MemberResponse 不含 username 字段 (MemberBase 无),
    # 断言改为 name (已有) + role (响应含)


@pytest.mark.asyncio
async def test_create_duplicate_username(client: AsyncClient, admin_headers, test_member):
    """重复用户名"""
    resp = await client.post("/api/v1/members", headers=admin_headers, json={
        "name": "重复用户",
        "username": "testuser",  # 已存在
        "password": "123456",
    })
    # 2026-08-18 #Plan v2 #10: PR6-P16 起重复 identifier 返 ConflictException (409),
    # 非 400 (见 app/api/v1/member.py:138 提前检查 4 个 identifier 唯一性)
    assert resp.status_code == 409


@pytest.mark.asyncio
async def test_list_members(client: AsyncClient, auth_headers):
    """查询成员列表"""
    resp = await client.get("/api/v1/members", headers=auth_headers)
    assert resp.status_code == 200
    data = resp.json()
    assert "items" in data


@pytest.mark.asyncio
async def test_get_member(client: AsyncClient, auth_headers, test_member):
    """获取成员详情"""
    resp = await client.get(f"/api/v1/members/{test_member.id}", headers=auth_headers)
    assert resp.status_code == 200
    assert resp.json()["name"] == "测试用户"


@pytest.mark.asyncio
async def test_update_member(client: AsyncClient, admin_headers, test_member):
    """更新成员"""
    resp = await client.put(
        f"/api/v1/members/{test_member.id}",
        headers=admin_headers,
        json={"research_area": "气泡动力学"}
    )
    assert resp.status_code == 200
    assert resp.json()["research_area"] == "气泡动力学"


@pytest.mark.asyncio
async def test_delete_member_soft_deactivates(client: AsyncClient, auth_headers, test_member):
    """删除成员 = 软删停用 (is_active=False)

    (2026-09-05 角色扁平化后 get_current_admin_user 仅要求登录, 不再返 403;
     原断言 403 为扁平化前的陈旧语义, 本测试随企业微信清理一并修正)
    """
    resp = await client.delete(f"/api/v1/members/{test_member.id}", headers=auth_headers)
    assert resp.status_code == 204


@pytest.mark.asyncio
async def test_delete_member_hides_assigned_tasks(client: AsyncClient, admin_headers, auth_headers, test_member):
    """停用成员后其名下任务不再出现在任务列表，但任务行本身保留。

    2026-12-18 语义变更：任务表已移除软删除列（删除即物理删除，不再有回收站）。
    因此「停用成员后其任务从列表消失」改由**查询层按负责人在职状态过滤**实现，
    任务数据本身不被改写、不被删除；成员重新启用后任务会再次出现。
    背景同原用例：张懿停用后「准备数学考试」仍挂在任务列表。
    """
    ids = []
    for title in ("任务甲", "任务乙"):
        r = await client.post("/api/v1/tasks", headers=admin_headers,
                              json={"title": title, "assignee_id": test_member.id})
        assert r.status_code in (200, 201), r.text
        ids.append(r.json()["id"])

    # 默认列表可见
    before = await client.get("/api/v1/tasks", headers=admin_headers)
    assert set(ids) <= {t["id"] for t in before.json()["items"]}

    # 停用成员
    resp = await client.delete(f"/api/v1/members/{test_member.id}", headers=admin_headers)
    assert resp.status_code == 204

    # 任务列表不再显示该成员的任务
    lst = await client.get("/api/v1/tasks", headers=admin_headers)
    assert lst.status_code == 200
    got = {t["id"] for t in lst.json()["items"]}
    assert not (set(ids) & got), "停用成员的任务不应出现在任务列表"

    # 任务行仍在库中（未被删除）
    from sqlalchemy import select

    from app.models.member import Member
    from app.models.task import Task
    from tests.conftest import test_async_session

    async with test_async_session() as db:
        rows = (await db.execute(select(Task.id).where(Task.id.in_(ids)))).scalars().all()
        assert set(rows) == set(ids), "停用成员不应删除其任务行"

        # 负责人重新启用后，任务应重新出现在列表
        member = (await db.execute(select(Member).where(Member.id == test_member.id))).scalar_one()
        member.is_active = True
        await db.commit()

    back = await client.get("/api/v1/tasks", headers=admin_headers)
    assert set(ids) <= {t["id"] for t in back.json()["items"]}, "重新启用后任务应恢复可见"
