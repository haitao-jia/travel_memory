"""整理某一天：加/删一个景点之后，把它重新排顺，并重写当天说明。

== 只做两件事 ==
    顺序（order）+ 说明（note）。增删是用户点出来的，模型不参与 ——
    所以这里不需要工具循环，一次结构化输出就够。

== 对不上就整条丢弃，不"让它改一次" ==
    顺序必须和当天现有的景点一一对上：多一个、少一个、同一个写两遍，都算不合法。
    不合法就退回调用方给的兜底（顺序不动 + 说明用文本清理）。
    重来一次的代价是又十几秒，而兜底结果本身能用；宁可这次没排漂亮，也不拖着用户。

== 不许编造 ==
    提示词里明确禁止编开放时间、票价、预约规定、公交线路。
    这些要么数据里给了，要么用户自己去查；模型编一句"周一闭馆"，
    用户真按它改行程就是事故。
"""

from __future__ import annotations

import json
import logging
from typing import Any

from pydantic import BaseModel, Field

from app.core.types import DayPlanDict, TripRequirements
from app.infrastructure.llm.deepseek import Message, chat_structured
from app.services.planning.shared.support import _km, _name_in

logger = logging.getLogger(__name__)

# 和 renote op、DayOut.note 的既有上限保持一致
_NOTE_MAX = 500


class _DayOrder(BaseModel):
    """模型这一轮的输出：重排后的顺序 + 重写后的说明。"""

    order: list[str] = Field(
        description=(
            "按游玩顺序排列的景点名。必须和【第 N 天 · 现在的顺序】里给的名字完全一致，"
            "一个不多、一个不少，写法照抄不改"
        )
    )
    note: str = Field(
        description=(
            "重写后的当天说明，写成给朋友讲这一天怎么过，150~350 字；"
            "不许写开放时间、票价、预约规定、公交线路这类没有给过的信息"
        )
    )


SYSTEM = """你是行程整理员。用户刚在这一天里动了一个景点（加了一个或删了一个），
你要把这一天重新排顺，并重写当天说明。

【你只能做两件事】
1. order：按游玩顺序重排这一天的景点。名字必须和【第 N 天 · 现在的顺序】里给的
   **完全一致** —— 一个不多、一个不少、写法照抄。顺序要顺：少折返，
   先远后近或先紧后松都行，但别把要来回跑两趟的排法留下。
2. note：重写当天说明，150~350 字，写成"给朋友讲这一天怎么过"：
   大概几点开始、这几个点怎么串起来、这么排的道理、要注意什么（天气/体力/午饭）。
   **不许编造**开放时间、票价、预约规定、公交线路、地铁站名 —— 没给的信息就不写。

【硬规矩】
- 不许提议增删景点，也不要说"建议明天去"：换天、加点都不归你管。
- 用户的需求（城市、节奏、风格）要照顾：节奏放松就别把一天排成急行军。
- 只有一个景点的天，order 就那一个名字；note 写这一站怎么玩、周边还能顺带看什么。
"""


def _spot_line(spot: dict[str, Any]) -> str:
    bits = [str(spot.get("name") or "")]
    if spot.get("category"):
        bits.append(f"（{spot['category']}）")
    if spot.get("duration_minutes"):
        bits.append(f" 建议 {int(spot['duration_minutes'])} 分钟")
    if spot.get("ticket_price"):
        bits.append(f" 门票 {float(spot['ticket_price']):.0f} 元")
    return "".join(bits)


def _legs(spots: list[dict[str, Any]]) -> str:
    """相邻两点的直线距离：给模型判断"这么排要不要走回头路"用。"""
    rows: list[str] = []
    for i in range(len(spots) - 1):
        a, b = spots[i], spots[i + 1]
        if not (a.get("lat") and a.get("lng") and b.get("lat") and b.get("lng")):
            continue
        km = _km((float(a["lat"]), float(a["lng"])), (float(b["lat"]), float(b["lng"])))
        rows.append(f"{a['name']} → {b['name']} 约 {km:.1f} km")
    return "\n".join(rows) if rows else "（没有坐标，算不出距离）"


def build_messages(
    day: DayPlanDict,
    requirements: TripRequirements,
    event: str,
) -> list[Message]:
    """喂给模型的全部信息：需求 + 当天现状 + 刚发生的事。"""
    spots = list(day.get("spots") or [])
    parts = [
        "【行程需求】\n" + json.dumps(requirements, ensure_ascii=False),
        f"【第 {day['day_number']} 天 · 现在的顺序】\n"
        + "\n".join(f"{i + 1}. {_spot_line(spot)}" for i, spot in enumerate(spots)),
        "【相邻距离（按现在的顺序算）】\n" + _legs(spots),
        "【这一天的说明（要被你重写的就是它）】\n"
        + (str(day.get("note") or "").strip() or "（还没有说明）"),
        "【刚刚发生】\n" + event,
        "【任务】给出 order（重排后的顺序）和 note（重写后的说明）",
    ]
    return [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": "\n\n".join(parts)},
    ]


def accept(day: DayPlanDict, plan: _DayOrder) -> tuple[list[str], str] | None:
    """把模型给的顺序对回真实景点名；任何一条对不上就整条丢弃。"""
    names = [str(spot["name"]) for spot in (day.get("spots") or [])]
    raw_order = [str(item).strip() for item in (plan.order or []) if str(item).strip()]

    if len(raw_order) != len(names):
        logger.warning(
            "整理结果丢弃：顺序给了 %d 个，实际 %d 个（%s）", len(raw_order), len(names), raw_order
        )
        return None

    mapped: list[str] = []
    for raw in raw_order:
        hit = next((name for name in names if _name_in(raw, {name})), None)
        if hit is None:
            logger.warning("整理结果丢弃：顺序里的「%s」不在当天景点里", raw)
            return None
        if hit in mapped:
            logger.warning("整理结果丢弃：顺序里的「%s」出现了两次", hit)
            return None
        mapped.append(hit)

    note = str(plan.note or "").strip()
    if not note:
        logger.warning("整理结果丢弃：说明是空的")
        return None
    return mapped, note[:_NOTE_MAX]


async def plan_day(
    day: DayPlanDict,
    requirements: TripRequirements,
    event: str,
) -> tuple[list[str], str] | None:
    """让模型整理一天。调用失败或输出不合法都返回 None，由调用方走兜底。"""
    try:
        plan = await chat_structured(
            build_messages(day, requirements, event),
            _DayOrder,
            max_tokens=1200,
        )
    except Exception:
        logger.warning("整理第 %s 天失败（模型这一轮没给成）", day.get("day_number"), exc_info=True)
        return None

    result = accept(day, plan)
    if result is not None:
        logger.info("第 %s 天整理成：%s", day.get("day_number"), result[0])
    return result
