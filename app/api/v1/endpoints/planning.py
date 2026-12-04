"""行程规划相关接口（/api/v1/trips）。

    POST   /trips/                                  一句话需求 → 规划 → 落库 → 返回完整行程
    GET    /trips/{trip_id}                         从库里读回行程
    DELETE /trips/{trip_id}                         删一版行程（连日程、景点、挂在上面的游迹）
    POST   /trips/{trip_id}/confirm                 标记定稿；能不能改只看行程结没结束
    DELETE /trips/{trip_id}/days/{d}/spots/{order}  删掉某天的一个景点，随后后台整理这一天
    POST   /trips/{trip_id}/spots                   地图点选手动加一个景点，随后后台整理这一天
    POST   /trips/{trip_id}/checkin                 给某一站打卡 / 取消打卡

== 加/删景点为什么还有后台那一步 ==

    动作本身是确定的（点哪就是哪），所以先毫秒级落库、立刻把整份行程返回；
    紧接着挂一个后台任务，让模型把被改的那一天重新排顺、重写当天说明。
    只动这一天、不补位：删了就是少一个，加了就是多一个 —— 数量由用户决定。
    前端拿到 organizing_days 就显示「正在整理第 N 天…」，轮询到它空了再收手。

== 关于"确认"这一步（没有）==

生成图是纯流水线：一次调用跑完直接返回最终行程，图里没有中断点，
所以这里也不需要"放行"动作。改行程只有一个入口：删/加景点，端点落库后再挂后台整理那一天。

== 落库分工（agent 不落库，这里落）==

    agent.plan()        → 只返回数据（纯函数式，好测、好重跑）
    trip_repo.create    → 写 trips，flush 拿到自增 id
    day_repo.save_days  → 写 day_plans + spots（覆盖式，幂等）
    get_session         → 请求结束时统一 commit（这里一行都不 commit）

三张表在同一个 session 里，任何一步失败都会整批回滚，不会留下"有行程没日程"的半截数据。
"""

import logging
from datetime import date
from typing import Any, cast

from fastapi import APIRouter, BackgroundTasks, status

from app.api.deps import CurrentUser, DbSession
from app.api.v1.schemas import (
    DayOut,
    ErrorResponse,
    SpotCheckinRequest,
    TripBriefOut,
    TripCreateRequest,
    TripListOut,
    TripOut,
    TripSpotAddRequest,
)
from app.core.exceptions import InvalidInputError, ResourceNotFoundError, TripLockedError
from app.infrastructure.database.repositories import day_plan as day_plan_repo
from app.infrastructure.database.repositories import diary as diary_repo
from app.infrastructure.database.repositories import trip as trip_repo
from app.infrastructure.storage.minio import adelete_object
from app.services.planning.organize import jobs as organize_jobs
from app.services.planning.plan.graph import plan
from app.services.planning.shared import support as support_mod

# 加景点时的两个"提示口径"（不拦，只在回执里说一声）—— 只有本文件用得上，所以放本地。
_MAX_PER_DAY = 4
_MAX_SPREAD_KM = 8.0

# 游迹照片对象只删自己前缀下的 key（和 diary 端点一个口径），别误删桶里别的文件
_DIARY_PHOTO_PREFIX = "photos/"

logger = logging.getLogger(__name__)

router = APIRouter()

# 这几个端点都可能踩到这几类错误，写在 responses 里 /docs 才能看到它们的形状
_ERRORS: dict[int | str, dict[str, Any]] = {
    400: {"model": ErrorResponse, "description": "输入不合法（日期反了、缺目的地等）"},
    404: {"model": ErrorResponse, "description": "行程不存在"},
    500: {"model": ErrorResponse, "description": "规划失败（上游数据不可用）"},
    502: {"model": ErrorResponse, "description": "LLM / MCP 工具调用失败"},
}


# ══════════════════════════════════════════════════════════════════
# 内部工具：把"库里的行 + 日程"拼成响应
# ══════════════════════════════════════════════════════════════════


