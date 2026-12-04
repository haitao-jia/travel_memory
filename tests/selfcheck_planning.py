"""tests/selfcheck_planning.py —— 自检：假 LLM + 假 MCP 跑通整张图

测试代码不和生产代码住一起，所以从 agent.py 拆了出来。
跑法：python -m tests.selfcheck_planning

它做的事：把 io.structured / io.fetch 换成假实现，
然后用真实图（真实节点、无中断）跑 4 条断言：
出草稿 → 结构合成 → 编排 → 再跑一次。
"""

from __future__ import annotations

import json
from typing import Any

from app.infrastructure.llm.deepseek import Message
from app.services.planning.plan.graph import plan
from app.services.planning.shared import io, prompts
from app.services.planning.shared.schemas import (
    PlanNotes,
    RouteResult,
)
from app.services.planning.shared.support import _spot_from_attraction

# ══════════════════════════════════════════════════════════════════
# 自检（LLM 与 MCP 全部替换成假实现，不发任何网络请求）
# ══════════════════════════════════════════════════════════════════


def _fake_attractions() -> dict[str, Any]:
    """造 5 个杭州景点：含 1 个贵的、2 个超长时的，用来验证"候选不会被提前删掉一个"。

    形状按 attraction.py 的 Attraction 来（含真实经纬度）：
    坐标不是摆设，路线聚类和地图都靠它。
    """
    raw = [
        {
            "name": "西湖",
            "city": "杭州",
            "category": "自然风光",
            "ticket": 0,
            "duration_hours": 3.0,
            "area": "西湖区",
            "lat": 30.2458,
            "lng": 120.1500,
            "rating": 4.9,
            "tags": ["5A景区"],
            "tips": "环湖免费",
        },
        {
            "name": "灵隐寺",
            "city": "杭州",
            "category": "历史文化",
            "ticket": 45,
            "duration_hours": 2.0,
            "area": "西湖区",
            "lat": 30.2408,
            "lng": 120.0992,
            "rating": 4.7,
            "tags": ["寺庙"],
            "tips": "要爬坡",
        },
        {
            "name": "宋城",
            "city": "杭州",
            "category": "主题乐园",
            "ticket": 320,
            "duration_hours": 4.0,
            "area": "之江区",
            "lat": 30.1723,
            "lng": 120.0920,
            "rating": 4.5,
            "tags": ["4A景区"],
            "tips": "演出必看",
        },
        {
            "name": "西溪湿地",
            "city": "杭州",
            "category": "自然风光",
            "ticket": 80,
            "duration_hours": 3.5,
            "area": "西湖区",
            "lat": 30.2702,
            "lng": 120.0688,
            "rating": 4.6,
            "tags": ["5A景区"],
            "tips": "摇橹船",
        },
        {
            "name": "京杭大运河",
            "city": "杭州",
            "category": "城市地标",
            "ticket": 0,
            "duration_hours": 1.5,
            "area": "拱墅区",
            "lat": 30.3105,
            "lng": 120.1421,
            "rating": 4.4,
            "tags": ["世界遗产"],
            "tips": "夜游好看",
        },
    ]
    return {"city": "杭州", "total": len(raw), "items": raw}


async def _fake_fetch(calls: list[tuple[str, str, dict[str, Any]]]) -> list[dict[str, Any]]:
    """假的 MCP：按 server 名返回固定数据，形状与真实返回一致。"""
    results: list[dict[str, Any]] = []
    for server, tool, args in calls:
        if server == "attraction":
            data = _fake_attractions()
        elif server == "weather":
            data = {"city": args["city"], "days": [{"condition": "晴", "temp_low": 12}]}
        elif server == "guide_rag":
            data = {
                "items": [
                    {
                        "text": f"{args['question']}清晨人最少",
                        "score": 0.58,
                        "city": args["city"],
                        "spot_name": args["question"],
                        "ticket": "免费",
                        "hours": "06:00-18:00",
                    }
                ]
            }
        else:
            data = {}
        results.append(
            {
                "ok": True,
                "server": server,
                "tool": tool,
                "data": data,
                "error": None,
                "elapsed_ms": 1,
            }
        )
    return results


