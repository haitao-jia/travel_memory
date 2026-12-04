"""app/infrastructure/database/repositories/day_plan.py —— 日程表 + 景点表的仓库层

== 这一层干什么 ==

管两张表：`day_plans`（第几天、当天备注）和 `spots`（当天去哪几个景点、顺序）。
"一天的安排" 在数据库里天然是两行以上（1 行 day_plans + N 行 spots），
所以这个文件必须一次处理两张表，这也是它比 trip.py 复杂的原因。

它同样：只存取、不判断业务、不 commit、session 作为第一个参数。

== 三个必须先想清楚的决定 ==

【决定 1】一次写两张表，怎么保证不会只写一半？

    靠"同一个事务"。步骤固定为：
        删掉这趟旅行原有的 day_plans（数据库外键会连带删 spots）
        → 插入新的 day_plans
        → 插入新的 spots
    这三步全部发生在**同一个 session、同一个事务**里，谁也没 commit。
    只要中间有任何一步失败，异常一路抛上去，get_session 兜住后整批 rollback，
    数据库里连"删掉旧日程"这个动作也会撤销 —— 要么全成，要么全不动。

    这也是为什么本文件绝不能 commit：一旦 commit 就变成"删旧=一个事务、
    写新=另一个事务"，中间崩了就真的只剩半截（旧日程没了，新日程没进）。

【决定 2】同一天已经有日程了，再写一次是覆盖还是追加？

    是**覆盖**（整批替换）。理由来自项目实际流程：
        用户不满意 → 删掉/加进一个景点 → 整份写回库
    这种场景下"追加"会产生"第 1 天有两份日程"的脏数据，
    而 uq_day_plans_trip_day(trip_id, day_number) 本来也不允许重复。

    覆盖的写法顺带获得一个好处：**幂等**。
    同一份日程写两次，结果和写一次完全一样，不会重复、不会报唯一约束冲突。

    代价是"只改第 3 天"也要整份重写。当前数据量（每天 ≤4 个景点，行程 ≤ 十几天）
    承受得起，先不引入"局部更新"这种更复杂也更容易出 bug 的写法。

【决定 3】spots.sort_order 有唯一约束，怎么保证不撞？

    约束是 uq_spots_day_order(day_plan_id, sort_order)：
    同一天里不能有两个景点都叫"第 0 个"。

    做法：**完全不听上游传的 sort_order，按数组下标重新编号**（0, 1, 2, …）。
        ① 上游（LLM 排出来的顺序）只需要保证"数组顺序对"，
           sort_order 这种编号细节不该让 LLM 操心，它算错就会让整次写库失败
        ② 重排之后同一天内天然 0..n-1 不重复，唯一约束永远不会被触发
        ③ 顺序信息不丢 —— 数组顺序就是顺序，重排只是把顺序翻译成数字

    返回给上级的字典里，sort_order 是重排后的真实值，不是入参里那个值。
"""

from __future__ import annotations

from datetime import date
from typing import Any

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import noload, selectinload

from app.infrastructure.database.models import DayPlan, Spot

# ══════════════════════════════════════════════════════════════════
# 查询选项：别自动加载"父表 Trip"
# ══════════════════════════════════════════════════════════════════
# models.py 里 DayPlan.trip / Spot.day_plan 都是 lazy="joined"，
# 意思是"查子表时顺手 LEFT JOIN 把父表也带回来"。
# 本文件查日程时，调用方本来就拿着 trip_id，父表那一行纯属重复，
# 所以这里统一关掉（noload 是"这一次不要"，不改 models.py 的默认）。
_DAY_ONLY = [noload(DayPlan.trip)]