_PACE_VALUES = frozenset({"relaxed", "normal", "intense"})
"""出口允许的节奏值。库里若留着旧版本写的值（如早期的 "packed"），按 normal 兜。"""


def _trip_out(
    row: dict[str, Any],
    days: list[dict[str, Any]],
    weather: dict[str, Any] | None = None,
    notice: str = "",
    organizing: list[int] | None = None,
) -> TripOut:
    """库行 + 日程 → 对外响应。

    weather 已经落库（trips.weather 列），所以四条路径都能给出来；
    notice 只有删/加景点会填：告诉用户加进去了没有、离当天其他点多远。
    """
    # 一个脏值不能让整条 GET /trips/{id} 变成 500（TripOut.pace 现在是 Literal），
    # 所以这里归一一次，并在日志里留痕，方便回头查是哪条数据出了问题。
    pace = row.get("pace") or "normal"
    if pace not in _PACE_VALUES:
        logger.warning("行程 %s 的 pace 值异常（%r），按 normal 返回", row["id"], pace)
        pace = "normal"

    return TripOut(
        trip_id=row["id"],
        destination=row["destination"],
        start_date=row["start_date"],
        end_date=row["end_date"],
        pace=pace,
        styles=list(row.get("styles") or []),
        special_requirements=row.get("special_requirements", ""),
        weather=weather or {},
        # 库里读出来的每个 day 会多一个主键 id，DayOut 里没有这个字段；
        # Pydantic 默认忽略多余字段，所以直接 model_validate 就行。
        days=[DayOut.model_validate(day) for day in days],
        created_at=row.get("created_at", ""),
        # 确认时间：空串 = 草稿。只用来区分"草稿/已确认"这个标记，不决定能不能改
        confirmed_at=str(row.get("confirmed_at") or ""),
        notice=notice,
        organizing_days=list(organizing or []),
    )


# ══════════════════════════════════════════════════════════════════


# ══════════════════════════════════════════════════════════════════
# 1. 创建行程
# ══════════════════════════════════════════════════════════════════
@router.post(
    "/",
    response_model=TripOut,
    summary="创建行程",
    responses=_ERRORS,
)
async def create_trip(
    payload: TripCreateRequest, db: DbSession, user: CurrentUser
) -> TripOut:
    """一句话需求 → 完整行程，并且立刻落库。

    三步，顺序不能换：
        ① plan()       抽需求、查外部数据、筛、排、生成 —— 一次跑完拿到最终行程
        ② create_trip  写 trips，flush 拿到自增 id
        ③ save_days    用这个 id 写日程（覆盖式，此时库里没有旧日程）

    注意 ② 必须在 ① 之后：没有行程就没有 day_plans 可写；
    而 ② 又必须在 ③ 之前：day_plans.trip_id 是外键，先得有 trips 行的主键。

    表单直通：payload 里除了 user_input，还可以带 destination / start_date /
    end_date 等结构化字段。给了就交给 plan() 的 preset，跳过或覆盖 LLM 抽取——
    表单是用户亲手选的，比模型从一句话里猜的更准。
    """
    logger.info(
        "收到创建行程请求，长度 %d 字（use_rag=%s）", len(payload.user_input), payload.use_rag
    )
    # exclude_none：只把用户真填了的字段带下去；mode="json" 把 datetime 变成
    # "2026-11-25T10:00:00" 字符串，节点侧裁到天（[:10]）
    preset = payload.model_dump(mode="json", exclude_none=True, exclude={"user_input", "use_rag"})  ##exclude是把对应的字段进行排除
    final = await plan(payload.user_input, use_rag=payload.use_rag, preset=preset)

    requirements = final["requirements"]
    row = await trip_repo.create_trip(
        db,
        {
            # 这趟行程记在当前用户名下（user 由 cookie 认出来，认不出到不了这一步）
            "user_id": user["id"],
            "destination": requirements["destination"],
            "start_date": requirements["start_date"],
            "end_date": requirements["end_date"],
            "pace": requirements["pace"],
            "styles": requirements["styles"],
            "special_requirements": requirements["special_requirements"],
            # 天气是生成时现场查高德得到的，跟着行程一起存下来，
            # 否则刷新/读回时前端那张天气卡就没了
            "weather": final.get("weather") or {},
        },
    )
    days = await day_plan_repo.save_days(db, row["id"], cast(list[dict[str, Any]], final["days"]))
    logger.info("行程已落库：id=%s，%d 天", row["id"], len(days))
    return _trip_out(row, days, row.get("weather"))


