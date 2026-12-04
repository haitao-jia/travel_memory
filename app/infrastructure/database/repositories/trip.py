"""app/infrastructure/database/repositories/trip.py —— trips 表的仓库层

== 这一层干什么 ==

只管一件事：**把 trips 表的数据存进去、取出来**。
它不判断业务对错（"预算够不够""日期反了没有"属于 service 的事），
也不 commit（提交由请求末尾统一做，见下面「为什么不 commit」）。

== 为什么返回 dict 而不是 ORM 对象（方案 B）==

    上层拿到的是普通字典：
        {"id": 1, "destination": "成都", "pace": "relaxed", ...}

而不是 Trip 对象：
        <Trip id=1 destination='成都'>

好处三条：
    ① services 层、前端层都不用 import SQLAlchemy，不依赖数据库框架
    ② 测试可以塞一个假字典进去，不必连数据库
    ③ 字典能直接 json.dumps，不用关心 Decimal / date 怎么序列化
代价是每次查询结束要多做一次"摊平"（就是下面的 _to_dict）。

== 为什么不 commit ==

请求的生命周期是这样的（看 api/deps.py 和 session.py）：

    endpoint 调用 repository.create_trip(...)   ← 这里只 add + flush，不 commit
    endpoint 返回
    get_session 内部才 commit                    ← 整个请求只有这一次提交

如果 repository 自己 commit，一次请求写 trips + day_plans + spots 三张表时，
就会变成三个独立事务：第二张表失败时第一张已经落库，数据半截、没法补救。
所以这里只 `session.add()`（挂进会话）和 `await session.flush()`（先发 INSERT
拿到自增 id，但事务还开着）。

== 所有方法第一个参数都是 session ==

不让这个模块自己去找 session，而是由调用方传进来。
这样 service 可以把"建旅行 + 写日程"放在同一个 session 里，天然同事务。

== 字段名和 types.py 对齐 ==

返回字典的键名和 core/types.py 里 TripDict 的字段一一对应，
上层不用维护第二套命名。
"""

from __future__ import annotations

from datetime import date
from typing import Any, cast

from sqlalchemy import delete, func, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import noload

from app.infrastructure.database.models import Trip

# ══════════════════════════════════════════════════════════════════
# 查询选项：只取 trips 自己的列，不加载两张子表
# ══════════════════════════════════════════════════════════════════
# models.py 里给 day_plans / entries 设了 lazy="selectin"，
# 意思是"加载 Trip 时顺手把子表也查回来"。这个默认对 service 层有用，
# 但对本文件没用：这里只返回 trips 的标量字段，子表一条都不用。
#
# 不关掉的话，每调一次 get_trip / list_trips 都会多跑两条 SQL（还带 JOIN），
# 查 20 条列表就白捞 20 趟日程和日记。
#
# noload = "这个关系我不要，别去查"。注意它和"查到空列表"看起来一样，
# 区别是它一次 SQL 都不发。所以本文件里绝不能去访问 trip.day_plans。
_TRIP_ONLY = [noload(Trip.day_plans), noload(Trip.entries)]


# ══════════════════════════════════════════════════════════════════
# 内部工具：ORM 对象 → 普通字典
# ══════════════════════════════════════════════════════════════════
def _to_dict(trip: Trip) -> dict[str, Any]:
    """把 Trip 对象摊平成字典，顺便把两种"不能直接进 JSON"的类型换掉。

    date     → str   : isoformat() 得到 "2026-05-01" 这种标准写法
    datetime → str   : isoformat() 得到 "2026-05-01T10:00:00"
    """
    return {
        "id": trip.id,
        # 归属：上层用它判断"这条是不是你的"。返回里带着，就不必再查一次 users
        "user_id": trip.user_id,
        "destination": trip.destination,
        # 两个日期列：库里是 date，转成 "2026-05-01"
        "start_date": trip.start_date.isoformat() if trip.start_date else "",
        "end_date": trip.end_date.isoformat() if trip.end_date else "",
        "pace": trip.pace,
        # JSON 列读出来是普通 list，这里再复制一份，避免上层改动影响会话里的对象
        "styles": list(trip.styles or []),
        "special_requirements": trip.special_requirements,
        # weather 整块存的是 dict；老行（加列之前生成的）是 NULL，统一兜成空 dict
        "weather": dict(trip.weather or {}),
        # 确认时间（空串 = 草稿）。不在这里摊出来，接口就永远读回 None，
        # 前端没法判断该不该把"删/加景点"按钮冻结起来。
        "confirmed_at": trip.confirmed_at.isoformat() if trip.confirmed_at else "",
        # created_at 由数据库 server_default 填。刚 flush 完可能还没取回来，所以判空
        "created_at": trip.created_at.isoformat() if trip.created_at else "",
    }


