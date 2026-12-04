"""app/api/v1/schemas.py —— HTTP 门口的数据形状（Pydantic 模型）

== 和 core/types.py 的分工（别混）==

    core/types.py    TypedDict   层与层内部传递用：不校验、零开销、只标注
    api/v1/schemas.py Pydantic   HTTP 门口用：真的校验、会做类型转换、能生成 /docs

    同一份数据：进门被 Pydantic 把关 → 通过后变成普通 dict → 内部按 TypedDict 用。

== 为什么 services 层不能用这些模型 ==

    用了 services 就得 import api 的东西，依赖方向反了（规定是 api → services 单向）。
    所以这些模型只在 endpoints 里出现。

== 命名规则 ==

    请求体：XxxRequest
    响应体：XxxOut
    错误体：ErrorResponse（全项目只有一个形状，就是 docs/api.md 规定的那两种字段）
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.core.exceptions import ErrorCode


# ══════════════════════════════════════════════════════════════════
# 1. 错误响应：全项目唯一形状
# ══════════════════════════════════════════════════════════════════
class ErrorResponse(BaseModel):
    """出错时返回的 JSON。对应 docs/api.md「错误响应」那一节。

    注意它和 exceptions.py 的关系：
        exceptions.py 决定"抛什么错、什么状态码"
        这里的模型只负责"在 /docs 里把这个形状展示出来"
    真正拼响应的是 main.py 的 handle_app_exception → exc.to_body()。
    """

    detail: str = Field(description="错误描述，给人看的")
    error_code: ErrorCode = Field(description="错误码，给程序判断用的（7 个之一）")
    # 必须和 AppException.to_body() 保持一致：那个方法只在 context 非空时才带上这个键，
    # 所以这里也要给默认值 None（＝可选），否则文档里会少一个字段、和真实返回对不上。
    context: dict[str, Any] | None = Field(
        default=None,
        description="排查用的附加信息，如哪个工具挂了、第几轮重试；没有问题时不出现在响应里",
    )


# ══════════════════════════════════════════════════════════════════
# 2. 健康检查的响应
# ══════════════════════════════════════════════════════════════════
class HealthOut(BaseModel):
    """GET /health 的响应。"""

    status: str = Field(default="ok", description="固定返回 ok，说明服务活着")


# ══════════════════════════════════════════════════════════════════
# 3. 创建行程的请求体
# ══════════════════════════════════════════════════════════════════
class TripCreateRequest(BaseModel):
    """POST /trips/ 的请求体。

    user_input 必填（用户原话）；下面一组成员可选，是前端表单已经填好的值：
    齐了就直接用，省掉一次 LLM 抽取，缺的仍由 extract_requirements 从原话里猜。
    """

    # 多传一个键就 422，避免前端拼错字段名还被悄悄忽略
    model_config = ConfigDict(extra="forbid")

    user_input: str = Field(
        min_length=5,
        max_length=500,
        description='用户原话，例如"端午带父母去成都4天，轻松游，预算人均3000"',
    )
    use_rag: bool = Field(default=True, description="是否检索攻略库（省内存时可关）")

    # ── 表单直通（都可选）──
    # 目的地 / 出发日 / 返程日齐了才跳过 LLM，其余字段用于精确覆盖
    destination: str | None = Field(default=None, max_length=50, description="目的地城市")
    start_date: datetime | None = Field(default=None, description="出发时间，可精确到小时")
    end_date: datetime | None = Field(default=None, description="返程时间，可精确到小时")
    pace: Literal["relaxed", "normal", "intense"] | None = Field(
        default=None, description="节奏：松 / 正常 / 紧凑"
    )
    styles: list[str] | None = Field(default=None, description="风格偏好，如 历史 / 美食")
    special_requirements: str | None = Field(default=None, max_length=200, description="特殊要求")


# ══════════════════════════════════════════════════════════════════
# 4. 行程响应（POST /trips/、GET /trips/{id}、删/加景点共用）
# ══════════════════════════════════════════════════════════════════
class SpotOut(BaseModel):
    """一个景点。字段和 core/types.py 的 SpotDict 一一对应。"""

    name: str = Field(description="景点名，原样来自 MCP 工具")
    category: str = Field(default="", description="分类：自然风光 / 历史文化 / 主题乐园 …")
    duration_minutes: int = Field(default=0, description="建议游玩分钟数")
    ticket_price: float = Field(default=0.0, description="门票价（元/人），0 表示免费")
    rating: float = Field(
        default=0.0,
        description="口碑分（高德 business.rating，5 分制）；0 表示高德没给这个点的评分",
    )
    lat: float = Field(default=0.0, description="纬度（高德 GCJ02 真实坐标）；0 表示该 POI 没坐标")
    lng: float = Field(default=0.0, description="经度（高德 GCJ02 真实坐标）；0 表示该 POI 没坐标")
    sort_order: int = Field(default=0, description="当天内的顺序，从 0 开始")
    note: str = Field(default="", description="这一站的说明（模型写的文案 + 景点提示）")
    source: str = Field(default="attraction", description="数据来源，排查用")
    checked_at: str = Field(
        default="",
        description=(
            "打卡时间 ISO。空串 = 还没去；非空 = 用户在这一刻点过「打卡完成」。"
            "对应 spots.checked_at 列，读库和新建两条路径都有值"
        ),
    )


class DayOut(BaseModel):
    """一天的安排。"""

    day_number: int = Field(description="第几天，从 1 开始")
    date: str = Field(description="日期，ISO 格式 2026-05-01")
    note: str = Field(default="", description="当天注意事项，如天气、节奏提示")
    spots: list[SpotOut] = Field(default_factory=list, description="当天按顺序去哪几个地方")


class TripOut(BaseModel):
    """一趟完整行程。对应 docs/api.md「POST /trips/ 响应」那一节。

    和文档有两处刻意不同（已在 docs 里标注）：
        trip_id 是数据库自增整数，不是 uuid（trips 表的主键就是 int）
        多返回 lat / lng / sort_order / source 四个排查字段
    """

    trip_id: int = Field(description="行程主键，落库后由数据库生成")
    destination: str = Field(description="目的地城市")
    start_date: str = Field(description="出发日期 ISO")
    end_date: str = Field(description="返程日期 ISO")
    pace: Literal["relaxed", "normal", "intense"] = Field(
        default="normal", description="节奏：relaxed / normal / intense"
    )
    styles: list[str] = Field(default_factory=list, description="风格偏好")
    special_requirements: str = Field(default="", description="特殊要求原文")
    weather: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "行程期间的天气预报，形如 {city, days:[{date, condition, temp_low, temp_high, "
            "precipitation_prob, wind, advice}]}。"
            "已随行程一起存进 trips.weather 列，POST / GET / 删景点 / 加景点四条路径都有值；"
            "加这一列之前生成的老行程（weather 为 NULL）仍然为空"
        ),
    )
    days: list[DayOut] = Field(default_factory=list, description="逐日行程")
    created_at: str = Field(default="", description="创建时间 ISO")
    confirmed_at: str = Field(
        default="",
        description=(
            "确认时间 ISO。空串 = 还是草稿，可以继续删/加景点；"
            "非空 = 用户已确认这版，此后删景点、加景点都返回 409 CONFLICT。"
            "前端据此决定是否冻结编辑入口"
        ),
    )
    notice: str = Field(
        default="",
        description=(
            "删/加景点之后的补充说明，例如「已加入：中国国家博物馆」「已删除：王府井步行街」。"
            "其余路径留空。前端必须显示出来——否则用户不知道这次改动到底生效没有"
        ),
    )
    organizing_days: list[int] = Field(
        default_factory=list,
        description=(
            "正在后台整理的天号。加/删景点之后的那十几秒里，模型会把这一天"
            "重排顺序并重写说明；前端看到非空就显示「正在整理第 N 天…」并继续轮询"
        ),
    )


class TripBriefOut(BaseModel):
    """行程列表里的一条：只带"挑一趟挂游迹"需要的字段。

    为什么不直接用 TripOut：那要连逐日日程一起拼，列表用不上，
    几十趟行程各自展开日程只会把一次请求变重。
    """

    trip_id: int = Field(description="行程主键")
    destination: str = Field(description="目的地城市")
    start_date: str = Field(default="", description="出发日期 ISO")
    end_date: str = Field(default="", description="返程日期 ISO")
    confirmed_at: str = Field(default="", description="确认时间 ISO；空串 = 还是草稿")
    created_at: str = Field(default="", description="创建时间 ISO")


class TripListOut(BaseModel):
    """GET /trips 的响应。"""

    total: int = Field(description="本次返回几条")
    trips: list[TripBriefOut] = Field(default_factory=list, description="按创建时间倒序")


class SpotCheckinRequest(BaseModel):
    """POST /trips/{trip_id}/checkin 的请求体。

    为什么用 day_number + sort_order 定位，而不是 spots 主键：
        前端拿到的 TripOut 里没有 spots.id（仓库层刻意不带出来），
        但每天每站都有 day_number + sort_order，这两个组合在表上有唯一约束
        uq_spots_day_order，天然能唯一定位一行。
    """

    model_config = ConfigDict(extra="forbid")

    day_number: int = Field(ge=1, description="第几天，从 1 开始")
    sort_order: int = Field(ge=0, description="当天第几个，从 0 开始（前端看到的序号减一）")
    checked: bool = Field(
        default=True,
        description="True = 打卡（写入当前时间），False = 取消打卡（清空该列）",
    )


class TripSpotAddRequest(BaseModel):
    """POST /trips/{trip_id}/spots 的请求体：地图点选手动加一个景点。"""

    model_config = ConfigDict(extra="forbid")

    day_number: int = Field(ge=1, description="加到第几天，从 1 开始")
    name: str = Field(min_length=1, max_length=100, description="地点名（地图反查或用户自己改的）")
    lat: float = Field(ge=-90, le=90, description="纬度（GCJ-02，与 spots 表同一基准）")
    lng: float = Field(ge=-180, le=180, description="经度（GCJ-02）")


# ══════════════════════════════════════════════════════════════════
# 5. 地图（日记选位置用）
# ══════════════════════════════════════════════════════════════════
class PlaceOut(BaseModel):
    """一个搜索出来的地点。

    坐标是 GCJ-02：与高德瓦片、以及 spots 表里存的坐标同一基准，
    前端把这几个数直接扔给 Leaflet 就能落在底图正确的位置上，不用纠偏。
    """

    name: str = Field(description="地点名，如「沙面岛」")
    address: str = Field(default="", description="地址串；高德有时只给到区一级")
    district: str = Field(default="", description="所在区，如「荔湾区」")
    lat: float = Field(description="纬度（GCJ-02）")
    lng: float = Field(description="经度（GCJ-02）")


class PlaceSearchOut(BaseModel):
    """GET /maps/search 的响应。"""

    query: str = Field(default="", description="原样回显搜索词，方便前端判断是不是自己那次请求")
    places: list[PlaceOut] = Field(default_factory=list, description="候选地点")


class RegeoOut(BaseModel):
    """GET /maps/regeo 的响应：点击地图后反查这串坐标是什么地方。"""

    address: str = Field(default="", description="反查到的地址；查不到时为空串")
    lat: float = Field(description="回显纬度")
    lng: float = Field(description="回显经度")


# ══════════════════════════════════════════════════════════════════
# 6. 上传（日记配图用）
# ══════════════════════════════════════════════════════════════════
class PhotoOut(BaseModel):
    """一张已存进照片桶的图。

    key 是永久的门牌号（photos/20261122/xxx.jpg），存进日记条目/用户档案的就是它；
    url 是同域看图地址，后端转发、不签名、不过期，浏览器直接当 src 用。
    """

    key: str = Field(description="对象名，形如 photos/20261122/<uuid>.jpg")
    url: str = Field(description="同域看图地址（后端转发，浏览器直接当 src 用）")


# ══════════════════════════════════════════════════════════════════
# 7. 日记（游迹）—— 写一条 / 读回来 / 删一条
# ══════════════════════════════════════════════════════════════════
class DiaryPhotoIn(BaseModel):
    """创建日记时随条目一起写的照片。只收 key，不收完整 URL。

    为什么不收 URL：key 是桶里的稳定对象名，看图地址由前端拿 key 现拼
    （`/uploads/file?key=…`）；把会变的地址存进库等于存了个随时失效的字符串。
    """

    model_config = ConfigDict(extra="forbid")

    key: str = Field(
        min_length=1,
        max_length=500,
        description="照片对象 key，形如 photos/20261122/<uuid>.jpg（上传接口返回的 key）",
    )


class DiaryEntryIn(BaseModel):
    """写一条日记的请求体。

    一条"动态" = 配文 + 若干照片，两者可以共存；但至少要有一项内容。
    （这条规则仓库层也再校验一遍，接口层先拦是给前端更准的报错。）
    """

    model_config = ConfigDict(extra="forbid")

    timestamp: str = Field(
        min_length=10, max_length=30, description="事情发生的时间，ISO，如 2026-11-22T15:06"
    )
    content_text: str = Field(default="", max_length=2000, description="用户写的正文")
    mood_score: int | None = Field(default=None, ge=1, le=5, description="心情 1–5 分，可空")
    location_city: str = Field(default="", max_length=50, description="城市，如「广州」")
    location_name: str = Field(
        default="", max_length=100, description="具体地点名，如「沙面岛」；空串 = 没记具体地点"
    )
    location_lat: float | None = Field(default=None, description="纬度（GCJ-02），可空")
    location_lng: float | None = Field(default=None, description="经度（GCJ-02），可空")
    photos: list[DiaryPhotoIn] = Field(
        default_factory=list, max_length=9, description="照片链，最多 9 张"
    )


class DiaryEntryUpdateIn(BaseModel):
    """改一条游迹的请求体：只带要改的字段，没带的保持原样。

    photos 传空数组 = 把照片全部摘掉；字段整个不传 = 不动照片。
    靠 exclude_unset 区分"没传"和"显式传了 null（清空）"。
    """

    model_config = ConfigDict(extra="forbid")

    timestamp: str | None = Field(
        default=None, min_length=10, max_length=30, description="事情发生的时间，ISO"
    )
    content_text: str | None = Field(default=None, max_length=2000, description="用户写的正文")
    mood_score: int | None = Field(default=None, ge=1, le=5, description="心情 1–5 分，null = 清掉")
    location_city: str | None = Field(default=None, max_length=50, description="城市")
    location_name: str | None = Field(default=None, max_length=100, description="具体地点名")
    location_lat: float | None = Field(default=None, description="纬度（GCJ-02）")
    location_lng: float | None = Field(default=None, description="经度（GCJ-02）")
    photos: list[DiaryPhotoIn] | None = Field(
        default=None, max_length=9, description="整组替换：传了就按这份重排，空数组 = 全删"
    )


class DiaryPhotoOut(BaseModel):
    """读回来的照片：还是 key + 可选描述与美感分。"""

    key: str = Field(description="对象 key（前端用它拼 /uploads/file 地址）")
    description: str = Field(default="", description="AI 生成的一句话描述，暂为空")
    aesthetics_score: float | None = Field(default=None, description="美感分 0–10，可空")


class DiaryEntryOut(BaseModel):
    """读回来的一条日记。字段和 repositories/diary.py 的字典一一对应。"""

    id: int = Field(description="条目主键，删除时用它")
    trip_id: int | None = Field(
        default=None, description="属于哪趟旅行；空 = 不挂行程的历史游迹"
    )
    entry_type: Literal["photo", "note"] = Field(
        description="展示标签：有照片 = photo，纯文字 = note（读时现算，库里没有这一列）"
    )
    timestamp: str = Field(description="事情发生的时间，ISO")
    content_text: str = Field(default="", description="正文")
    mood_score: int | None = Field(default=None, description="心情 1–5，空 = 没评")
    tags: list[str] = Field(default_factory=list, description="标签")
    location_city: str = Field(default="", description="城市")
    location_name: str = Field(default="", description="具体地点名")
    location_lat: float | None = Field(default=None, description="纬度")
    location_lng: float | None = Field(default=None, description="经度")
    photos: list[DiaryPhotoOut] = Field(default_factory=list, description="照片")


class DiaryListOut(BaseModel):
    """一趟旅行的全部日记，按发生时间从早到晚。"""

    trip_id: int = Field(description="行程 id")
    total: int = Field(description="这一趟一共几条")
    entries: list[DiaryEntryOut] = Field(default_factory=list, description="条目")


class DiaryFeedOut(BaseModel):
    """跨行程的游迹流（档案页一次拿全量，本地做统计和过滤），**最新在最前**。"""

    entries: list[DiaryEntryOut] = Field(default_factory=list, description="条目")


# ══════════════════════════════════════════════════════════════════
# 用户（多档案的身份）
# ══════════════════════════════════════════════════════════════════
class UserOut(BaseModel):
    """一个人。name 是登录名（不可改），nickname 是显示用的昵称（可空）。"""

    user_id: int = Field(description="用户 id（cookie 里存的就是它）")
    name: str = Field(description="登录名，唯一，不可改")
    nickname: str | None = Field(default=None, description="昵称，显示用；空 = 直接用登录名")
    avatar_url: str | None = Field(default=None, description="头像地址（后端同域转发 /api/v1/uploads/file?key=...，不签名、不过期）；空 = 没设头像")
    has_password: bool = Field(default=False, description="这个档设了密码没有（密码哈希不会返回）")
    created_at: str = Field(default="", description="建档案的时间")


class UserAuthIn(BaseModel):
    """注册 / 登录的请求体：名字 + 密码。

    密码 6 位起：太短的密码在本地也就是图个"别串档"，但 6 位是"这不是空着"
    的最低线。上限 128 是防有人贴一整篇文章进来把 scrypt 拖死。
    """

    name: str = Field(min_length=1, max_length=50, description="名字，前后空格会被去掉")
    password: str = Field(min_length=6, max_length=128, description="密码，6–128 位")


class UserUpdateIn(BaseModel):
    """改自己的账号：昵称、头像、密码。全都不填 = 什么都不干（端点会拒绝）。

    登录名 name 不在里面：名字是认人的钥匙，注册后不改。
    改密码要带 current_password：光拿着一个登录态就能改密码，
    等于"别人在你没锁屏的电脑前就能把密码改掉"。
    """

    nickname: str | None = Field(
        default=None, max_length=50, description="昵称；空串 = 清掉昵称，回到用登录名显示"
    )
    avatar: str | None = Field(
        default=None,
        max_length=200,
        description="头像对象 key（上传接口返回的那个）；空串 = 清掉头像，回到首字圆",
    )
    password: str | None = Field(default=None, min_length=6, max_length=128, description="新密码")
    current_password: str | None = Field(default=None, max_length=128, description="当前密码（改密码时必填）")