# ══════════════════════════════════════════════════════════════════
# 1.5 行程列表（给"挑一趟行程挂游迹"用）
# ══════════════════════════════════════════════════════════════════
@router.get("", response_model=TripListOut, summary="列出全部行程")
async def list_trips(
    db: DbSession, user: CurrentUser, limit: int = 50, offset: int = 0
) -> TripListOut:
    """按创建时间倒序列出当前用户的行程。

    只返回挑选项需要的字段（不展开逐日日程）：记游迹时想让用户选"属于哪趟"，
    前端不该为了一个下拉框去探测 1..40 个 id。
    """
    rows = await trip_repo.list_trips(db, user["id"], limit=limit, offset=offset)
    return TripListOut(
        total=len(rows),
        trips=[
            TripBriefOut(
                trip_id=r["id"],
                destination=r.get("destination") or "",
                start_date=r.get("start_date") or "",
                end_date=r.get("end_date") or "",
                confirmed_at=r.get("confirmed_at") or "",
                created_at=r.get("created_at") or "",
            )
            for r in rows
        ],
    )


# ══════════════════════════════════════════════════════════════════
# 2. 读回行程
# ══════════════════════════════════════════════════════════════════
@router.get(
    "/{trip_id}",
    response_model=TripOut,
    summary="获取行程",
    responses=_ERRORS,
)
async def get_trip(trip_id: int, db: DbSession, user: CurrentUser) -> TripOut:
    """按 id 读回一趟行程（含逐日景点）。

    "查不到算不算错误"由端点决定，仓库层只返回 None：这里选择对外 404。
    别人的行程同样是 404 —— 不告诉调用者"这个 id 存在，只是不是你的"。
    """
    row = await trip_repo.get_trip(db, trip_id, user["id"])
    if row is None:
        raise ResourceNotFoundError(
            f"行程 {trip_id} 不存在",
            context={"trip_id": trip_id},
        )
    days = await day_plan_repo.get_days(db, trip_id)
    return _trip_out(
        row, days, row.get("weather"), organizing=organize_jobs.busy_days(trip_id)
    )


@router.delete(
    "/{trip_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="删一版行程",
    responses=_ERRORS,
)
async def delete_trip(trip_id: int, db: DbSession, user: CurrentUser) -> None:
    """真删这一版：行程 + 日程 + 景点 + 挂在上面的游迹，连照片对象一起。

    为什么连游迹一起删：diary_entries.trip_id 是 ON DELETE CASCADE，删行程时
    数据库会把挂在这版的游迹带走 —— 这是"这版行程"的日记，跟着走是对的。
    不挂行程的历史游迹（trip_id 为空）不受影响。

    照片对象是数据库管不到的那一半：先读出 key，删完行再删对象。
    对象删不掉只记 warning，不回滚 —— 行没了才是用户看到的"删掉了"，
    剩下的孤儿对象顶多占点存储（和删单条游迹一个口径）。
    """
    row = await trip_repo.get_trip(db, trip_id, user["id"])
    if row is None:
        raise ResourceNotFoundError(
            f"行程 {trip_id} 不存在（可能已经被删了）",
            context={"trip_id": trip_id},
        )

    keys = await diary_repo.photo_keys_of_trip(db, trip_id)
    if not await trip_repo.delete_trip(db, trip_id, user["id"]):
        raise ResourceNotFoundError(
            f"行程 {trip_id} 删除失败",
            context={"trip_id": trip_id},
        )

    photos_deleted = 0
    for key in keys:
        if not key.startswith(_DIARY_PHOTO_PREFIX):
            continue
        try:
            await adelete_object(key)
            photos_deleted += 1
        except Exception:  # 删对象失败不该让"删行程"回滚
            logger.warning("行程 %s 的照片对象没删掉：%s", trip_id, key, exc_info=True)

    logger.info("删除行程 trip=%s，连带游迹照片对象 %s 张", trip_id, photos_deleted)


