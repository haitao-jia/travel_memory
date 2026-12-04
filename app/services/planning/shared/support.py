"""app/services/planning/shared/support.py —— 纯函数工具箱（不发网络、不调模型）

这里全是"给数据就返回数据"的函数：日期换算、字段转换、去重、payload 压缩。搬出来单独放的理由：它们既不依赖图的状态，也不依赖 MCP，
好测、好复用，也不会和业务节点的流程混在一起看不清主线。
"""

from __future__ import annotations

import logging
import math
import re
from datetime import date
from typing import Any

from app.core.types import DayPlanDict, SpotDict, TripRequirements

logger = logging.getLogger(__name__)

# ══════════════════════════════════════════════════════════════════
# 小工具
# ══════════════════════════════════════════════════════════════════


def _today_iso(today: str | None) -> str:
    """今天日期。传了就用作测试基准日，没传取系统日期。"""
    return today or date.today().isoformat()


def _days_between(start: str, end: str) -> int:
    """行程天数（含首尾）。"""

    first = date.fromisoformat(start)
    last = date.fromisoformat(end)

    span = (last - first).days + 1
    return span


# 分句用：中文句子靠"。"和"；"断开。不用 jieba 之类分词，因为这里只需要
# "哪一句提到了被删的景点"，粗切完全够用，也不会引入新依赖。
_NOTE_SENTENCE = re.compile(r"[。；]")


def _note_without(note: str, removed: list[str], remaining: list[Any]) -> str:
    """删掉景点后重写当天的 note：把提到它的句子剔掉。

    == 为什么必须重写 ==

    note 是模型写的散文，里面常有"10:30 从陈家祠堂开始""今晚住 XX，离中山纪念堂 0.26 公里"。
    用户删掉这个点后，这段字还在——第二天真按 note 走，会去一个已经删掉的地方。
    删景点和后台兜底用的是同一套修补，否则两边看到的结果不一样。

    == 为什么按句剔而不是整段重写 ==

    整段重写需要再调一次模型（一次按钮删除多等十几秒）；而且新文案是编出来的，
    不如"保留原说明里没被影响的部分 + 如实说明已删除"可靠。

    removed  被删掉的景点名（可能多个）
    remaining 当天剩下的景点（全剔空时用来给一句最小说明）
    """
    text = note.strip()
    if not text or not removed:
        return text

    parts = [part.strip() for part in _NOTE_SENTENCE.split(text) if part.strip()]
    hits = [part for part in parts if any(name in part for name in removed)]
    if not hits:
        return text  # 这段 note 压根没提它，别硬加一句尾巴
    kept = [part + "。" for part in parts if part not in hits]
    if not kept:
        # 整段都在说被删的点：给一句不掺假的说明，不编造开放时间
        names = "、".join(str(spot["name"]) for spot in remaining)
        return f"今天还剩：{names}。原说明已随删除变更，出发前请核对开放时间。"
    tail = "（已删除「" + "」「".join(removed) + "」，当天行程已相应调整）"
    return "".join(kept) + tail


def _spot_from_attraction(item: dict[str, Any], order: int) -> SpotDict:
    """把 attraction server 的 Attraction 转成项目统一的 SpotDict。

    字段对不上是常态：server 给 ticket / duration_hours / area / rating，
    统一形状要 ticket_price / duration_minutes / note / rating。转换集中在这里，
    以后 server 改字段只动这一处。

    rating 只在这里转手一次：它不进 spots 表，但要在规划的提示词里
    作为"挑哪个点"的参考，所以必须活着走到 P3。

    坐标直接用 server 给的真实经纬度（高德 GCJ02）。0.0 表示该 POI 没坐标，
    排程时按"无从判断远近"处理，路线聚类和地图都跳过它。
    """
    name = str(item.get("name", "")).strip()
    lat = float(item.get("lat") or 0.0)
    lng = float(item.get("lng") or 0.0)
    area = str(item.get("area", ""))
    tips = str(item.get("tips", ""))
    note = " · ".join(part for part in (area, tips) if part)
    return {
        "name": name,
        "category": str(item.get("category", "")),
        "duration_minutes": round(float(item.get("duration_hours", 0)) * 60),
        "ticket_price": float(item.get("ticket", 0)),
        "rating": float(item.get("rating") or 0.0),
        "lat": lat,
        "lng": lng,
        "sort_order": order,
        "note": note,
        "source": "attraction",
    }


def _spot_index(spots: list[SpotDict]) -> dict[str, SpotDict]:
    """名字 → 景点。模型只肯输出名字，回填数据全靠这张表。"""
    return {spot["name"]: spot for spot in spots}


# ══════════════════════════════════════════════════════════════════
# 给 P4 的逐日清单
# ══════════════════════════════════════════════════════════════════


