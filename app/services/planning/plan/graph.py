"""app/services/planning/plan/graph.py —— 行程规划 Agent（图装配与对外入口）

这个文件已经拆薄，只留三件事：
  1. 把 5 个节点连成图（_build_graph）
  2. 对外一个函数：plan
  3. 命令行自检入口（--selfcheck）

同目录下的同伴：
  nodes.py     5 个业务节点
  ../shared/   底座：PlannerState、几何与转换、提示词、意图识别、MCP 封装
  ../organize/ 删/加景点之后的后台整理，只碰被改的那一天
  ../../tests/selfcheck_planning.py 假实现 + 全链路断言

== 整条流程 ==

    START
      │
    extract_requirements   P1：表单直通 → 需求单（不走 LLM，缺必填项报 400）
      │
    gather_info            MCP 并行查：天气 / 景点
      │
    route_plan             P3：从候选里挑哪几个（风格优先）+ 按位置分组 + 先后顺序
      │
    enrich_spots           按排好的景点名逐条查攻略库，补介绍/门票/开放时间
      │
    generate_plan          P4：只写文案；结构（景点/顺序/坐标/时长）由代码从 P3 合成
      │
     END                  一次调用跑完，没有中断点

== 两个必须知道的实现细节 ==

1. **P4 不再碰结构。**
   景点、顺序、坐标、时长全部由代码从 P3 的 routes + 候选合成
   （support._assemble_days），P4 只输出 day_notes / spot_notes 两本文案。
   模型写错最多丢一句描述，不可能多一个点、少一个点或错位——
   这是"模型负责文字，代码负责事实"的分界线。

2. **改行程不在图里。**
   图产出的行程还没落库、没有 trip_id 可写；能改却不能存。
   所以删/加景点走端点落库 + 后台整理（organize/），图里没有这类节点。

== 边界（故意不做的事）==

- **不落库**：plan() 只返回行程数据，写 trips/day_plans/spots 交给
  api/v1/endpoints/planning.py。Agent 保持纯函数式，好测也好重跑。
- **不 import 任何 MCP server**：只通过 client.py 走协议。同进程 import server
  会共享 GIL，并行变排队，也堵死以后换远程 server 的路。

自检（不发网络请求，LLM 与 MCP 都被替换成假实现）：
    python -m tests.selfcheck_planning
"""

from __future__ import annotations

import argparse
import hashlib
import logging
from datetime import date
from typing import Any, cast

from langgraph.graph import END, START, StateGraph

from app.services.planning.plan.nodes import (
    _enrich_spots,
    _extract_requirements,
    _gather_info,
    _generate_plan,
    _route_plan,
)
from app.services.planning.shared.state import PlannerState, PlanPreview
from app.services.planning.shared.support import (
    _today_iso,
)

logger = logging.getLogger(__name__)


# ══════════════════════════════════════════════════════════════════
# 建图
# ══════════════════════════════════════════════════════════════════
def _build_graph() -> Any:
    """5 个业务节点，一条直线，没有中断点。"""
    builder = StateGraph(PlannerState)
    builder.add_node("extract_requirements", _extract_requirements)
    builder.add_node("gather_info", _gather_info)
    builder.add_node("route_plan", _route_plan)
    builder.add_node("enrich_spots", _enrich_spots)
    builder.add_node("generate_plan", _generate_plan)

    builder.add_edge(START, "extract_requirements")
    builder.add_edge("extract_requirements", "gather_info")
    builder.add_edge("gather_info", "route_plan")
    builder.add_edge("route_plan", "enrich_spots")
    builder.add_edge("enrich_spots", "generate_plan")
    builder.add_edge("generate_plan", END)
    return builder.compile()


_GRAPH: Any = _build_graph()


# ══════════════════════════════════════════════════════════════════
# 对外入口
# ══════════════════════════════════════════════════════════════════


def _preview(state: dict[str, Any], thread_id: str) -> PlanPreview:
    """从图状态里挑出对外要展示的部分。"""
    return {
        "thread_id": thread_id,
        "status": "done",
        "requirements": state.get("requirements", {}),
        "weather": state.get("weather", {}),
        "days": state.get("days", []),
        "summary": state.get("summary", ""),
    }


async def plan(
    user_input: str,
    *,
    today: str | None = None,
    use_rag: bool = True,
    preset: dict[str, Any] | None = None,
    thread_id: str | None = None,
) -> PlanPreview:
    """生成一版完整行程。

    一次调用跑完整条流水线，直接返回最终结果（status=done）。
    想改行程请删/加景点 —— 端点落库后会挂后台整理这一天。

    参数：
        user_input  用户原话
        today       今天日期（测试用；不传取系统日期）
        use_rag     是否让 guide_rag 检索攻略（离线/省内存时可关）
        preset      前端表单已经填好的结构化需求。目的地/出发日/返程日
                    三项必填，缺任一项直接报 400（P1 不再让模型猜）
        thread_id   会话 id，不传自动生成。只作为对外标识返回，
                    图不需要跨请求续跑（已经没有中断点）
    """
    tid = (
        thread_id
        or f"plan-{date.today().isoformat()}-{hashlib.md5(user_input.encode()).hexdigest()[:8]}"
    )
    initial: PlannerState = {
        "today": _today_iso(today),
        "use_rag": use_rag,
        "preset": preset or {},
    }
    config = {"configurable": {"thread_id": tid}}
    result = await _GRAPH.ainvoke(initial, config)
    return _preview(cast(dict[str, Any], result), tid)


def main() -> int:
    parser = argparse.ArgumentParser(description="行程规划 Agent 自检")
    parser.add_argument("--selfcheck", action="store_true", help="用假 LLM/MCP 跑通整张图")
    args = parser.parse_args()
    if args.selfcheck:
        print("自检入口已移到：python -m tests.selfcheck_planning")
        return 0
    print("用法：python -m app.services.planning.plan.graph")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