# ══════════════════════════════════════════════════════════════════
# 3. 确认这版行程（草稿 → 定稿）
def _ended(row: dict[str, Any]) -> bool:
    """行程是否已经结束。

    冻结的判据是"结束日期过没过"，不是"确认没确认"：还在走、或还没出发的行程，
    哪怕点了确认，也允许继续微调；结束之后的那一版才是归档，一点不动。
    """
    end = str(row.get("end_date") or "")[:10]
    return bool(end) and end < date.today().isoformat()


# ══════════════════════════════════════════════════════════════════
@router.post(
    "/{trip_id}/confirm",
    response_model=TripOut,
    summary="确认这版行程",
    responses=_ERRORS,
)
async def confirm_trip(trip_id: int, db: DbSession, user: CurrentUser) -> TripOut:
    """把行程从"草稿"改成"已确认"，只做标记，不冻结编辑。

    为什么需要这一步：POST /trips/ 跑完其实就已经落库了，用户看不出哪一版是他
    "认下来"的。确认之后 confirmed_at 有值，行程列表能把草稿和定稿分开显示。
    能不能改只看结束日期：行程没结束还能调，结束了才只读。

    幂等：重复调用不改确认时间，前端连点两次不会变成"刚刚又确认了一次"。

    前端确认成功后只更新状态条，不整页重渲染。
    """
    row = await trip_repo.confirm_trip(db, trip_id, user["id"])
    if row is None:
        raise ResourceNotFoundError(
            f"行程 {trip_id} 不存在",
            context={"trip_id": trip_id},
        )
    days = await day_plan_repo.get_days(db, trip_id)
    logger.info("行程 %s 已确认（confirmed_at=%s）", trip_id, row.get("confirmed_at") or "-")
    return _trip_out(row, days, row.get("weather"))


