"""app/services/planning/shared/prompts.py —— 生成图的 2 份 Prompt 模板

== 这个文件干什么 ==

只放"话术"，不放流程。本文件只有 2 份模板，对应生成图里仅有的 2 个 LLM 节点：

    P1 需求提取   表单直通 → TripRequirements（不调模型，所以这里没有 P1 模板）
    P2 候选过滤   已改为代码做（同名去重 + 按评分排序 + 截断），不走 LLM
    P3 路线编排   需求 + 候选景点          → 每天放哪几个、什么顺序（ROUTE_SYSTEM）
    P4 行程生成   需求 + 逐日名单 + 外部信息 → 只写文案（GENERATE_SYSTEM）

== 为什么单独一层 ==

如果这些长字符串散在节点文件里，会出现三个问题：
    1. 改一句文案要翻上千行代码；
    2. 同一条规则（比如"每天最多 4 个景点"）在两处写得不一样；
    3. prompt 没法单独测——它只是流程里的一个字符串字面量。

所以这里的定位很硬：**只写常量、只拼 messages**。
不调 LLM、不读写文件、不碰数据库、不 import MCP。
真正的请求动作全部由 shared/io.py 的 structured 发起。
好处是这一层能被测试直接调用，也能在没有网络的情况下跑自检。

== 三条写作约定（以后改 prompt 别破坏）==

1. **三段式**：角色 → 输入 → 输出契约，顺序固定。
   输入里把数据用 JSON 原样塞进去（模型对 JSON 的字段名最敏感）。
2. **字段名只能来自 core/types.py**，不许自己发明：
   TripRequirements / SpotDict / DayPlanDict / TripDict。
   否则节点里就会出现"模型返回 destination、代码读 city"这种错。
3. **硬约束写进 system，每条后面跟一句"违反会怎样"**。
   只写"请你尽量少排景点"模型可以不理；
   写"每天最多 4 个，多了下游排不下"它就守。

== 谁在用 ==

plan/nodes.py 的每个节点取用哪份模板，看各小节上方的段落标题。
本文件自检：python -m app.services.planning.shared.prompts --selfcheck
"""

from __future__ import annotations

import argparse
import json
from typing import Any

from app.core.types import SpotDict, TripRequirements
from app.infrastructure.llm.deepseek import Message

# ══════════════════════════════════════════════════════════════════
# 0. 公共小工具
# ══════════════════════════════════════════════════════════════════


def _json_block(value: Any) -> str:  # Any：要同时接受 dict / list / TypedDict
    """把任意结构转成缩进好的 JSON 文本，塞进提示词里。

    ensure_ascii=False 让中文原样显示（\\u4e2d 这种转义模型也能读，
    但人排查 prompt 时非常痛苦）。default=str 兜底不可序列化的值。
    """
    return json.dumps(value, ensure_ascii=False, indent=2, default=str)




# ══════════════════════════════════════════════════════════════════
# P3 · 路线编排
# ══════════════════════════════════════════════════════════════════
ROUTE_SYSTEM = """你是一名路线编排员。给定一批候选景点、行程天数、出发与返程时刻，
你要决定"每天放哪几个、按什么顺序"，目标是少折返、节奏不崩、首末日不塞满。

候选通常比排得下的多（3 天最多排 12 个，候选可能有 24 个），
所以"挑哪些"和"怎么排"是你的同一个决定：优先挑和需求单最贴合的，
没挑中的不要为了用满候选而硬塞——它们留在候选池里，用户回头还能让你补进来。

【第一步：算每天能玩多久】
- 输入里的"出发时刻"/"返程时刻"是带时分的时间串（如 2026-11-25T10:00）；
  值为"不限"时按首日 09:00、末日 20:00 处理
- 第一天可用时段：出发时刻 + 90 分钟（市内交通）→ 20:00
- 最后一天可用时段：09:00 → 返程时刻 - 120 分钟（留出赶车/登机时间）
- 中间每天：09:00 → 20:00
- 单日可用时长 = 时段长度 - 60 分钟（当天路上往返），且不超过 8 小时
- 可用时长为负数或不足 120 分钟，那天就只排 0~1 个点，并在 reason 里说明原因

【第二步：挑哪些、每天几个】
- 挑点优先级：先看风格贴合（styles 里的标签和 category 对不对得上），再看 rating（5 分制口碑分），
  最后看距离（同样贴合、评分也接近时，选和当天已选景点更近的）
- 候选里没有 rating 字段，表示高德没给这个点的评分；按"未知"处理，不要当成 0 分直接排除
- pace=relaxed 时，同一天不要出现两个"建议游玩 ≥ 3 小时"的点
- 每天最多 4 个景点；pace=relaxed 最多 3 个，pace=intense 可以排到 4 个
- 单日各景点 duration_minutes 之和必须 ≤ 当天可用时长；超了就把点挪到别的天
- 哪天都放不下就舍弃，不要硬塞进已经排满的天

【第三步：聚类与顺序】
- 同一天内的景点按经纬度邻近聚类：经纬度相近的放一起，避免来回横穿城市
- 一天内按地理顺路排序（先远后近，或绕一个方向走），在 reason 里说明怎么顺的

【输出】只输出一个 JSON 对象：
{"days": [{"day_number": 1,
           "spot_names": ["景点A", "景点B"],
           "reason": "这几个为什么放一起、当天怎么顺路"}],
 "note": "整体节奏说明，一句话"}

【硬约束】
- spot_names 里的名字必须原样来自候选清单，不许改名、不许新增；改名后下游认不出，会整条丢掉。
- 每个候选景点最多出现一次。判断"是不是同一个点"看名字：
  同一处（只能选一个）：名字互含，如「故宫博物院」与「故宫博物院-西北角楼」；
  或简称与全称，如「西湖」与「杭州西湖风景名胜区」。
  不同点（可以都选）：只是同属一个大景区、名字互不包含，如「花港观鱼」与「雷峰塔」
  都算西湖边不同的点，可以同一天或分两天去。
- 排进去的总数不必等于候选数：候选多、名额少时，剩下的就该不排。
- days 的条数必须等于行程天数；某天没排到景点就给空数组，不要跳过这一天。
- 首日、末日宁少勿多：排满导致用户赶不上车，比少去一个点糟糕得多。"""