def _as_date(value: Any) -> date:
    """把入参里的日期统一成 date 对象。

    上层可能传 "2026-05-01"（字符串，来自用户输入 / LLM 抽取），
    也可能传 date 对象（来自别的代码）。两种都接受，避免调用方自己转。
    """
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value))


# ══════════════════════════════════════════════════════════════════
# 1. 新建
# ══════════════════════════════════════════════════════════════════
async def create_trip(session: AsyncSession, data: dict[str, Any]) -> dict[str, Any]:
    """新建一趟旅行，只写 trips 表。

    data 里必给的键：user_id（谁的行程）、start_date、end_date
    data 里可选（没给就用默认值）：destination / pace / styles /
        special_requirements / weather

    user_id 为什么必给：没有它这一行就"无主"，接口上也没法判断该不该让调用者看见。
    所以不设默认值 —— 漏传时前端会直接报错，比悄悄写进别人的档案里安全。

    companions 列还在表里（删列要迁移、还会丢历史行程的旧值），但规划链路已经不用它了：
    这里恒写空数组，读出来也不再往外抛。

    返回：转换好的字典（含刚生成的 id）。
    注意：这里不 commit。请求结束时由 get_session 统一提交，
         在此之前这条数据在数据库里还不可见（同一事务内可见）。
    """
    trip = Trip(
        user_id=data["user_id"],
        destination=data.get("destination", ""),
        start_date=_as_date(data["start_date"]),
        end_date=_as_date(data["end_date"]),
        pace=data.get("pace", "normal"),
        styles=data.get("styles", []),
        # 已废弃字段：规划链路不再读取，但列还在（删列会丢历史数据）。
        # 一律写空，避免新行程再往里塞没人读的值。
        companions=[],
        special_requirements=data.get("special_requirements", ""),
        # 生成时现场查到的天气预报随行程一起存下来；没给就存空 dict
        weather=data.get("weather") or {},
    )
    session.add(trip)
    # flush = 立刻把 INSERT 发给数据库，但不提交。
    # 目的只有一个：让自增主键填进 trip.id，后面写 day_plans 要用这个 id。
    await session.flush()
    # flush 之后 server_default 填的 created_at 不一定已经回到对象里，
    # 重新取一次这一列才保证字典里这一项有值。refresh 只查这一列，开销很小。
    await session.refresh(trip, ["created_at"])
    return _to_dict(trip)


# ══════════════════════════════════════════════════════════════════
# 2. 按主键查
# ══════════════════════════════════════════════════════════════════
async def get_trip(
    session: AsyncSession, trip_id: int, user_id: int
) -> dict[str, Any] | None:
    """按 id 查一趟旅行，且它必须是 user_id 这个人的。查不到返回 None。

    为什么把 user_id 写进 WHERE 而不是"查到之后再比一下"：
        WHERE 里查不到，等于"这个人名下没有这个 id"，上层直接 404；
        先查再比容易写成"比了但忘了返回"，把别人的行程漏出去。
        过滤放在 SQL 里，只有一种结果，不容易写错。

    找不到要区分两种情况吗（不存在 / 存在但不是你的）：不区分，对调用者一律 None。
        对外表现都是 404 —— 不该让人通过 404 和 403 的差别去试探"这个 id 存不存在"。
    """
    stmt = (
        select(Trip)
        .where(Trip.id == trip_id, Trip.user_id == user_id)
        .options(*_TRIP_ONLY)
    )
    trip = (await session.execute(stmt)).scalar()
    return _to_dict(trip) if trip else None