def _route_payload(routes: list[dict[str, Any]], spots: list[SpotDict]) -> list[dict[str, Any]]:
    """把「名字 + 日期」展开成 P4 需要的逐日清单（含坐标、时长、票价）。

    每天、每个点都带一个 key（"1" / "1-0"）：P4 只写文案，靠这个 key 认领
    自己写的是哪一段。用序号而不是景点名做 key，是为了不让模型再碰名字。
    """
    index = _spot_index(spots)
    payload: list[dict[str, Any]] = []
    for route in routes:
        number = int(route["day_number"])
        spot_dicts = []
        for order, name in enumerate(route["spot_names"]):
            spot = dict(index[name])
            spot["sort_order"] = order
            spot["key"] = f"{number}-{order}"
            spot_dicts.append(spot)
        payload.append(
            {
                "day_number": number,
                "date": route["date"],
                "key": str(number),
                "reason": route.get("reason", ""),
                "spots": spot_dicts,
            }
        )
    return payload


def _note_key(raw: str) -> tuple[int, ...]:
    """从模型给的 key 里抠出序号：'第1天'→(1,)；'1-0' / 'day1-spot0'→(1, 0)。

    模型偶尔换个写法，不归一就等于整段文案全丢。
    """
    return tuple(int(n) for n in re.findall(r"\d+", str(raw)))


def _note_lookup(raw: dict[str, str]) -> dict[tuple[int, ...], str]:
    """把 {原始 key: 文案} 归一成 {序号元组: 文案}。同序号冲突时留先到的。"""
    lookup: dict[tuple[int, ...], str] = {}
    for key, text in (raw or {}).items():
        nums = _note_key(key)
        if nums and text and nums not in lookup:
            lookup[nums] = text
    return lookup


def _assemble_days(
    routes: list[dict[str, Any]],
    spots: list[SpotDict],
    day_notes: dict[str, str],
    spot_notes: dict[str, str],
) -> list[DayPlanDict]:
    """P4 收尾：结构从 P3 的 routes 合成，模型只贡献文案。

    这是"模型写文字、代码管事实"的最后一环：坐标/时长/票价/顺序/日期
    全部取自候选与 P3 的产物，模型的 day_notes / spot_notes 只往 note 里填。
    它写错、漏写、key 对不上，最坏结果是某条 note 回落到候选原文——
    行程不会多一个点、少一个点，也不会错位。

    存在性过滤留着：P3 的 _routes_sane 已保证名字合法，这里是零成本断言，
    防止将来 P3 改动破坏这个前提时，_route_payload 之外的路径先炸掉。
    """
    index = _spot_index(spots)
    days_map = _note_lookup(day_notes)
    spots_map = _note_lookup(spot_notes)
    assembled: list[DayPlanDict] = []
    for route in routes:
        number = int(route["day_number"])
        kept: list[SpotDict] = []
        for order, name in enumerate(route.get("spot_names") or []):
            truth = index.get(name)
            if truth is None:
                continue
            spot = dict(truth)
            spot["sort_order"] = order
            spot["note"] = spots_map.get((number, order), "") or truth.get("note", "")
            kept.append(spot)
        assembled.append(
            {
                "day_number": number,
                "date": route.get("date", ""),
                "note": days_map.get((number,), ""),
                "spots": kept,
            }
        )
    return assembled


# ══════════════════════════════════════════════════════════════════
# 地理计算
# ══════════════════════════════════════════════════════════════════

_EARTH_R = 6371.0  # 地球半径，公里
Coord = tuple[float, float]


def _km(a: Coord, b: Coord) -> float:
    """两点间的球面距离（公里）。haversine 公式，够精确也够快。"""
    lat1, lng1 = math.radians(a[0]), math.radians(a[1])
    lat2, lng2 = math.radians(b[0]), math.radians(b[1])
    dlat = lat2 - lat1
    dlng = lng2 - lng1
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlng / 2) ** 2
    return 2 * _EARTH_R * math.asin(min(1.0, math.sqrt(h)))


def _same_name(a: str, b: str) -> bool:
    """两个景点名是不是同一处地方（"故宫博物院" vs "故宫博物院-西北角楼"）。

    高德会把一个景区拆成很多子点返回，严格比字符串认不出来，
    两天里就出现"又去了一遍故宫"。互相包含就算同一处。
    """
    if not a or not b:
        return False
    return (len(a) >= 2 and a in b) or (len(b) >= 2 and b in a)


def _name_in(name: str, others: set[str]) -> bool:
    """这个名字是不是和集合里的某个名字指同一处（含子点互含）。"""
    return any(_same_name(name, other) for other in others)


def _requirements_from_row(row: dict[str, Any]) -> TripRequirements:
    """把 trips 表的一行还原成需求单。

    为什么放在这里：只有后台整理任务要用它 —— 库里需求是拆成列的，
    这里按 core/types.py 的字段名原样搬回去，不另起一套命名。
    """
    return {
        "destination": row["destination"],
        "start_date": row["start_date"],
        "end_date": row["end_date"],
        "pace": row["pace"],
        "styles": list(row.get("styles") or []),
        "special_requirements": row.get("special_requirements", ""),
    }
