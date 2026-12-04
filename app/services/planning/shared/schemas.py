"""app/services/planning/shared/schemas.py —— 规划模块内部的「LLM 输出契约」

== 这个文件干什么 ==

prompts.py 用文字告诉模型"你要输出什么"，这个文件用代码把同一件事再写一遍，
并且**校验**它。两者是一对：prompts.py 里 P3/P4 的输出 JSON 长什么样，
这里就有一个同名同字段的模型。

    P1 表单直通，不调模型 → 这里没有对应模型
    P3 → RouteResult         （days[day_number, spot_names, reason] / note）
    P4 → PlanNotes           （day_notes / spot_notes / summary，不输出结构）

== 为什么不写在节点文件里 ==

1. 谁的契约谁保管：这些模型只在 planning 内部流通，api 层不需要知道 RouteResult。
2. nodes.py 光节点逻辑就有 500 行上下，模型再进去会到 700 行。
3. 写单测时 import 这个文件不会连带拉起 langgraph / MCP Client。

== 为什么不叫 models.py ==

app/infrastructure/db/models.py 是 SQLAlchemy 的 ORM 表定义，
两个 models.py 放在同一个项目里，三个月后自己都分不清。

== 和 api/v1/schemas.py 的区别（别合并）==

    api/v1/schemas.py      HTTP 门面，字段给前端看，有 id / created_at
    本文件                 LLM I/O 契约，字段给模型看，绝不能有 id
                          （模型自己编个 id=1，落库直接撞主键）

依赖方向是 presentation → api → services → infrastructure，
services 不许反过来 import api 的模型，所以两层各自维护自己的形状。

== 一个容易被忽略的好处 ==

chat_structured 会把 model_json_schema() 整个 dump 进 system 提示词
（deepseek.py 的 _json_instruction）。也就是说下面每个 Field(description=...)
的文字，模型是真的会读到的——业务语义写在这里，等于多了一处改 prompt 的入口。

== 一处校验是"prompt 说了但没人拦"的地方 ==

    RouteResult    天数必须 1..N 连续       → 防"6 天行程排成 5 天"

prompt 里写了规则，模型仍可能违反；校验放在这里，违反时 chat_structured
会自动把错误回喂给模型让它改一次（deepseek.py 的 repair 逻辑）。

P4 的 PlanNotes 没有结构可校验：它只写文案，坐标/时长/顺序/天数
全部由代码从 P3 的 routes 合成，模型没有机会改坏行程骨架。

自检：python -m app.services.planning.shared.schemas --selfcheck
"""

from __future__ import annotations

import argparse
from typing import Any, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator


