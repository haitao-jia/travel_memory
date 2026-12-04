"""app/services/planning/plan/nodes.py —— 5 个业务节点

按执行顺序：需求提取 → 并行取数 → 路线编排 → 补景点细节 → 生成行程。

改行程**不在这张图里**：图产出的行程还没落库、没有 trip_id 可写，能改却不能存。
改动由端点先落库、再挂后台整理（organize/），模型只碰被改的那一天。

依赖方向是单向的：nodes 依赖 shared 里的 state / support / tools，谁都不依赖 nodes，
所以图怎么连、从哪个入口调，都在 graph.py 里决定。
"""

from __future__ import annotations

import logging
from datetime import date, timedelta
from typing import Any, cast

from app.core.exceptions import InvalidInputError, PlanningFailedError
from app.core.types import SpotDict, TripRequirements
from app.services.planning.shared import io, prompts
from app.services.planning.shared.schemas import (
    PlanNotes,
    RouteResult,
)
from app.services.planning.shared.state import (
    _ENRICH_MIN_SCORE,
    _MAX_SPOTS_PER_DAY,
    _MAX_SPOTS_RELAXED,
    PlannerState,
)
from app.services.planning.shared.support import (
    _assemble_days,
    _days_between,
    _route_payload,
    _spot_from_attraction,
    _spot_index,
)

logger = logging.getLogger(__name__)


# ══════════════════════════════════════════════════════════════════
# 节点 1：需求提取
# ══════════════════════════════════════════════════════════════════


def _requirements_from_preset(preset: dict[str, Any]) -> TripRequirements:
    """表单字段 → 需求单；没填的项按"不限 / 正常"补齐。

    日期统一裁到天：表单精确到小时（2026-11-25T10:00），
    但行程按天排，TripRequirements 里只有日期。

    目的地和起止日期在这里就当门槛拦：页面表单有必填校验，但后端不只服务
    那一个入口（自检、命令行、直接 POST 都不带 preset）。缺值放任下去，
    会一直漏到 date.fromisoformat("") 才炸成 500，错误离现场太远。
    """
    destination = str(preset.get("destination") or "").strip()
    start_date = str(preset.get("start_date") or "")[:10]
    end_date = str(preset.get("end_date") or "")[:10]
    missing = [
        label
        for label, value in (
            ("目的地", destination),
            ("出发日期", start_date),
            ("返程日期", end_date),
        )
        if not value
    ]
    if missing:
        raise InvalidInputError(f"缺少必填项：{'、'.join(missing)}")
    # ISO 日期串可以直接比大小；倒挂放下去只会算出 0 天行程，排不出任何景点
    if start_date > end_date:
        raise InvalidInputError(f"返程日期 {end_date} 早于出发日期 {start_date}")

    return cast(
        TripRequirements,
        {
            "destination": destination,
            "start_date": start_date,
            "end_date": end_date,
            "pace": preset.get("pace") or "normal",
            "styles": list(preset.get("styles") or []),
            "special_requirements": str(preset.get("special_requirements") or ""),
        },
    )


async def _extract_requirements(state: PlannerState) -> dict[str, Any]:
    """P1：表单 → 需求单。

    只走表单直通：前端已经把目的地和起止日期做成必填，比模型从一句话里猜准，
    所以这里一次 LLM 都不调。

    没填全的入口（自检、命令行、直接 POST）由 _requirements_from_preset 抛 400
    报"缺少必填项"，而不是放任空值一路流到 date.fromisoformat 才炸。
    下游每个节点都要读需求单，缺字段会在很远的地方以奇怪的方式失败。
    """
    preset: dict[str, Any] = state.get("preset") or {}

    req = _requirements_from_preset(preset)
    logger.info(
        "需求来自表单直通（跳过 LLM）：%s %s~%s",
        req["destination"],
        req["start_date"],
        req["end_date"],
    )

    days = _days_between(req["start_date"], req["end_date"])
    logger.info("需求解析完成：%s %d 天", req["destination"], days)
    return {"requirements": req}


