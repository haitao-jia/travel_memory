"""整理任务：动作落库之后，在后台把被改的那一天排顺。

== 时序：为什么端点必须先 commit，再挂后台 ==
    BackgroundTasks 的执行时机是"响应体发完之后、依赖清理之前"，
    也就是比 get_session 收尾时的 commit 还早。不在端点里显式提交的话，
    后台任务 ① 读不到刚发生的删除/新增；② 它要写的那几行仍被请求事务锁着 ——
    实测直接撞 MySQL 的 1205（Lock wait timeout exceeded，整趟写库失败）。

== 写库：为什么不用 save_days ==
    save_days 是整份覆盖写：一条 DELETE 把这趟旅行所有天的日程全删掉再重建。
    后台任务用它有两个麻烦：① 锁面覆盖整个 trip，用户同时在改另一天必撞；
    ② spots 全被重建，打卡时间要靠"天数+景点名"对回来，白白多一次对不上的风险。
    所以这里只写被改的那一天：换 day_plans.note、重排这一天 spots 的 sort_order。
    行不删不建，打卡记录天然保住，锁也只落在这一天。

== 为什么是一把全局锁 ==
    两天的整理同时跑时，各自读的都是自己开始时的快照；串行执行读到的永远是最新一版。
    单进程 uvicorn 的本地服务，一把模块级 asyncio.Lock 就够。

== 为什么同一天要记 again ==
    用户手快，连删两个点。第一个整理还没跑完，第二个动作就来了。
    新任务不另起一个，只把这一天的 again 置上；正在跑的那轮结束后回头再跑一次，
    读到的就是两次动作之后的最新状态。

== 状态为什么放内存 ==
    整理最长十几秒；多进程部署才需要外置状态。
    进程重启会丢，丢了也只是"前端不再显示正在整理"，数据本身已经落库，不影响正确性。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.types import DayPlanDict
from app.infrastructure.database.models import DayPlan, Spot
from app.infrastructure.database.repositories import day_plan as day_plan_repo
from app.infrastructure.database.repositories import trip as trip_repo
from app.infrastructure.database.session import AsyncSessionLocal
from app.services.planning.organize.day import _NOTE_MAX, plan_day
from app.services.planning.shared.support import _note_without, _requirements_from_row

logger = logging.getLogger(__name__)

# 全局串行：两天同时整理时，各自读的会是自己的旧快照，串行才拿得准
_LOCK = asyncio.Lock()

# "trip_id:day_number" → {"running": bool, "again": bool, "event": str, "removed": list[str]}
_JOBS: dict[str, dict[str, Any]] = {}

# 写库撞锁时重试几次。撞锁的对方是用户那次删除/新增请求，
# 它在几百毫秒内就会 commit，短等一下基本必成。
_WRITE_RETRY = 3


def busy_days(trip_id: int) -> list[int]:
    """哪些天正在整理。前端据此显示「正在整理第 N 天…」并继续轮询。"""
    prefix = f"{trip_id}:"
    return sorted(
        int(key.split(":", 1)[1])
        for key, state in _JOBS.items()
        if key.startswith(prefix) and state.get("running")
    )


async def organize_in_background(
    trip_id: int,
    day_number: int,
    event: str,
    removed: list[str] | None = None,
) -> None:
    """背景任务入口：端点先落库并 commit，再把这里挂到 BackgroundTasks 上。

    removed 只在删除动作用到（模型没写成时用它清理说明里的引用）。
    """
    key = f"{trip_id}:{day_number}"
    state = _JOBS.get(key)
    if state is not None:
        # 这一天的整理已经在跑：不另起任务，让它跑完回头再来一次
        state["again"] = True
        state["event"] = event
        state["removed"] = list(removed or [])
        return

    state = _JOBS[key] = {
        "running": True,
        "again": False,
        "event": event,
        "removed": list(removed or []),
    }
    try:
        while True:
            await _once(trip_id, day_number, state["event"], state["removed"])
            if not state["again"]:
                break
            state["again"] = False
    except Exception:
        logger.warning("后台整理失败：trip %s 第 %s 天", trip_id, day_number, exc_info=True)
    finally:
        _JOBS.pop(key, None)


async def _once(trip_id: int, day_number: int, event: str, removed: list[str]) -> None:
    """跑一次真正的整理。自己开会话、自己 commit（请求的会话这时候早关了）。"""
    async with _LOCK, AsyncSessionLocal() as db:
        row = await trip_repo.get_trip(db, trip_id)
        if row is None:
            logger.warning("整理跳过：行程 %s 不见了", trip_id)
            return
        days = await day_plan_repo.get_days(db, trip_id)
        target = next((day for day in days if int(day["day_number"]) == day_number), None)
        if target is None or not (target.get("spots") or []):
            logger.warning("整理跳过：trip %s 没有第 %s 天，或这天已经空了", trip_id, day_number)
            return

        names = [str(spot["name"]) for spot in target["spots"]]
        requirements = _requirements_from_row(row)
        # 模型那十几秒不放在重试里：重试只包住写库，避免一次撞锁花两遍 token
        result = await plan_day(target, requirements, event)
        if result is None:
            order, note = names, _fallback_note(target, removed)
        else:
            order, note = result

        if not await _commit_day(db, trip_id, day_number, order, note):
            return

        logger.info(
            "整理完成：trip %s 第 %s 天，%d 个点，说明 %d 字",
            trip_id,
            day_number,
            len(order),
            len(str(note)),
        )


async def _commit_day(
    db: AsyncSession, trip_id: int, day_number: int, order: list[str], note: str
) -> bool:
    """写这一天并提交；撞锁就回滚重试。返回是否写成功。"""
    for attempt in range(1, _WRITE_RETRY + 1):
        try:
            await _write_day(db, trip_id, day_number, order, note)
            await db.commit()
            return True
        except OperationalError:
            await db.rollback()
            if attempt == _WRITE_RETRY:
                logger.warning(
                    "整理放弃：trip %s 第 %s 天连续 %d 次写库撞锁",
                    trip_id,
                    day_number,
                    _WRITE_RETRY,
                    exc_info=True,
                )
                return False
            delay = 0.6 * attempt
            logger.info(
                "整理写库撞锁，%.1fs 后重试（第 %d 次）：trip %s 第 %s 天",
                delay,
                attempt,
                trip_id,
                day_number,
            )
            await asyncio.sleep(delay)
    return False


async def _write_day(
    db: AsyncSession, trip_id: int, day_number: int, order: list[str], note: str
) -> None:
    """只写被改的那一天：换掉当天说明，按 order 重排这一天景点的先后。

    不删行、不建行 —— 所以打卡时间（spots.checked_at）原样留在原来的行上。
    order 里没出现的景点（理论上不会有，accept 已经校验过名字）排在最后，绝不丢点。
    """
    plan_id = (
        await db.execute(
            select(DayPlan.id).where(
                DayPlan.trip_id == trip_id, DayPlan.day_number == day_number
            )
        )
    ).scalar_one_or_none()
    if plan_id is None:
        logger.warning("整理放弃：trip %s 没有第 %s 天的 day_plan 行", trip_id, day_number)
        return

    await db.execute(
        update(DayPlan).where(DayPlan.id == plan_id).values(note=str(note)[:_NOTE_MAX])
    )

    spots = list(
        (
            await db.execute(
                select(Spot).where(Spot.day_plan_id == plan_id).order_by(Spot.sort_order)
            )
        )
        .scalars()
        .all()
    )
    if not spots:
        return

    by_name: dict[str, Spot] = {spot.name: spot for spot in spots}
    ordered = [by_name.pop(name) for name in order if name in by_name]
    ordered.extend(by_name.values())

    # uq_spots_day_order(day_plan_id, sort_order) 是即时检查的唯一约束，
    # 没法"到 commit 再验"：先把这一天全挪到负数区腾出空位，再写回 0..n-1。
    for i, spot in enumerate(spots):
        spot.sort_order = -(i + 1)
    await db.flush()
    for i, spot in enumerate(ordered):
        spot.sort_order = i
    await db.flush()


def _fallback_note(day: DayPlanDict, removed: list[str]) -> str:
    """模型没给成时的兜底：顺序不动，说明按确定性规则修补。

    删除 → 把提到那个点的句子剔掉（和按钮删除原来那套一致）。
    新增 → 在说明末尾补一句"多了一站"，让用户知道说明没跟着改。
    """
    note = str(day.get("note") or "").strip()
    if removed:
        return _note_without(note, removed, day.get("spots") or [])
    extra = "另新增了一站，顺序已按就近重排。"
    return (note + " " + extra)[:_NOTE_MAX] if note else extra


__all__ = ["busy_days", "organize_in_background"]