# ══════════════════════════════════════════════════════════════════
# 公共基类：一律禁止多余字段
# ══════════════════════════════════════════════════════════════════
class _StrictModel(BaseModel):
    """所有 LLM 输出模型的共同底座。

    extra="forbid"：模型爱"顺手多给一个字段"（比如自己加个 id、total_price），
    这里直接判它不合法，让 chat_structured 回炉一次。
    宽松（ignore）会让多余字段静默丢掉，问题拖到落库才暴露，更难查。
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


# ══════════════════════════════════════════════════════════════════
# P3 · 路线编排
# ══════════════════════════════════════════════════════════════════
class DayRoute(_StrictModel):
    """某一天准备去哪几个景点（还没补文案，只有名字和顺序）。"""

    day_number: int = Field(ge=1, description="第几天，从 1 开始")
    spot_names: list[str] = Field(default_factory=list, description="当天景点名，按游玩顺序")
    reason: str = Field(default="", description="为什么这几个放一起")


class RouteResult(_StrictModel):
    """P3 的输出。"""

    days: list[DayRoute] = Field(default_factory=list)
    note: str = Field(default="", description="整体节奏说明")

    @model_validator(mode="after")
    def _check_days_sequential(self) -> Self:
        _require_days_sequential([d.day_number for d in self.days])
        return self


# ── 两个 Result 共用的校验与转换（以前是两份逐字相同的实现）─────────
def _require_days_sequential(numbers: list[int]) -> None:
    """"6 天行程排成 5 天"的拦截点。

    跳号、重号、天数少于声明都会在这里炸，而不是等到写 day_plans 表时
    才发现少了一天。现在只有 P3 的 RouteResult 用它——P4 不再输出结构了。
    """
    if not numbers:
        raise ValueError("days 不能为空")
    if sorted(numbers) != list(range(1, len(numbers) + 1)):
        raise ValueError(f"day_number 必须从 1 连续到 {len(numbers)}，实际是 {numbers}")


class PlanNotes(_StrictModel):
    """P4 的输出：只有文案，没有结构。

    为什么不再让模型输出 days/spots：P3 已经把"去哪几个、什么顺序"定死了，
    再让 P4 抄一遍坐标/时长/票价，等于用 45 次转录换 4 道事后校验，
    而且任何一次抄错都要靠代码回填兜。改成"模型只写文字、结构由代码合成"后，
    行程骨架不经过模型：它写错最多丢一句描述，不会伤行程本身。

    key 约定（用序号、不用景点名，免得模型又去"改写"名字）：
        day_notes["1"]    → 第 1 天整体提示
        spot_notes["1-0"] → 第 1 天第 0 个景点的提示，顺序与 P3 的 spot_names 一致
    """

    day_notes: dict[str, str] = Field(
        default_factory=dict,
        description='每天提示，key 是天序号，如 {"1": "上午到站，先放行李"}',
    )
    spot_notes: dict[str, str] = Field(
        default_factory=dict,
        description='每个景点的提示，key 是"天序号-当天第几个"，如 {"1-0": "带伞"}',
    )
    summary: str = Field(default="", description="整趟行程概括，两句话以内")

    @model_validator(mode="before")
    @classmethod
    def _tidy(cls, data: Any) -> Any:
        """把 null / 空白 / 非字符串的文案过滤掉。

        少一句文案只是那一段回落到候选原文，为它让整趟 500 不值得。
        """
        if not isinstance(data, dict):
            return data
        for key in ("day_notes", "spot_notes"):
            value = data.get(key)
            if not isinstance(value, dict):
                data[key] = {}
                continue
            data[key] = {
                str(k): v.strip()
                for k, v in value.items()
                if isinstance(v, str) and v.strip()
            }
        return data


# 自检
# ══════════════════════════════════════════════════════════════════
def _expect_fail(label: str, payload: dict[str, object], model: type[_StrictModel]) -> None:
    """断言这份 payload 会被拦下来，且错误信息能看。"""
    from pydantic import ValidationError

    try:
        model.model_validate(payload)
    except ValidationError as exc:
        first = exc.errors()[0]
        msg = str(first.get("msg", ""))[:70]
        print(f"   BLOCK {label}  → {msg}")
        return
    raise AssertionError(f"{label} 本该被拦下来，却通过了")


def _selfcheck() -> int:
    """无网络自检：只验证模型的校验能力，不发请求。"""
    print("[1] 该拦的要拦（2 个反例）")
    _expect_fail(
        "天数跳号",
        {"days": [{"day_number": 1}, {"day_number": 3}], "note": ""},
        RouteResult,
    )
    _expect_fail(
        "P4 还在按旧格式输出 days",
        {"days": [{"day_number": 1}], "summary": ""},
        PlanNotes,
    )

    print("[2] PlanNotes 正常样本 + 脏值过滤")
    notes = PlanNotes.model_validate(
        {
            "day_notes": {"1": "到站先放行李", "2": "全天在市内"},
            "spot_notes": {"1-0": "带伞", "1-1": "九点前到", "2-0": None},
            "summary": "三天两晚，主打西湖周边。",
        }
    )
    assert notes.day_notes["1"] == "到站先放行李"
    assert "2-0" not in notes.spot_notes, notes.spot_notes
    print(
        f"   OK    {len(notes.day_notes)} 天提示 / "
        f"{len(notes.spot_notes)} 个点提示，null 已过滤"
    )

    print("\n自检 2/2 通过：2 个反例全被拦，1 个正例能通过。")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="规划模块 LLM 输出契约自检")
    parser.add_argument("--selfcheck", action="store_true", help="跑校验能力自检（不发请求）")
    args = parser.parse_args()
    if args.selfcheck:
        return _selfcheck()
    print("用法：python -m app.services.planning.shared.schemas --selfcheck")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