# ══════════════════════════════════════════════════════════════════
# 内部工具：ORM 对象 → 普通字典
# ══════════════════════════════════════════════════════════════════
def _spot_to_dict(spot: Spot) -> dict[str, Any]:
    """一个景点 → 字典。键名和 core/types.py 的 SpotDict 完全对齐。"""
    return {
        # 注意：SpotDict 里没有 id，这里也不放。
        # 景点的身份对上层没用，上层只需要"这一天按顺序去哪几个地方"。
        "name": spot.name,
        "category": spot.category,
        "duration_minutes": spot.duration_minutes,
        # 金额 Decimal → float，理由同 trip.py（不能 json.dumps）
        "ticket_price": float(spot.ticket_price) if spot.ticket_price is not None else 0.0,
        # 口碑分。0 或缺失都表示"高德没给"，上层按未知处理。
        # 老行程（加这一列之前生成的）读出也是 0 —— 没有可靠来源可回填。
        "rating": float(spot.rating) if spot.rating is not None else 0.0,
        "lat": spot.lat,
        "lng": spot.lng,
        "sort_order": spot.sort_order,
        "note": spot.note,
        # 打卡时间（空串 = 还没打卡）。放在这里才对：前端只认 TripOut，
        # 不把它摊出来，页面就永远读不到库里的勾。
        "checked_at": spot.checked_at.isoformat() if spot.checked_at else "",
        # source 记录"数据来自哪个 MCP 工具"，只用于排查，**不入库**（见 models.py 注释）。
        # 从库里读出来的景点自然没有这个信息，所以固定填空字符串，
        # 只是为了形状和 SpotDict 一致，不让上层判断"这个键有时有有时没有"。
        "source": "",
    }


def _day_to_dict(day: DayPlan) -> dict[str, Any]:
    """一天 → 字典。比 types.py 的 DayPlanDict 多一个 id。

    为什么多带 id：写日记时 diary_entries.day_plan_id 要指向"具体哪一天"，
    service 拿到的必须是一个能落库的编号，字符串日期不行。
    这个键是给"写库用"的，展示时可以不显示。
    """
    return {
        "id": day.id,
        "day_number": day.day_number,
        # 库里是 date，对外统一成 "2026-05-01"
        "date": day.date.isoformat() if day.date else "",
        "note": day.note,
        # 这里能直接访问 day.spots，是因为每条查询都显式要了它（selectinload），
        # 或者在 save_days 里是刚刚赋值进去的内存列表 —— 不会触发异步懒加载
        "spots": [_spot_to_dict(s) for s in day.spots],
    }


def _as_date(value: Any) -> date:
    """字符串日期 / date 对象 都接受，统一成 date。"""
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value))


# ══════════════════════════════════════════════════════════════════
# 0. 打卡时间的"搬家"：覆盖式重写前先记下来
# ══════════════════════════════════════════════════════════════════
async def _checked_snapshot(
    session: AsyncSession, trip_id: int
) -> dict[tuple[int, str], Any]:
    """读出这趟旅行"已经打过卡的景点"，键是 (day_number, 景点名)。

    为什么需要它：save_days 是覆盖式写入 —— 删掉整批 day_plans（spots 被外键
    连带删掉）再重新 INSERT。新行的主键全是新的，打卡时间不会自己跟过来。
    用户在行程上打了卡、随后又删/加了一个景点，打卡理应还在，
    所以重写之前先把 (天号, 景点名) → 打卡时间 这张表抓出来，写新行时对回。

    为什么用景点名当键而不是 sort_order：
        顺位会重排，第 0 个可能变成第 1 个；景点名才是"这一个地方"的身份。
        同一天里万一有重名（"两座同名公园"），两条会共享同一个打卡时间 —— 无害，
        比"按序号对"把时间贴错地方要好。

    返回值里时间保持 datetime，调用方直接塞进新行的 checked_at。
    """
    stmt = (
        select(DayPlan.day_number, Spot.name, Spot.checked_at)
        .join(Spot, Spot.day_plan_id == DayPlan.id)
        .where(DayPlan.trip_id == trip_id, Spot.checked_at.is_not(None))
    )
    rows = (await session.execute(stmt)).all()
    return {(int(num), str(name)): at for num, name, at in rows}


