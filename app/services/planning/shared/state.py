"""app/services/planning/shared/state.py —— 图的状态与对外预览形状

两个 TypedDict 就是这张图的接口约定：节点读什么、写什么全在这里。
单独放一个文件的原因：所有节点都要 import 它，它谁都不 import，
所以永远不会造成循环依赖。
"""

from __future__ import annotations

from typing import Any, Literal, TypedDict

from app.core.types import DayPlanDict, SpotDict, TripRequirements

# ══════════════════════════════════════════════════════════════════
# 常量
# ══════════════════════════════════════════════════════════════════
# 每天景点上限：架构规定 ≤4；relaxed 再压到 3
_MAX_SPOTS_PER_DAY = 4
_MAX_SPOTS_RELAXED = 3
# 按景点名查细节时的相似度下限：名字直查一般 0.33~0.55，
# 默认的 0.45 会把"沙面"这类短名挡掉（实测 0.337），所以放到 0.30
_ENRICH_MIN_SCORE = 0.30


# ══════════════════════════════════════════════════════════════════
# State：节点之间传递的全部数据
class PlannerState(TypedDict, total=False):
    """图的状态。total=False 是因为节点只返回自己改动的那几个键。

    LangGraph 的约定：节点函数返回一个 dict，框架把它 merge 进当前状态。
    所以每个节点只写自己产出的字段，读其它字段用 state.get(...)。
    """

    # 输入
    today: str
    use_rag: bool
    # 表单直通：前端已经填好的结构化需求。
    # 目的地 / 出发日 / 返程日三项是硬门槛，缺任一项 P1 直接报 400。
    preset: dict[str, Any]

    # extract_requirements 产出
    requirements: TripRequirements

    # gather_info 产出：天气原样存，以及转好形状的候选景点池
    weather: dict[str, Any]

    # enrich_spots 产出：景点名 → 细节（介绍 / 门票 / 开放时间 / 匹配分）
    details: dict[str, dict[str, Any]]

    # route / generate 产出
    candidates: list[SpotDict]
    routes: list[dict[str, Any]]
    days: list[DayPlanDict]
    summary: str


class PlanPreview(TypedDict):
    """对外返回的一版行程。"""

    thread_id: str
    status: Literal["done"]
    requirements: TripRequirements
    weather: dict[str, Any]
    days: list[DayPlanDict]
    summary: str