# ══════════════════════════════════════════════════════════════════
# 4. 删掉某天里的一个景点
# ══════════════════════════════════════════════════════════════════
@router.delete(
    "/{trip_id}/days/{day_number}/spots/{sort_order}",
    response_model=TripOut,
    summary="从某一天里删掉一个景点",
    responses=_ERRORS,
)
async def delete_spot(
    trip_id: int,
    day_number: int,
    sort_order: int,
    background: BackgroundTasks,
    db: DbSession,
    user: CurrentUser,
) -> TripOut:
    """删掉一个景点，然后把整份日程重新写回去。

    为什么不直接 DELETE 那一行 spots：
        spots 表上有唯一约束 (day_plan_id, sort_order)，删掉中间一条会在序号上留个洞，
        后面每个景点的"第几个"都错位。走 save_days 整份覆盖，它会按数组下标重排
        sort_order，序号天然还是连续的，前端不用自己补号。

    sort_order 从 0 开始，等于前端看到的"第几个"减一。

    == 两条规矩 ==

    1. 不许删成空天：当天只剩这一个景点时拒绝删除。空白一天没法交付，用户看到的
       是"没排景点"。
    2. 重写当天 note：note 里常写着"10:30 从陈家祠堂开始"，删掉后不改，
       用户会按它走去一个已经删掉的地方。先用文本规则剔掉提到它的句子
       （立刻返回的那一版就不会误导），再挂后台让模型把整段重写。

    == 后台那一步 ==
        落库立刻返回，响应里 organizing_days=[这一天]；模型在后台把这天重排 +
        重写说明，写完自己 commit。前端轮询到 organizing_days 清空就刷新。
    """
    row = await trip_repo.get_trip(db, trip_id, user["id"])
    if row is None:
        raise ResourceNotFoundError(f"行程 {trip_id} 不存在", context={"trip_id": trip_id})

    # 已经结束 = 归档：删/加景点都算改，一律 409。行程没结束就不拦，确认过的也能改。
    if _ended(row):
        raise TripLockedError(
            f"这版行程已经在 {row.get('end_date')} 结束，归档只读；想调整请重开一版",
            context={"trip_id": trip_id, "end_date": row.get("end_date")},
        )

    days = await day_plan_repo.get_days(db, trip_id)
    if not days:
        raise InvalidInputError(
            "这趟行程还没有日程，没有可删的景点",
            context={"trip_id": trip_id},
        )

    target = next((d for d in days if int(d["day_number"]) == day_number), None)
    if target is None:
        raise InvalidInputError(
            f"行程 {trip_id} 只有 {len(days)} 天，没有第 {day_number} 天",
            context={"trip_id": trip_id, "day_number": day_number},
        )

    spots = list(target.get("spots") or [])
    hit = next((s for s in spots if int(s.get("sort_order", 0)) == sort_order), None)
    if hit is None:
        raise InvalidInputError(
            f"第 {day_number} 天只有 {len(spots)} 个景点，没有第 {sort_order + 1} 个",
            context={"trip_id": trip_id, "day_number": day_number, "count": len(spots)},
        )
    if len(spots) <= 1:
        raise InvalidInputError(
            f"「{hit.get('name')}」是第 {day_number} 天唯一的景点，删掉会变成空白一天；"
            "先给这天加点，或在「不满意」里说明想怎么调整这一天",
            context={"trip_id": trip_id, "day_number": day_number, "name": hit.get("name")},
        )

    keep = [s for s in spots if int(s.get("sort_order", 0)) != sort_order]
    # 其余各天原样带回：save_days 是覆盖式写入，只给它一天就会把别的天删没
    new_days = [{**d, "spots": keep} if int(d["day_number"]) == day_number else d for d in days]
    for day in new_days:
        if int(day["day_number"]) == day_number:
            day["note"] = support_mod._note_without(
                str(day.get("note") or ""), [str(hit.get("name") or "")], keep
            )

    saved = await day_plan_repo.save_days(db, trip_id, new_days)

    # 必须在这里显式提交再挂后台。BackgroundTasks 比 get_session 收尾的 commit 跑得还早：
    # 不先提交的话，后台任务读不到这次改动，而且它要写的那几行还压在本请求的锁上
    # （实测直接 1205 锁等待超时，整趟整理白跑）。
    await db.commit()

    # 落库已经完成，整理挂后台：用户不用等模型那十几秒
    background.add_task(
        organize_jobs.organize_in_background,
        trip_id,
        day_number,
        f"第 {day_number} 天刚删掉了「{hit.get('name')}」。",
        [str(hit.get("name") or "")],
    )

    logger.info(
        "行程 %s 删除景点：第 %d 天第 %d 个（%s）",
        trip_id,
        day_number,
        sort_order + 1,
        hit.get("name"),
    )
    return _trip_out(
        row,
        saved,
        row.get("weather"),
        organizing=[day_number],
    )