# ══════════════════════════════════════════════════════════════════
# 1. 整批写入（覆盖式）
# ══════════════════════════════════════════════════════════════════
async def save_days(
    session: AsyncSession, trip_id: int, days: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """把一整份日程写进库，覆盖这趟旅行原来的日程。

    入参 days 的形状就是 types.py 里 DayPlanDict 的列表：
        [{"day_number": 1, "date": "2026-05-01", "note": "市内",
          "spots": [{"name": "宽窄巷子", "category": "人文", ...}, ...]},
         {"day_number": 2, ...}]

    传空列表 [] 表示"这趟旅行没有日程了"，会把原有日程清空（trips 行保留）。

    返回：写进去的日程列表（和 get_days 读出来的形状一致）。
    注意：不 commit。提交由 get_session 在请求结束时统一做。
    """
    # —— 入参防呆：这两条如果等到数据库报错，报错信息是 "Duplicate entry '1-1'" 这种
    #    看不懂的东西，不如在这里提前说清楚是哪一字段出了问题。
    seen: set[int] = set()
    for d in days:
        num = int(d["day_number"])
        if num in seen:
            raise ValueError(f"days 里 day_number={num} 出现了两次，一天只能有一条日程")
        if not d.get("date"):
            raise ValueError(f"day_number={num} 缺少 date")
        seen.add(num)

    # —— 第 0 步：先记下"哪些景点已经打过卡"。必须在删旧之前查，
    #    删完这些行就没了（spotted above：save_days 会把 spots 整批重建）。
    checked = await _checked_snapshot(session, trip_id)

    # —— 第 1 步：删掉旧日程。
    # 一条 DELETE 就够，不用逐天查出来再删：spots 由数据库外键
    # ON DELETE CASCADE 跟着一起删（models.py 里 DayPlan.trip_id / Spot.day_plan_id
    # 都写了 ondelete="CASCADE"）。
    # 注意此刻还没提交 —— 旧日程只是"在事务里看不见"，并没有真的消失。
    await session.execute(delete(DayPlan).where(DayPlan.trip_id == trip_id))

    # —— 第 2 步：按数组顺序造新对象，顺便把 sort_order 重排成 0..n-1。
    # 这里用 spots=[...] 直接挂到关系上，而不是手工 Spot(day_plan_id=父id)：
    # ORM 知道"子行依赖父行的主键"，一次 flush 会自动先 INSERT day_plans、
    # 再用刚生成的 id INSERT spots，不用我们手动 flush 两遍。
    plans: list[DayPlan] = []
    for d in days:
        num = int(d["day_number"])
        spot_objs = [
            Spot(
                name=s.get("name", ""),
                category=s.get("category", ""),
                duration_minutes=int(s.get("duration_minutes", 60)),
                ticket_price=s.get("ticket_price", 0),
                # 0 = 高德没给评分。写入时统一成 float，避免 None 撞 NOT NULL
                rating=float(s.get("rating") or 0.0),
                lat=float(s.get("lat", 0.0)),
                lng=float(s.get("lng", 0.0)),
                # 决定 3：不听入参的 sort_order，按数组下标重排
                sort_order=idx,
                note=str(s.get("note", ""))[:500],  # 同样是 String(500)，见下方说明
                # 第 0 步抓到的打卡时间按 (天号, 景点名) 对回来；
                # 新加的景点对不上 → None（还没去，正确的默认）
                checked_at=checked.get((num, str(s.get("name", "")))),
            )
            for idx, s in enumerate(d.get("spots") or [])
        ]
        plans.append(
            DayPlan(
                trip_id=trip_id,
                day_number=int(d["day_number"]),
                date=_as_date(d["date"]),
                # note 列是 String(500)：模型偶尔写出 500 字以上的说明，直接塞会撞
                # "Data too long for column 'note'"（实测 542 字就整批写入失败、还得回滚）。
                # 截断比让整趟写入失败好，超出的部分本来就是尾部的碎话。
                note=str(d.get("note", ""))[:500],
                spots=spot_objs,
            )
        )

    session.add_all(plans)
    # —— 第 3 步：flush 一次，把 INSERT 发出去（拿到 id），事务仍然开着。
    await session.flush()
    return [_day_to_dict(p) for p in plans]


# ══════════════════════════════════════════════════════════════════
# 2. 按 trip_id 读整份日程
# ══════════════════════════════════════════════════════════════════
async def get_days(session: AsyncSession, trip_id: int) -> list[dict[str, Any]]:
    """读出这趟旅行的全部日程，按天数从第 1 天排到最后一天。

    固定 2 条 SQL，和行程有几天无关：
        ① SELECT ... FROM day_plans WHERE trip_id = ? ORDER BY day_number
        ② SELECT ... FROM spots WHERE day_plan_id IN (...) ORDER BY sort_order
    不会因为"10 天"就变成 10 条，也就不会踩 N+1。
    """
    stmt = (
        select(DayPlan)
        .where(DayPlan.trip_id == trip_id)
        .order_by(DayPlan.day_number)
        # 要景点（一天的安排必须有景点才完整），用 selectin 补充查询，
        # 同一天内按 sort_order 排好（models.py 里的 order_by 负责这件事）
        .options(
            # selectinload(...).noload(...) = "这个子表要，但子表自己指向父表的通道也别走"。
            # 不写这一段，景点那条 SQL 会变成：
            #   FROM spots LEFT JOIN day_plans … LEFT JOIN trips …
            # 把刚查过的 day_plans 和 trips 又拖一遍（白白多两段 JOIN）。
            selectinload(DayPlan.spots).noload(Spot.day_plan),
            *_DAY_ONLY,
        )
    )
    rows = (await session.execute(stmt)).scalars().all()
    return [_day_to_dict(r) for r in rows]


# ══════════════════════════════════════════════════════════════════
# 3. 打卡 / 取消打卡（单行 UPDATE，不走覆盖式重写）
# ══════════════════════════════════════════════════════════════════
async def set_checkin(
    session: AsyncSession,
    trip_id: int,
    day_number: int,
    sort_order: int,
    checked: bool,
) -> dict[str, Any] | None:
    """把某一站标成"已打卡"或撤销，只改 spots.checked_at 这一列。

    为什么不用 save_days 重写整份日程：
        save_days 会重建所有 spots 行，打卡时间要靠名字比对搬回来，
        而"打一个勾"本来只是一列的 UPDATE。走单行更新还顺带避开
        sort_order 唯一约束（先删后插在约束上是一次比较危险的空窗）。

    checked=True 时时间由数据库 func.now() 生成，和 trips.confirmed_at 同口径：
    应用机和数据库不用对时区，也不会有"带时区的时间塞进无时区列"的隐患。

    返回被改的那一站（名字 + 新打卡时间），行程不存在 / 天号或序号越界返回 None，
    由端点决定回 404 还是 400。不 commit，提交仍由 get_session 统一做。
    """
    stmt = (
        select(Spot)
        .join(DayPlan, Spot.day_plan_id == DayPlan.id)
        .where(
            DayPlan.trip_id == trip_id,
            DayPlan.day_number == day_number,
            Spot.sort_order == sort_order,
        )
        # Spot.day_plan 是 lazy="joined"，不关掉这条 SQL 会白 JOIN 回 day_plans 和 trips
        .options(noload(Spot.day_plan))
    )
    spot = (await session.execute(stmt)).scalars().first()
    if spot is None:
        return None

    await session.execute(
        update(Spot)
        .where(Spot.id == spot.id)
        .values(checked_at=func.now() if checked else None)
    )
    # UPDATE 之后会话里那个对象还是旧值，刷这一列才拿得到数据库写进去的时间
    await session.refresh(spot, ["checked_at"])
    return {
        "name": spot.name,
        "checked_at": spot.checked_at.isoformat() if spot.checked_at else "",
    }