# ══════════════════════════════════════════════════════════════════
# 节点 2：并行取外部信息
# ══════════════════════════════════════════════════════════════════

# 候选要"够用"，不是"刚好够"：旧版一页 25 条、按天数截到 10~20 条，
# 刚好等于 days×4 —— 编排挑一轮、锚点填充还要按片区挑，第 3 天之后就没货了。
_CANDIDATE_PAGE_SIZE = 20  # search_attractions 的 limit 上限，每页按 rating 取前 20
_CANDIDATE_PAGES_MAX = 4  # 高德 place/text 只允许翻到第 4 页
_CANDIDATE_PER_DAY = 8  # 每天备 8 个候选 = 2 × 每天上限 4，给编排挑点和补位留余量
_CANDIDATE_MIN = 24  # 再短的行程也备 24 个，1~2 天同样要有得挑


def _candidate_pages(days: int) -> int:
    """翻几页够用：每页过滤后大约 20 个可用点，3 天 2 页、5 天 3 页、7 天以上 4 页。"""
    return min(_CANDIDATE_PAGES_MAX, max(2, (days + 1) // 2))


def _candidate_cap(days: int) -> int:
    """合并后最多留几个候选：留太多 prompt 塞不下，留太少后面几天没货。"""
    return max(_CANDIDATE_MIN, days * _CANDIDATE_PER_DAY)


def _rating_of(item: dict[str, Any]) -> float:
    """候选排序用的口碑分。高德偶尔给字符串、偶尔不给，一律按 0 处理。"""
    try:
        return float(item.get("rating") or 0)
    except (TypeError, ValueError):
        return 0.0


async def _gather_info(state: PlannerState) -> dict[str, Any]:
    """一次并行查天气 + 景点（景点按页分多路发）。

    攻略细节也不在这里查：那时还没有景点名单，
    拿整句话去查只能捞回泛泛段落，见 _enrich_spots。

    为什么一次把多页都发出去：翻页是"要更多候选"的唯一手段，
    一页 25 条原始 POI 过滤后只够排两三天。串行翻页要等 4 个来回，
    一次性并行发出去，总耗时仍约等于最慢的那一路。

    为什么允许部分失败：天气查不到不该拦住建行程，只记警告日志
    （错误同时带进景点全空的异常上下文），不向上抛。
    """
    req = state["requirements"]
    city = req["destination"]
    days = _days_between(req["start_date"], req["end_date"])

    pages = _candidate_pages(days)
    cap = _candidate_cap(days)
    calls: list[tuple[str, str, dict[str, Any]]] = [
        ("weather", "get_forecast", {"city": city, "start_date": req["start_date"], "days": days}),
    ]
    # 每页都要一份：高德一页 25 条里几乎全挤在市中心同一片区，
    # 只翻第一页等于"只认识市中心"，后面几天想补别的片区就没货。
    calls.extend(
        (
            "attraction",
            "search_attractions",
            {"city": city, "limit": _CANDIDATE_PAGE_SIZE, "page_num": page},
        )
        for page in range(1, pages + 1)
    )

    results = await io.fetch(calls)

    weather: dict[str, Any] = {}
    raw_items: list[dict[str, Any]] = []
    errors: list[str] = []
    for result in results:
        # 同一个 server 现在会发多路（每页一路），不能再按 server 名当字典键存，
        # 否则后一页会把前一页覆盖掉。
        server = str(result.get("server", ""))
        if not result.get("ok"):
            errors.append(f"{server}: {result.get('error')}")
            logger.warning("取数失败 %s：%s", server, result.get("error"))
            continue
        data = result.get("data")
        if server == "weather":
            weather = data if isinstance(data, dict) else {}
            continue
        if server != "attraction" or not isinstance(data, dict):
            continue
        for item in data.get("items") or []:
            if isinstance(item, dict) and item.get("name"):
                raw_items.append(item)

    if not raw_items:
        raise PlanningFailedError(
            f"{city} 没查到可用景点，无法排行程",
            context={"errors": errors, "destination": city, "pages": pages},
        )

    # 跨页必有重复（每页都按 rating 排序，热门前几名每页都在）。同名留评分高的那条。
    best: dict[str, dict[str, Any]] = {}
    for item in raw_items:
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        if name not in best or _rating_of(item) > _rating_of(best[name]):
            best[name] = item

    ordered = sorted(best.values(), key=_rating_of, reverse=True)[:cap]
    candidates = [_spot_from_attraction(item, idx) for idx, item in enumerate(ordered)]
    logger.info(
        "候选景点：翻 %d 页取回 %d 条原始 POI → 同名去重 %d 个 → 按评分保留 %d 个（上限 %d）",
        pages,
        len(raw_items),
        len(best),
        len(candidates),
        cap,
    )

    return {
        "weather": weather,
        "candidates": candidates,
    }


# ══════════════════════════════════════════════════════════════════
# 节点 3：路线编排
# ══════════════════════════════════════════════════════════════════


def _cap_for(pace: str) -> int:
    """节奏决定每天最多几个景点。宽松游少一个，免得排满还叫"松"。"""
    return _MAX_SPOTS_RELAXED if pace == "relaxed" else _MAX_SPOTS_PER_DAY


def _normalize_routes(
    routes: list[dict[str, Any]],
    spots: list[SpotDict],
    days: int,
) -> list[dict[str, Any]]:
    """把模型输出整理成 P4 需要的标准形状：固定 days 天、补 date 占位、滤掉不在候选的名字。

    它不判对错——"不在候选 / 超上限 / 精确重名"已在 _routes_sane 拦过并走重试。
    这里只做两件必须做的事：把形状补齐（模型只给 day_number/spot_names/reason），
    以及守住 _route_payload 的 KeyError（名字不在候选时 dict(index[name]) 会炸）。
    """
    index = _spot_index(spots)
    cleaned: list[dict[str, Any]] = []

    for day_idx in range(days):
        source = routes[day_idx] if day_idx < len(routes) else {}
        names: list[str] = []
        for name in source.get("spot_names") or []:
            name = str(name)
            if name in index:  # 守住 _route_payload 的 KeyError
                names.append(name)
        cleaned.append(
            {
                "day_number": day_idx + 1,
                "date": "",
                "spot_names": names,
                "reason": str(source.get("reason", "")),
            }
        )
    return cleaned


def _routes_sane(
    routes: list[dict[str, Any]], index: dict[str, SpotDict], cap: int
) -> tuple[bool, list[str]]:
    """校验模型排布。返回 (是否合格, 问题列表)。

    刻意不短路：把所有问题一次收集齐，让模型一次收到全部反馈，
    而不是修一个撞下一个。空天不在这里判（它是软失败，由调用方处理）。
    """
    declared = sum(len(r.get("spot_names") or []) for r in routes)
    if not declared:
        return False, ["一个景点都没排"]

    problems: list[str] = []

    # ① 名字不在候选：只要有一个就列出来，不再用"过半才报"的宽松阈值
    unknown = [
        n for r in routes for n in (r.get("spot_names") or []) if n not in index
    ]
    if unknown:
        problems.append(f"{len(unknown)} 个名字不在候选清单里：{'、'.join(unknown)}")

    # ② 每天不超过 cap
    for r in routes:
        names = r.get("spot_names") or []
        if len(names) > cap:
            problems.append(
                f"第 {r.get('day_number')} 天排了 {len(names)} 个点，超过上限 {cap} 个"
            )

    # ③ 精确同名重复（父子/别名属语义判断，代码判不准，交给 prompt）
    seen_names: set[str] = set()
    for r in routes:
        for name in r.get("spot_names") or []:
            if name in seen_names:
                problems.append(f"「{name}」重复排了（同一处只该出现一次）")
                break
            seen_names.add(name)

    return (not problems), problems


_MAX_ROUTE_ATTEMPTS = 3
"""路线编排最多尝试几次：首次 + 最多两次带反馈的重新生成。"""


def _route_feedback(issues: list[str]) -> str:
    """把上一轮的全部问题拼成一条反馈，让模型一次看到所有不合格项。"""
    return (
        "刚才这版排布有几处不合格：\n"
        + "\n".join(f"- {p}" for p in issues)
        + "\n请重新输出完整的逐日安排 JSON：days 条数不变，"
        "spot_names 只能原样取候选清单里的名字，每天不超过上限、不重复排同一处。"
    )


async def _route_plan(state: PlannerState) -> dict[str, Any]:
    """P3：从候选里挑出要去的点，再分到每一天。

    分工：模型负责"挑哪些、哪几个点合适放一起"（它懂语义，比如西湖和灵隐寺都在西湖区），
    代码只做两件事：校验名单能不能对上候选（对不上就带着问题再问一次模型），
    以及把模型输出整理成 P4 需要的标准形状。

    最多尝试 _MAX_ROUTE_ATTEMPTS 次，每轮把上一轮的全部问题一次反馈给模型。
    重试用尽仍有硬问题（不在候选 / 超上限 / 精确重名）就抛错；
    只剩空天则按"宁少勿多"照单交付，不抛错。
    """
    req = state["requirements"]
    spots = state.get("candidates", [])
    days = _days_between(req["start_date"], req["end_date"])

    # 评分覆盖率进日志：高德有时不给分（business 里没有 rating），
    # 提示词里写的是"没有 rating = 未知"，得能看到到底有多少个是未知，
    # 否则模型挑点质量的波动查不出原因。
    rated = sum(1 for spot in spots if float(spot.get("rating") or 0.0) > 0)
    logger.info("候选 %d 个交给编排模型自己挑，其中 %d 个带评分", len(spots), rated)

    messages = prompts.build_route_messages(
        req, spots, days=days, preset=state.get("preset")
    )
    index = _spot_index(spots)
    cap = _cap_for(req["pace"])

    raw_routes: list[dict[str, Any]] = []
    issues: list[str] = []
    ok = False

    for attempt in range(1, _MAX_ROUTE_ATTEMPTS + 1):
        if attempt > 1:
            messages = messages + [
                {"role": "user", "content": _route_feedback(issues)}
            ]
        result = cast(RouteResult, await io.structured(messages, RouteResult))
        raw_routes = [day.model_dump() for day in result.days]

        ok, problems = _routes_sane(raw_routes, index, cap)
        empty = [
            int(r.get("day_number") or 0)
            for r in raw_routes
            if not r.get("spot_names")
        ]
        issues = list(problems)
        if empty:
            issues.append(f"第 {'、'.join(map(str, empty))} 天没有排入任何景点")

        if ok and not empty:
            logger.info("路线校验通过（第 %d/%d 次）", attempt, _MAX_ROUTE_ATTEMPTS)
            break
        logger.warning(
            "第 %d/%d 次路线校验不通过（%s）",
            attempt,
            _MAX_ROUTE_ATTEMPTS,
            "；".join(issues),
        )
    else:
        if not ok:
            raise PlanningFailedError(
                f"路线编排 {_MAX_ROUTE_ATTEMPTS} 次都未通过校验：{'；'.join(issues)}",
                context={"destination": req["destination"]},
            )
        logger.info("空天始终没补上，照单交付自由活动（共 %d 次尝试）", _MAX_ROUTE_ATTEMPTS)

    routes = _normalize_routes(raw_routes, spots, days)
    start = date.fromisoformat(req["start_date"])
    for route in routes:
        route["date"] = (
            start + timedelta(days=int(route["day_number"]) - 1)
        ).isoformat()

    logger.info(
        "路线编排完成：%d 天，共 %d 个景点",
        days,
        len({n for r in routes for n in r["spot_names"]}),
    )
    return {"routes": routes}


# ══════════════════════════════════════════════════════════════════
# 节点 3.5：按景点名补细节（RAG 后置）
# ══════════════════════════════════════════════════════════════════


def _route_spot_names(routes: list[dict[str, Any]]) -> list[str]:
    """把逐日名单里的景点名去重成一个扁平列表（保持第一次出现的顺序）。"""
    names: list[str] = []
    for route in routes:
        for name in route.get("spot_names", []):
            if name and name not in names:
                names.append(name)
    return names


async def _enrich_spots(state: PlannerState) -> dict[str, Any]:
    """拿排好的景点名逐条查攻略库，把细节补进 state["details"]。

    现在名单已经定了，一个名字查一条，一条对一条，谁都能追溯到出处。

    为什么取 top_k=3 再按名字挑：向量检索会串门——"陈家祠堂"查到"陈家祠"是同一处，
    但"沙湾古镇"也可能撞上"沙面"。多取几条再按名字互含来认，比盲取第一条安全。
    为什么允许整批空：库里目前只有 47 条广州景点，没覆盖到的查不到就当天没细节，
    不影响行程成立。
    """
    if not state.get("use_rag", True):
        return {"details": {}}

    city = state["requirements"]["destination"]
    names = _route_spot_names(state.get("routes", []))
    if not names:
        return {"details": {}}

    calls: list[tuple[str, str, dict[str, Any]]] = [
        (
            "guide_rag",
            "search_guides",
            {"city": city, "question": name, "top_k": 3, "min_score": _ENRICH_MIN_SCORE},
        )
        for name in names
    ]
    results = await io.fetch(calls)

    details: dict[str, dict[str, Any]] = {}
    # MCP 可能少返回几条（子进程中途退出），少的那几个当没查到，
    # 不用 strict=True 把整批拖进 ValueError
    for name, result in zip(names, results):
        if not result.get("ok"):
            logger.warning("攻略库查询失败「%s」：%s", name, result.get("error"))
            continue
        data = result.get("data")
        if not isinstance(data, dict):
            continue
        items = data.get("items") or []

        # 向量检索会串门：高德叫"陈家祠堂"、库里叫"陈家祠"，这是同一处；
        # 但"沙湾古镇"也可能撞上"沙面"。只认名字互含的那条，否则宁可不补。
        for hit in items:
            if not isinstance(hit, dict):
                continue
            got = str(hit.get("spot_name") or "").strip()
            if got and (got in name or name in got):
                details[name] = {
                    "intro": str(hit.get("text") or "").strip(),
                    "ticket": str(hit.get("ticket") or "").strip(),
                    "hours": str(hit.get("hours") or "").strip(),
                    "score": float(hit.get("score") or 0),
                }
                break

    logger.info("景点细节补充：%d/%d 个查到", len(details), len(names))
    return {"details": details}


# ══════════════════════════════════════════════════════════════════
# 节点 4：生成逐日行程
# ══════════════════════════════════════════════════════════════════

async def _generate_plan(state: PlannerState) -> dict[str, Any]:
    """P4：只让模型写文案，结构从 P3 的 routes 合成。

    模型不再输出 days/spots：景点、顺序、坐标、时长全部来自候选与 P3 的产物，
    它只交 day_notes / spot_notes。这样它写错最多丢一句描述，行程骨架不会坏。
    见 support._assemble_days。
    """
    req = state["requirements"]
    spots = state.get("candidates", [])
    routes = state.get("routes", [])
    days = _days_between(req["start_date"], req["end_date"])

    messages = prompts.build_generate_messages(
        req,
        _route_payload(routes, spots),
        weather=state.get("weather") or None,
        details=state.get("details") or None,
    )
    notes = cast(PlanNotes, await io.structured(messages, PlanNotes))
    assembled = _assemble_days(routes, spots, notes.day_notes, notes.spot_notes)

    # P3 的 _normalize_routes 已把条数固定成 days 天，这里是断言而不是兜底：
    # 将来谁改了 P3 的形状，这行会第一时间炸，而不是让"4 天行程存成 3 天"。
    if len(assembled) != days:
        raise PlanningFailedError(
            f"合成后的行程天数（{len(assembled)}）与需求（{days} 天）不一致",
            context={"destination": req["destination"]},
        )
    logger.info("行程生成完成：%d 天 / %d 个景点", days, sum(len(d["spots"]) for d in assembled))
    return {"days": assembled, "summary": notes.summary}