def build_route_messages(
    requirements: TripRequirements,
    spots: list[SpotDict],
    *,
    days: int,
    preset: dict[str, Any] | None = None,
) -> list[Message]:
    """P3：需求 + 景点 → 每天的景点名单。

    days 由 agent 节点算好（end_date - start_date + 1），不让模型自己数日期，
    否则很容易出现"6 天行程排成 5 天"这种低级错。

    preset 是前端表单的原样值。这里只取两个时刻：需求单里的日期已经被裁到天
    （"2026-11-25"），"10:00 出发 / 18:00 返程"只剩 preset 还留着，
    而首末日能玩多久全靠这两个值算。
    """
    start_at = str((preset or {}).get("start_date") or "").strip() or "不限"
    end_at = str((preset or {}).get("end_date") or "").strip() or "不限"
    payload = {
        "行程天数": days,
        "需求单": requirements,
        "出发时刻": start_at,
        "返程时刻": end_at,
        # sort_order 是候选池里的编号，传进去模型容易当成"当天顺序"；
        # source 只用于排查。两样都不给模型看。
        "候选景点": [
            {k: v for k, v in spot.items() if k not in ("sort_order", "source")}
            for spot in spots
        ],
    }
    return [
        {"role": "system", "content": ROUTE_SYSTEM},
        {"role": "user", "content": _json_block(payload)},
    ]


# ══════════════════════════════════════════════════════════════════
# P4 · 行程生成
# ══════════════════════════════════════════════════════════════════
GENERATE_SYSTEM = """你是一名行程文案撰写者。景点、顺序、坐标、时长程序都已经定好了，
你只负责写提示文字。

【输入】
- 需求单（节奏、风格、特殊要求）
- 逐日景点清单：每天带一个 key（如 "1"），每个景点带一个 key（如 "1-0"），
  还带着建议时长、门票价、坐标、当天日期、这天为什么这么排（reason）
- 参考信息：天气、景点细节（按景点名查到的介绍/门票/开放时间，可能为空）

【输出】只输出一个 JSON 对象，只写文字，不要复制景点清单：
{"day_notes": {"1": "当天提示", "2": "..."},
 "spot_notes": {"1-0": "这个点的提示", "1-1": "..."},
 "summary": "整趟行程两句话概括"}

【硬约束】
- 不要输出景点名、坐标、时长、票价、顺序、天数——这些程序已经定好，
  你抄一遍只会抄错，抄错了也要被代码覆盖，白费力气。
- key 必须原样照抄输入里的 key（"1"、"1-0"），不要自己编号、不要跳号。
  对不上关系的宁可不写，不要瞎猜。
- day_notes 写当天整体安排（几点出门、要不要预约、哪段建议打车）；
  spot_notes 写这个点自己的注意事项（带伞、闭馆时间、排队、从哪个门进）。
- 【景点细节】里的介绍和开放时间可以写进去；细节里没有的信息一律不许补。
- 不写"风景优美令人陶醉"这种空话，也不要写住宿。
- 参考信息为空就忽略，不许编造天气。
"""


def build_generate_messages(
    requirements: TripRequirements,
    routes: list[dict[str, Any]],
    *,
    weather: Any = None,  # MCP 工具原样返回的 dict，字段随 server 变
    details: dict[str, dict[str, Any]] | None = None,
) -> list[Message]:
    """P4：需求 + 逐日名单 → 每天的提示和每个点的提示（不碰结构）。

    routes 的形状是 P3 的产物：每项含 day_number / date / spot_names / reason。
    payload 里每个点带一个 key（"1-0"），模型照 key 写文案；结构本身由
    support._assemble_days 从 routes + 候选合成，模型没有输出的机会。

    details 是 RAG 后置的产物：{景点名: {intro, ticket, hours, score}}，
    只包含真正被查到的那几个点，所以可能比 routes 里的景点少。
    按名字对上号才给模型，模型不需要自己去猜哪段文字属于哪个景点。
    """
    payload: dict[str, Any] = {"需求单": requirements, "逐日安排": routes}
    if weather is not None:
        payload["天气"] = weather
    if details:
        payload["景点细节"] = details
    return [
        {"role": "system", "content": GENERATE_SYSTEM},
        {"role": "user", "content": _json_block(payload)},
    ]