# ══════════════════════════════════════════════════════════════════
# 5. 地图点选手动加一个景点（不走模型，直接落库）
# ══════════════════════════════════════════════════════════════════
@router.post(
    "/{trip_id}/spots",
    response_model=TripOut,
    summary="在地图上点选一个位置，手动加进某一天",
    responses=_ERRORS,
)
async def add_spot_by_pick(
    trip_id: int,
    payload: TripSpotAddRequest,
    background: BackgroundTasks,
    db: DbSession,
    user: CurrentUser,
) -> TripOut:
    """地图兜底通道：模型排得不对、或一句话说不清时，用户自己点一个点进去。

    == 为什么不干脆让模型来排 ==
        这里坐标和名字都是用户直接给的，没有理解成本，毫秒级落库；
        排序和说明交给落库之后那一步后台整理（模型只碰这一天）。

    == 校验口径 ==
        同一个景点不能出现在两天、已结束的版本不能改（409）；
        每天点数不硬拦，超过 4 个只在 notice 里提示一句。
        距离只提示不拦：点是用户自己点上去的，远近他心里有数 ——
        加进去之后由后台整理按"就近"重排。
    """
    row = await trip_repo.get_trip(db, trip_id, user["id"])
    if row is None:
        raise ResourceNotFoundError(f"行程 {trip_id} 不存在", context={"trip_id": trip_id})

    # 已经结束 = 归档，和删景点同一条红线
    if _ended(row):
        raise TripLockedError(
            f"这版行程已经在 {row.get('end_date')} 结束，归档只读；想调整请重开一版",
            context={"trip_id": trip_id, "end_date": row.get("end_date")},
        )

    days = await day_plan_repo.get_days(db, trip_id)
    if not days:
        raise InvalidInputError("这趟行程还没有日程，先排一版再加景点", context={"trip_id": trip_id})

    target = next((d for d in days if int(d["day_number"]) == payload.day_number), None)
    if target is None:
        raise InvalidInputError(
            f"行程 {trip_id} 只有 {len(days)} 天，没有第 {payload.day_number} 天",
            context={"trip_id": trip_id, "day_number": payload.day_number},
        )

    name = payload.name.strip()
    spots = list(target.get("spots") or [])

    dup_day = next(
        (
            int(d["day_number"])
            for d in days
            for s in (d.get("spots") or [])
            if support_mod._name_in(name, {str(s["name"])})
        ),
        None,
    )
    if dup_day is not None:
        raise InvalidInputError(
            f"「{name}」已经在第 {dup_day} 天了，同一个景点不能排两天",
            context={"trip_id": trip_id, "name": name, "day_number": dup_day},
        )

    far = max(
        (
            support_mod._km((payload.lat, payload.lng), (float(s["lat"]), float(s["lng"])))
            for s in spots
            if s.get("lat") and s.get("lng")
        ),
        default=0.0,
    )

    spot = {
        "name": name,
        "category": "地图选点",
        "duration_minutes": 90,
        "ticket_price": 0.0,
        "rating": 0.0,
        "lat": payload.lat,
        "lng": payload.lng,
        "note": "",
    }
    # 其余各天原样带回：save_days 是覆盖式写入，只给它一天就会把别的天删没
    new_days = [
        {**d, "spots": [*spots, spot]} if int(d["day_number"]) == payload.day_number else d
        for d in days
    ]
    saved = await day_plan_repo.save_days(db, trip_id, new_days)

    # 同删除：先提交，后台任务才读得到这次新增、也不会撞本请求的行锁
    await db.commit()

    # 和删除同一条路子：先落库立刻返回，后台把这天重排 + 重写说明
    event = f"第 {payload.day_number} 天刚加入了「{name}」（{spot['duration_minutes']} 分钟的一站）。"
    if far > _MAX_SPREAD_KM:
        event += f"它离当天其他点最远约 {far:.0f} 公里。"
    background.add_task(
        organize_jobs.organize_in_background,
        trip_id,
        payload.day_number,
        event,
    )

    notice = f"已加入「{name}」"
    if far > _MAX_SPREAD_KM:
        notice += f"；提示：它离当天其他点最远约 {far:.0f} 公里，当天通勤会比较赶"
    over = len(spots) + 1 - _MAX_PER_DAY
    if over > 0:
        notice += (
            f"；第 {payload.day_number} 天现在 {len(spots) + 1} 个点，"
            f"比建议的 {_MAX_PER_DAY} 个多 {over} 个，注意时间"
        )

    logger.info(
        "行程 %s 地图加点：第 %d 天加入「%s」（%.4f, %.4f，离其他点最远 %.1f km）",
        trip_id,
        payload.day_number,
        name,
        payload.lat,
        payload.lng,
        far,
    )
    return _trip_out(
        row,
        saved,
        row.get("weather"),
        notice=notice,
        organizing=[payload.day_number],
    )