async def _fake_structured(messages: list[Message], schema: type[Any]) -> Any:
    """假的 LLM：按目标 schema 造合规输出，用来验证图的接线而不是模型质量。"""
    if schema is RouteResult:
        return RouteResult.model_validate(
            {
                "days": [
                    {"day_number": 1, "spot_names": ["西湖", "灵隐寺"]},
                    {"day_number": 2, "spot_names": ["京杭大运河"]},
                    {"day_number": 3, "spot_names": []},
                ],
                "note": "按区聚类",
            }
        )
    if schema is PlanNotes:
        # 真实链路里 P4 只交两本文案，结构由 _assemble_days 从 routes 合成。
        # 这里照 payload 里的 key 编一份，验证的是"文案能挂回正确位置"。
        payload = json.loads(messages[1]["content"])
        routes = payload["逐日安排"]
        day_notes = {str(route["day_number"]): "模型写的当天文案" for route in routes}
        spot_notes = {
            str(spot["key"]): "模型写的文案"
            for route in routes
            for spot in route["spots"]
        }
        return PlanNotes.model_validate(
            {"day_notes": day_notes, "spot_notes": spot_notes, "summary": "三天两晚逛西湖"}
        )
    raise AssertionError(f"没预期的 schema：{schema}")


async def run_selfcheck() -> int:
    """用假 LLM + 假 MCP 跑完整生成流程：出最终行程 → 候选全进编排 → 再跑一次。"""
    io.structured = _fake_structured
    io.fetch = _fake_fetch

    print("[1] 一次出最终行程：status=done，且 3 天都有日期")
    # P1 只走表单直通，自检没有页面表单，得把同一份需求当 preset 递进去。
    preset = {
        "destination": "杭州",
        "start_date": "2026-12-01T09:00:00",
        "end_date": "2026-12-03T18:00:00",
    }
    first = await plan("12 月初去杭州玩三天", use_rag=True, preset=preset)
    assert first["status"] == "done", first["status"]
    assert len(first["days"]) == 3, len(first["days"])
    assert [d["date"] for d in first["days"]] == ["2026-12-01", "2026-12-02", "2026-12-03"]
    assert first["requirements"]["destination"] == "杭州"
    print(f"   OK 3 天 / thread={first['thread_id'][:12]}")

    print("[2] 候选不再被前置过滤：5 个全部进编排提示词，由编排模型自己挑")
    req = first["requirements"]
    sample = [
        _spot_from_attraction(item, idx)
        for idx, item in enumerate(_fake_attractions()["items"])
    ]
    assert len(sample) == 5, len(sample)
    # 编排提示词里应当出现全部候选：没有中间层替模型先删掉几个
    payload = json.loads(prompts.build_route_messages(req, sample, days=3)[1]["content"])
    assert len(payload["候选景点"]) == 5, len(payload["候选景点"])
    names = {s["name"] for d in first["days"] for s in d["spots"]}
    assert names <= {"西湖", "灵隐寺", "京杭大运河"}, names
    print(f"   OK 5 个候选全部进编排，模型自己挑了 {len(names)} 个：{sorted(names)}")

    print("[3] 坐标只来自候选：P4 已经不再输出坐标，没有污染的机会")
    lat_values = {s["lat"] for d in first["days"] for s in d["spots"]}
    assert lat_values != {30.2}, lat_values
    assert all(29 < v < 31 for v in lat_values), lat_values
    print(f"   OK 回填后纬度：{sorted(lat_values)}")

    print("[4] 再跑一次：plan() 单次调用就出最终结果，没有中断")
    second = await plan("再来一版", thread_id="selfcheck-accept", preset=preset)
    assert second["status"] == "done", second["status"]
    assert "__interrupt__" not in second
    print("   OK 单次调用即完成")

    print(
        "\n自检全部通过：出草稿 → 结构合成 → 全部候选进编排 → 再跑一次，"
        "全部跑通（未发一次网络请求）。"
    )
    return 0


if __name__ == "__main__":
    import asyncio
    import sys

    sys.exit(asyncio.run(run_selfcheck()))
