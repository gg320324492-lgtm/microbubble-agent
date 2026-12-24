"""任务可见性判据（唯一权威）。

2026-12-18 移除任务软删除后，任务行本身保留以便追溯，
是否出现在列表 / 统计中由「负责人是否在职」决定；无负责人（assignee_id IS NULL）的任务仍计入。

所有任务列表与统计查询必须复用本模块，禁止在端点或服务里各写一套过滤条件。
"""

from sqlalchemy import Select, and_, or_

from app.models.base import utcnow
from app.models.member import Member
from app.models.task import Task, TaskStatus


def active_assignee_clause():
    """负责人未停用，或任务未分配负责人。"""
    return or_(Member.id.is_(None), Member.is_active.is_(True))


def with_active_assignee(query: Select) -> Select:
    """给以 Task 为查询主体的语句接上负责人 OUTER JOIN 与在职过滤。"""
    return query.join(Member, Member.id == Task.assignee_id, isouter=True).where(
        active_assignee_clause()
    )


def overdue_clause():
    """逾期判据（与 list_tasks 的 overdue 过滤同源）。"""
    return and_(
        Task.due_date < utcnow(),
        Task.status.notin_([TaskStatus.DONE.value, TaskStatus.CANCELLED.value]),
    )