# ══════════════════════════════════════════════════════════════════
# 6. 景点打卡 / 取消打卡
# ══════════════════════════════════════════════════════════════════
@router.post(
    "/{trip_id}/checkin",
    response_model=TripOut,
    summary="给某一站打卡 / 取消打卡",
    responses=_ERRORS,
)
async def checkin_spot(
    trip_id: int, payload: SpotCheckinRequest, db: DbSession, user: CurrentUser
) -> TripOut:
    """把第 day_number 天的第 sort_order 站标成"已打卡"，或撤销。

    == 与删/加景点最不一样的一条：**不看 confirmed_at，也不看结束日期** ==

        打卡不是改行程，它是"我人已经在路上了"，什么时候打都算数；
        已经结束的行程回看时补一条打卡，正是这功能最常见的用法。
        所以这里故意没有 409 TripLockedError 那段；照 delete_spot 抄会直接锁死
        已经结束的行程，功能等于不可用。

    == 只 UPDATE 一列，不 save_days ==

        删景点那条要整份重写，是为了让 sort_order 保持连续；打卡不改顺序、
        不增删景点，重写反而会把别的景点的打卡时间搬来搬去（还有唯一约束窗口）。
        单行更新最省事，仓库层 day_plan.set_checkin 负责这一步。

    返回整份 TripOut，前端拿到后整页重渲染即可，不用自己维护"哪一行变了"。
    """
    row = await trip_repo.get_trip(db, trip_id, user["id"])
    if row is None:
        raise ResourceNotFoundError(f"行程 {trip_id} 不存在", context={"trip_id": trip_id})

    days = await day_plan_repo.get_days(db, trip_id)
    if not days:
        raise InvalidInputError(
            "这趟行程还没有日程，没有可打卡的景点",
            context={"trip_id": trip_id},
        )

    day = next((d for d in days if int(d["day_number"]) == payload.day_number), None)
    if day is None:
        raise InvalidInputError(
            f"行程 {trip_id} 只有 {len(days)} 天，没有第 {payload.day_number} 天",
            context={"trip_id": trip_id, "day_number": payload.day_number},
        )
    spots = list(day.get("spots") or [])
    target = next((s for s in spots if int(s.get("sort_order", 0)) == payload.sort_order), None)
    if target is None:
        raise InvalidInputError(
            f"第 {payload.day_number} 天只有 {len(spots)} 个景点，没有第 {payload.sort_order + 1} 个",
            context={
                "trip_id": trip_id,
                "day_number": payload.day_number,
                "count": len(spots),
            },
        )

    hit = await day_plan_repo.set_checkin(
        db, trip_id, payload.day_number, payload.sort_order, payload.checked
    )
    if hit is None:  # 理论上上面已经校验过；并发删景点时才会走到
        raise InvalidInputError(
            "这一站在库里已经不存在了，刷新页面再看",
            context={"trip_id": trip_id, "day_number": payload.day_number},
        )

    # 把刚写进去的时间填回这次读出的 days，省掉"改完再查一遍"
    target["checked_at"] = hit["checked_at"]

    logger.info(
        "行程 %s %s：第 %d 天第 %d 个（%s）",
        trip_id,
        "打卡" if payload.checked else "取消打卡",
        payload.day_number,
        payload.sort_order + 1,
        hit["name"],
    )
    return _trip_out(row, days, row.get("weather"))