def _selfcheck() -> int:
    """无网络自检：只验证模板结构与字段契约，不发请求。"""
    print("[1] 两个 system 提示词非空、且都要求输出 JSON …")
    systems = {
        "P3": ROUTE_SYSTEM,
        "P4": GENERATE_SYSTEM,
    }
    for name, text in systems.items():
        assert text.strip(), f"{name} 是空的"
        assert "JSON" in text, f"{name} 没要求输出 JSON"
        print(f"    {name}  {len(text)} 字  OK")

    print("[2] 两个 builder 都产出 system → user 两条消息 …")
    req: TripRequirements = {
        "destination": "杭州",
        "start_date": "2026-05-01",
        "end_date": "2026-05-03",
        "pace": "normal",
        "styles": ["自然", "美食"],
        "special_requirements": "不想走太多路",
    }
    spots: list[SpotDict] = [
        {
            "name": "西湖",
            "category": "自然",
            "duration_minutes": 180,
            "ticket_price": 0.0,
            "rating": 4.8,
            "lat": 30.24,
            "lng": 120.15,
            "sort_order": 0,
            "note": "环湖步行",
            "source": "attraction",
        },
        {
            "name": "灵隐寺",
            "category": "人文",
            "duration_minutes": 120,
            "ticket_price": 45.0,
            "rating": 4.6,
            "lat": 30.24,
            "lng": 120.10,
            "sort_order": 1,
            "note": "需爬坡",
            "source": "attraction",
        },
    ]
    builders = {
        "P3": build_route_messages(req, spots, days=3),
        "P4": build_generate_messages(
            req,
            [
                {
                    "day_number": 1,
                    "date": "2026-05-01",
                    "key": "1",
                    "reason": "近",
                    "spots": [{**spots[0], "sort_order": 0, "key": "1-0"}],
                }
            ],
            weather={"condition": "晴"},
            details={
                "西湖": {
                    "intro": "西湖清晨人少，苏堤春晓在三月最好",
                    "ticket": "免费",
                    "hours": "全天",
                    "score": 0.58,
                }
            },
        ),
    }
    for name, messages in builders.items():
        assert len(messages) == 2, f"{name} 不是两条消息"
        assert messages[0]["role"] == "system", f"{name} 第一条不是 system"
        assert messages[1]["role"] == "user", f"{name} 第二条不是 user"
        assert messages[1]["content"].strip(), f"{name} 的 user 内容是空的"
        head = f"    {name}  system {len(messages[0]['content'])} 字"
        print(f"{head} / user {len(messages[1]['content'])} 字  OK")

    print("[3] 注入的数据真的进了 user 消息 …")
    assert "杭州" in builders["P3"][1]["content"]
    assert "西湖" in builders["P3"][1]["content"]
    assert '"行程天数": 3' in builders["P3"][1]["content"]
    assert "0.58" in builders["P4"][1]["content"]
    assert '"rating": 4.8' in builders["P3"][1]["content"], "P3 的候选没带 rating，模型挑点时看不到口碑分"
    assert "sort_order" not in builders["P3"][1]["content"], "候选池序号不该传给编排模型"
    print("    6 个关键值全部命中  OK")

    print("[4] P4 输出契约只剩两本文案，字段名与 PlanNotes 对齐 …")
    assert "day_notes" in GENERATE_SYSTEM
    assert "spot_notes" in GENERATE_SYSTEM
    assert "summary" in GENERATE_SYSTEM
    assert '"key"' in builders["P4"][1]["content"], "P4 里没有给模型 key，文案会认领不到位置"
    print("    3 个字段名 + key 全部对上  OK")

    print("[5] 关键硬约束没在改文案时被误删 …")
    assert "原样" in ROUTE_SYSTEM, "P3 丢了「名字原样」约束"
    assert "最多 4 个" in ROUTE_SYSTEM, "P3 丢了「每天最多 4 个」约束"
    assert "不许" in GENERATE_SYSTEM, "P4 丢了「不许编造」约束"
    print("    3 条约束都在  OK")

    print("\n自检 5/5 通过。")
    return 0



def main() -> int:
    parser = argparse.ArgumentParser(description="行程规划 Prompt 模板自检")
    parser.add_argument("--selfcheck", action="store_true", help="跑 5 步结构自检（不发请求）")
    args = parser.parse_args()
    if args.selfcheck:
        return _selfcheck()
    print("用法：python -m app.services.planning.shared.prompts --selfcheck")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