# ══════════════════════════════════════════════════════════════════
# 3. 分页列表
# ══════════════════════════════════════════════════════════════════
async def list_trips(
    session: AsyncSession, user_id: int, limit: int = 20, offset: int = 0
) -> list[dict[str, Any]]:
    """列出 user_id 这个人的旅行，按创建时间倒序（最近的在前）。

    limit / offset 做了夹取：limit 限制在 1–100，防止有人传 100000 把库拖死；
    offset 不能为负。夹取属于"防呆"，不是业务规则，放这一层没问题。
    """
    limit = max(1, min(limit, 100))
    offset = max(0, offset)
    stmt = (
        select(Trip)
        .where(Trip.user_id == user_id)
        .options(*_TRIP_ONLY)
        # created_at 相同的记录按 id 兜底排序，保证分页结果稳定（不会查两次顺序不同）
        .order_by(Trip.created_at.desc(), Trip.id.desc())
        .limit(limit)
        .offset(offset)
    )
    rows = (await session.execute(stmt)).scalars().all()
    return [_to_dict(t) for t in rows]


# ══════════════════════════════════════════════════════════════════
# 4. 按主键删
# ══════════════════════════════════════════════════════════════════
async def delete_trip(session: AsyncSession, trip_id: int, user_id: int) -> bool:
    """删一趟属于 user_id 的旅行。删到了返回 True，本来就没有（或不是他的）返回 False。

    这里用 SQL 层的 DELETE 而不是 session.delete(对象)，两个原因：
      ① 不需要先把整行查出来，一条语句就够
      ② 子表（day_plans / spots / diary_entries…）由数据库的外键
         ON DELETE CASCADE 负责清理，不必在 Python 里逐个删
    第③个（这次加的）：user_id 直接写在 WHERE 里，"不是你的 id"在这里就删不到，
    不需要先在 Python 里判断一遍，少一个写错的机会。
    """
    result = await session.execute(
        delete(Trip).where(Trip.id == trip_id, Trip.user_id == user_id)
    )
    # rowcount = 这一句实际影响了几行。0 说明这个 id 本来就不存在
    #
    # 为什么要 cast：SQLAlchemy 把 execute() 的返回类型统一标成 Result，
    # 而 DELETE 实际给的是 CursorResult（多一层 rowcount）。类型说明书没写这个
    # 细节，mypy 就说"无法证明它有 rowcount"。cast 等于拍胸脯："我确认它是
    # CursorResult，按这个算"——运行时行为一点不变，只是让类型检查放行。
    return bool(cast(CursorResult[Any], result).rowcount)


# ══════════════════════════════════════════════════════════════════
# 5. 确认：草稿 → 定稿
# ══════════════════════════════════════════════════════════════════
async def confirm_trip(
    session: AsyncSession, trip_id: int, user_id: int
) -> dict[str, Any] | None:
    """把一趟属于 user_id 的行程标记成"已确认"，返回更新后的字典；查不到返回 None。

    幂等：已经确认过就原样返回，不刷新确认时间 —— 用户多点一次，不该变成"刚刚确认"。

    时间为什么交给数据库的 func.now() 而不是 Python 的 datetime.now()：
      ① created_at 也是 server_default 生成的，两边口径一致（都是数据库本地时间）；
      ② 免掉"带时区的 aware datetime 塞进无时区 DATETIME 列"的隐式丢时区。
    """
    trip = (
        await session.execute(
            select(Trip)
            .where(Trip.id == trip_id, Trip.user_id == user_id)
            .options(*_TRIP_ONLY)
        )
    ).scalar()
    if trip is None:
        return None
    if trip.confirmed_at is None:
        # WHERE 里再判一次 confirmed_at IS NULL：并发两次确认时只有一条能写进去；
        # user_id 也再判一次：这只是同一条 UPDATE，顺手把"不是你的"一起挡在 SQL 层
        await session.execute(
            update(Trip)
            .where(
                Trip.id == trip_id,
                Trip.user_id == user_id,
                Trip.confirmed_at.is_(None),
            )
            .values(confirmed_at=func.now())
        )
        # UPDATE 之后会话里那个对象还是旧值，刷这一列才拿得到数据库写进去的时间
        await session.refresh(trip, ["confirmed_at"])
    return _to_dict(trip)
