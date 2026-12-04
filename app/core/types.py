"""
app/core/types.py —— 跨层共用的「数据形状说明书」

== 这个文件干什么 ==

它不校验数据、不跑逻辑，只规定"某个东西应该长什么样"：
    - 一个景点必须有 name / category / lat / lng 这些字段
    - 一个 MCP 工具的返回值必须带 tool_name / ok / data / error

== 为什么需要它 ==

    config.py     管"怎么连外部服务"
    logging.py    管"日志怎么写"
    exceptions.py 管"错误怎么报"
    types.py      管"层与层之间传的数据长什么样"   ← 就是这个

没有它会出现的问题：规划模块叫 lat，日记模块叫 latitude；
MCP 工具返回的是 {"ok": true}，另一个返回 {"success": true} —— 每处都得猜。

== 一个重要区别（别混）==

    这个文件（TypedDict）   = 说明书，写错了运行时不报错，只有编辑器标黄
    api/v1/schemas.py       = 关卡，用户传来错字段会被 FastAPI 直接拒掉（422）

所以这里放的是"约定"，不是"规则"。

== 字段命名原则 ==

尽量对齐 docs/architecture.md 里的数据库列名（duration_minutes、mood_score 这种），
这样查表就知道字段含义，不用维护第二套命名。

== 本次没放的：Protocol ==

Protocol 是"接口约定"（例如 Embedder 必须有 encode 方法）。
目前向量化只落地了 text_embedder（bge），没有实现就写约定等于空想，
等真需要第二个实现再回来抽，那时才知道约定该长什么样。
"""

from __future__ import annotations

from typing import Any, Literal, NotRequired, TypedDict


# ══════════════════════════════════════════════════════════════════
# 1. 地点与景点（对应 spots 表）
# ══════════════════════════════════════════════════════════════════
class SpotDict(TypedDict):
    """一个景点。字段尽量对齐 spots 表。

    谁产出：MCP 的 attraction server（景点搜索）
    谁消费：route_plan（挑点 + 聚类排序）→ 写库
    """

    name: str
    category: str  # 自然 / 人文 / 美食 / 购物 …
    duration_minutes: int  # 建议游玩时长，分钟
    ticket_price: float  # 门票价，0 表示免费
    # 口碑分（高德 business.rating，5 分制），给模型挑点当参考。
    # 可选：0 或缺失都表示"高德没给这个点的评分"，不是"评分为 0 分"。
    # 生成期从候选带过来，落库时写进 spots.rating。
    rating: NotRequired[float]
    lat: float
    lng: float
    sort_order: int  # 当天内的顺序，从 0 开始
    note: str  # 备注，没有就填空字符串
    source: str  # 数据来自哪个工具，排查用，如 "attraction"


class DayPlanDict(TypedDict):
    """一天的安排。对应 day_plans 表 + 当天的景点列表。

    架构规定每天景点数 ≤ 4，这条约束在 route_plan 节点里执行，
    不是在这里（这里只描述形状，不表达规则）。
    """

    day_number: int  # 第几天，从 1 开始
    date: str  # "2026-05-01" 这种格式
    note: str  # 当天的补充说明（交通、休息），没有填空字符串
    spots: list[SpotDict]


# ══════════════════════════════════════════════════════════════════
# 2. 行程与需求（对应 trips 表）
# ══════════════════════════════════════════════════════════════════
class TripRequirements(TypedDict):
    """从用户那句话里抽出来的结构化需求。

    谁产出：extract_requirements 节点（LLM + Pydantic 抽取）
    谁消费：后面 4 个节点全都要读它（过滤、路线、生成、整理）

    字段是从 trips 表的列反推的，不是凭空设计。
    """

    destination: str
    start_date: str  # "2026-05-01"
    end_date: str
    pace: Literal["relaxed", "normal", "intense"]  # 节奏：松 / 正常 / 紧凑
    styles: list[str]  # 风格标签：亲子 / 文艺 / 美食 …
    # == 0.2 起没有 companions（同行人）==
    # 这个字段原本用来触发"带老人 → 剔掉长时长景点"的硬规则。规则撤掉之后，
    # 字段本身也没有消费方了：留着只会让前端继续收集一份没人读的数据。
    special_requirements: str  # 用户原话里的特殊要求，没有填空字符串


class TripDict(TypedDict):
    """一份完整行程：需求 + 逐日安排。

    谁产出：plan() 的总结果
    谁消费：POST /trips/ 的响应体、写 trips + day_plans + spots 三张表
    """

    id: int  # trips 表主键，新建时可以是 0，落库后回填
    destination: str
    start_date: str
    end_date: str
    pace: str
    styles: list[str]
    special_requirements: str
    days: list[DayPlanDict]
    created_at: str  # "2026-05-01 10:00:00"


# ══════════════════════════════════════════════════════════════════
# 3. MCP 工具的返回值（3 个 server 共用同一种形状）
# ══════════════════════════════════════════════════════════════════
class ToolResult(TypedDict):
    """任何一个 MCP 工具调用的结果。

    为什么 3 个 server 要共用一个形状：
        Client 用 asyncio.gather 并行调 4 个工具，返回后要统一处理。
        统一之后，"有一个失败了要不要整体失败"这种判断只需写一次。

    注意：超时、子进程崩掉这类硬错误，由 client 兜成 ok=False 的 ToolResult（见 _failed），
        调用方只看 ok 一个字段；这里说的是"工具正常返回，但告诉我没查到数据"的情况。
    """

    tool_name: str  # "attraction" / "weather" / "guide_rag" …
    ok: bool  # 这次调用成不成功
    data: Any  # 成功时的数据，形状由各工具自己决定
    error: str  # 失败原因，成功时填空字符串


# ══════════════════════════════════════════════════════════════════
# 4. 向量检索结果（文本向量库 text_store 用）
# ══════════════════════════════════════════════════════════════════
class VectorHit(TypedDict):
    """Milvus 里查到的一条结果。

    text_collection（bge-1024d）返回给上层的统一形状。
    """

    id: str  # Milvus 主键
    score: float  # 相似度，越大越像
    text: str  # 命中的原文段落
    metadata: dict[str, Any]  # 附加信息，比如 {"city": "广州"}


# ══════════════════════════════════════════════════════════════════
# 5. 日记条目（对应 diary_entries 表）
# ══════════════════════════════════════════════════════════════════
class DiaryEntryDict(TypedDict):
    """一条日记（照片 / 纯文字随笔都归到这一种形状）。

    照片的专有字段（photo_url、description…）存在
    diary_photos 表里，这里只放两类记录共有的部分。
    """

    id: int
    trip_id: int
    entry_type: Literal["photo", "note"]
    timestamp: str  # 事情发生的时间，时间线按它排
    content_text: str  # 照片配文 / 用户随笔
    mood_score: int  # 1–5 分心情
    tags: list[str]
    location_city: str  # 没记录就填空字符串
    location_lat: float
    location_lng: float
