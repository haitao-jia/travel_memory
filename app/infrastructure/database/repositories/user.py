"""app/infrastructure/database/repositories/user.py —— users 表的仓库层

== 这个文件干什么 ==

找人与改人：按 id 找、按名字找（ORM 版给登录验密码用）、列出所有人、
按名字找或建、设/改密码、改昵称头像、取默认用户「我」（种子脚本兜底用）。

== 为什么不 commit ==

和别的仓库一样：只 add + flush，提交交给请求末尾的 get_session，
这样"建用户"和"建他的第一条行程"能落在同一个事务里。
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.database.models import User

# 存量数据（加多用户之前的行程/游迹）都归这个用户。
# 名字取「我」而不是 "default"：前端要直接显示，中文看起来像个人。
DEFAULT_USER_NAME = "我"


def _to_dict(user: User) -> dict[str, Any]:
    # has_password 只给前端看"这个档要不要密码"，哈希本身永远不出仓库层；
    # password_changed_at 是给 deps 验登录态用的（旧 cookie 作废），也不出仓库层
    return {
        "id": user.id,
        "name": user.name,
        "nickname": user.nickname,
        "avatar_key": user.avatar_key,
        "has_password": bool(user.password_hash),
        "password_changed_at": user.password_changed_at,
        "created_at": user.created_at.isoformat() if user.created_at else "",
    }


async def get_user(session: AsyncSession, user_id: int) -> dict[str, Any] | None:
    """按 id 找一个人。找不到返回 None（不抛异常，判断留给上层）。"""
    user = await session.get(User, user_id)
    return _to_dict(user) if user else None


async def get_user_orm(session: AsyncSession, name: str) -> User | None:
    """按名字找一个人，返回 ORM 对象（不是 dict）。

    为什么单独给一个 ORM 版：登录要拿 password_hash 验证，而 _to_dict 刻意不吐哈希。
    名字先 trim，理由同 get_or_create_by_name（"张三 " 和 "张三" 不该是两个人）。
    """
    return (await session.execute(
        select(User).where(User.name == name.strip())
    )).scalar()


async def set_password(
    session: AsyncSession, user: User, password_hash: str, changed_at: int | None = None
) -> None:
    """给一个档案设（或改）密码。user 是 get_user_orm 拿到的 ORM 对象。

    changed_at 只在"改密码"时传（unix 秒）：deps 会拿它和 cookie 里的"密码版本"比对，
    对不上的登录态一律作废。首次设置密码不传 —— 那时本来就没有旧登录态可作废。
    """
    user.password_hash = password_hash
    if changed_at is not None:
        user.password_changed_at = changed_at
    await session.flush()


async def set_profile(
    session: AsyncSession,
    user: User,
    nickname: str | None = None,
    avatar_key: str | None = None,
) -> None:
    """改昵称 / 头像。传 None = 这一项不动；传空串 = 清掉（昵称回到登录名显示、头像回到首字圆）。

    登录名 name 刻意不在这里改：它是认人的钥匙，改了等于换档，
    还要连带作废所有旧的 sid，收益远小于风险。
    """
    if nickname is not None:
        user.nickname = nickname.strip() or None
    if avatar_key is not None:
        user.avatar_key = avatar_key.strip() or None
    await session.flush()


async def list_users(session: AsyncSession, limit: int = 50) -> list[dict[str, Any]]:
    """列出有哪些人（按建号顺序）。前端切换身份的列表用它。"""
    limit = max(1, min(limit, 200))
    stmt = select(User).order_by(User.id).limit(limit)
    rows = (await session.execute(stmt)).scalars().all()
    return [_to_dict(u) for u in rows]


async def get_or_create_by_name(session: AsyncSession, name: str) -> dict[str, Any]:
    """按名字找一个人；没有就建一个。

    名字会先 trim：前后空格很容易被手滑带进来，导致"张三"和"张三 "变成两个人。
    """
    name = name.strip()
    row = (await session.execute(select(User).where(User.name == name))).scalar()
    if row is not None:
        return _to_dict(row)

    user = User(name=name)
    session.add(user)
    await session.flush()          # 先拿到自增 id，下面 refresh 才有东西可查
    await session.refresh(user, ["created_at"])
    return _to_dict(user)


async def get_or_create_default(session: AsyncSession) -> dict[str, Any]:
    """默认用户「我」。迁移脚本已经建好了；这里是"库被清空过"时的兜底。"""
    return await get_or_create_by_name(session, DEFAULT_USER_NAME)
