"""MCP Server：景点搜索（第 3 周第 2 个 server）

== 这个文件干什么 ==

给行程规划提供"这个城市有什么可去的地方"。规划 Agent 拿到需求（城市、天数、
偏好）后，会调这里的 tool 拿候选景点，再交给「约束过滤 → 地理聚类」两步
处理。所以返回结构必须带齐后面要用的字段：门票、建议时长、所在区域。

对外两个 tool：
    search_attractions(city, keyword, max_ticket, category, limit) → 列表
    get_attraction_detail(city, name)                            → 单个

== 数据来自哪 ==

高德开放平台 Web 服务 POI 搜索（v5 place/text）。选它而不是 OSM / Wikidata：
只有它同时给得出评分（business.rating）和所在区县（adname），
而这正是下游排序和地理聚类要用的两个字段。KEY 走 .env 的 AMAP_API_KEY。
一条 POI 的完整字段样例见下方「POI → Attraction」段的注释。

试出来的三条"实测定律"（都写进了下面的代码，改之前先看）：
  1. 评分/开放时间/keytag 在 business 里，且必须传 show_fields=business 才返回。
  2. 搜索结果很脏：搜"广州塔"会带出地铁站、售票处、商场 —— 必须按 typecode 过滤。
  3. 关键词匹配不稳：同一个简称有时 0 条、有时能中（"迪士尼"两种结果都出现过），
     所以本地一条都没匹配上时，自动回退泛搜 + 本地匹配。

== 门票为什么恒为 0 ==

高德 Web 服务不给景区票价：实测 6 个收费景区（长隆野生动物世界、长隆欢乐世界、
深圳世界之窗、灵隐寺、广州塔、越秀公园），v5 text / v5 detail / v3 extensions=all
三个接口的 cost 依次是"没有这个键 / 没有这个键 / 空数组 []"。
cost 只对餐饮类填真值（如"94.00"人均）。
所以 ticket 置 0，改为：keytag（4A景区/5A景区/寺庙…）进 tags 标记"收费景区"，
tips 里补一句"票价以景区公示为准"。宁可标 0 也不编票价。

== 为什么字段要这么设计 ==

每个字段都对应下游一个节点要用的东西（逐字段说明见 Attraction 的行内注释）。
少一个字段，下游就得再猜一次，所以要一次给全。

== 怎么单独跑 ==

    python -m app.infrastructure.mcp.servers.attraction --selfcheck
    python -m app.infrastructure.mcp.servers.attraction
"""

from __future__ import annotations

import logging
import re
import sys
import time
from typing import Any

from mcp.server.fastmcp import FastMCP

# 同 weather.py：Python < 3.12 必须用 typing_extensions 的 TypedDict
from typing_extensions import TypedDict

from app.core.config import settings
from app.infrastructure.mcp.http import get_json

logger = logging.getLogger(__name__)

# 高德的 key 是走 URL query 传的，httpx 自己会在 INFO 级别把整条 URL 打出来，
# 等于把 AMAP_API_KEY 写进日志。压到 WARNING，密钥就不会落盘。
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)


# FastMCP 实例：名字会出现在 client 的 list_tools 结果里
mcp = FastMCP("attraction")


# ══════════════════════════════════════════════════════════════════
# 返回结构：TypedDict 让 mypy 能查字段名拼错，也能被 FastMCP 转成 schema
# ══════════════════════════════════════════════════════════════════


class Attraction(TypedDict):
    """一个景点。注释里的"下游节点"指规划 Agent 里消费这个字段的那一步。"""

    name: str
    city: str
    category: str  # 历史文化 / 自然风光 / 主题乐园 / 城市地标 / 博物馆；过滤节点按偏好取舍
    ticket: int  # 门票（元）；高德不返景区票价，恒为 0
    duration_hours: float  # 建议游玩时长（按类别估），路线节点排时间
    area: str  # 所在区县，路线节点做地理聚类
    lat: float  # 纬度（高德 GCJ02 系）；0.0 表示该 POI 没给坐标，算距离前必须跳过
    lng: float  # 经度（同上）。选酒店时要拿这两个值算到景点的距离
    rating: float  # 口碑分（高德 business.rating，缺失记 0），候选排序的默认依据
    tags: list[str]  # 关键词；含 keytag（4A景区/5A景区/寺庙…）可判断是否收费
    tips: str  # 开放时间 + 一句简介（高德 rectag）


class AttractionList(TypedDict):
    """搜索结果。"""

    city: str
    # 本次取样里命中的条数。取样上限一页（_PAGE_SIZE 条），所以它 ≤ 25，
    # 不等于该城市景点总数；limit 只截断 items，不影响 total。
    total: int
    items: list[Attraction]


# ══════════════════════════════════════════════════════════════════
# 高德接口配置
# ══════════════════════════════════════════════════════════════════

_POI_URL = "https://restapi.amap.com/v5/place/text"
_POI_AROUND_URL = "https://restapi.amap.com/v5/place/around"
_PAGE_SIZE = 25  # v5 单页上限；拿一页够挑候选，不翻页（省配额）
_CACHE_TTL = 30 * 60
_FREE_SEARCH_KEYWORD = "景点"  # 调用方没给 keyword 时的泛搜词
_PRICE_NOTE = "票价以景区公示为准"
_PRICE_HINT_KEYTAGS = ("景区", "乐园", "寺", "古镇", "遗产")

# 个人认证 Key 的 QPS 很低，连着查几个城市就会撞限流，退避一下再试
_QPS_RETRIES = 3
_QPS_BACKOFF = 1.0
_QPS_INFCODES = ("10021",)  # CUQPS_HAS_EXCEEDED_THE_LIMIT

# 高德的 rectag 有时是营销话术（"春节游园""周边连线玩"），当简介用会误导，直接跳过
_RECTAG_NOISE = ("游园", "连线", "打卡", "特惠", "活动", "直播", "演出季")

# 开放时间只抠一段 hh:mm-hh:mm，别把高德那串几百字的排期表塞进 tips
_TIME_RANGE_RE = re.compile(r"\d{1,2}:\d{2}\s*[-–~至]\s*\d{1,2}:\d{2}")

# 只当这几个大类是景点：地铁站(150xxx)/商场(060xxx)/售票处(070xxx)/客栈(100xxx) 一律丢
_KEEP_TYPECODE_PREFIXES = ("11", "1401", "080501", "061001")

# typecode 前缀 → 本项目的 5 个类别。顺序敏感：具体码写在泛码前面
_TYPECODE_CATEGORY: tuple[tuple[str, str], ...] = (
    ("110105", "城市地标"),  # 风景名胜;公园广场;城市广场
    ("1101", "自然风光"),  # 公园广场：公园 / 动物园 / 植物园
    ("110201", "历史文化"),  # 世界遗产
    ("110202", "历史文化"),  # 国家级景点
    ("110204", "历史文化"),  # 纪念馆
    ("110205", "历史文化"),  # 寺庙道观
    ("1102", "城市地标"),  # 风景名胜（泛指：历史街区、古镇、景区）
    ("1100", "城市地标"),  # 风景名胜相关;旅游景点
    ("1401", "博物馆"),  # 科教文化服务;博物馆
    ("080501", "主题乐园"),  # 体育休闲服务;休闲场所;游乐场
    ("061001", "城市地标"),  # 购物服务;特色商业街;步行街
)

# typecode 表没命中时的兜底：拿 type 串里的词猜
_TYPE_KEYWORDS: tuple[tuple[str, str], ...] = (
    ("博物馆", "博物馆"),
    ("游乐", "主题乐园"),
    ("步行街", "城市地标"),
    ("商业街", "城市地标"),
    ("动物园", "自然风光"),
    ("公园", "自然风光"),
    ("寺庙", "历史文化"),
    ("道观", "历史文化"),
    ("纪念馆", "历史文化"),
    ("世界遗产", "历史文化"),
    ("广场", "城市地标"),
)

# 高德没有"玩多久"字段，按类别给经验值（是估算，不是数据）
_DURATION_BY_CATEGORY: dict[str, float] = {
    "博物馆": 2.0,
    "主题乐园": 6.0,
    "自然风光": 2.5,
    "历史文化": 2.0,
    "城市地标": 1.5,
}

_CACHE: dict[str, tuple[float, list[Attraction]]] = {}


# ══════════════════════════════════════════════════════════════════
# POI → Attraction
# ══════════════════════════════════════════════════════════════════

# 一条高德 POI 的真实形状（越秀公园，原样摘录）。所有值都是字符串，
# 缺失时是 "" 或 []（不是 null），所以读取一律走 `poi.get(k) or ""`。
# 标 ★ 的是本文件真正读取的字段；标 · 的有数据但暂未接入。
#
#   {
#     "name": "越秀公园",                        ★ → Attraction.name
#     "typecode": "110101",                      ★ → _is_attraction 过滤 / _category_of 分类
#     "type": "风景名胜;公园广场;公园",            ★ → _category_of 兜底 / _tags_of 取末级
#     "pname": "广东省",                          ★ → _belongs_to_city
#     "cityname": "广州市",                       ★ → _belongs_to_city（主力命中层）
#     "adname": "越秀区",                         ★ → _belongs_to_city + Attraction.area
#     "location": "113.265561,23.140096",        · 经纬度，经度在前；可替 agent.py 的伪坐标
#     "id": "B00140BNNF",                        · POI 唯一 id，place/detail 接口要用
#     "address": "解放北路988号",                  · 门牌地址
#     "distance": "",                            · 周边搜索时有值，本接口为空
#     "parent": "",                              · 父 POI（子景点挂在谁下面）
#     "pcode": "440000",                         · 省编码
#     "adcode": "440104",                        · 区编码
#     "citycode": "020",                         · 城市电话区号
#     "business": {                              ★ 必须传 show_fields=business 才返回
#       "rating": "4.8",                          ★ → Attraction.rating（_to_float 转换）
#       "keytag": "4A景区",                       ★ → tags；含"景区"是判断收费的唯一线索
#       "rectag": "明代古城墙",                     ★ → tips 简介（"春节游园"这类话术会被过滤）
#       "opentime_today": "06:00-22:00",          ★ → tips 开放时间（可能整键缺失）
#       "opentime_week": "周一至周日 06:00-22:00 最晚进入21:30",
#                                               ★ → 时间兜底，可能长达几百字的排期表
#       "alias": "大佛古寺",                       ★ → tags 别名（本条没有，大佛寺那条有）
#       "business_area": "解放北",                  · 商圈名
#       "tel": "020-86661950",                    · 电话，多条用 ; 分隔
#     }
#   }


def _to_float(value: object, default: float = 0.0) -> float:
    """高德的数值全是字符串，缺失时是 "" 或 []，两种都当"没值"。"""
    if isinstance(value, str) and value.strip():
        try:
            return float(value)
        except ValueError:
            return default
    return default


def _first_typecode(poi: dict[str, Any]) -> str:
    """typecode 可能是 "110201|140100"（多类型 POI），取第一段就够分类。"""
    return str(poi.get("typecode") or "").split("|")[0].strip()


def _is_attraction(poi: dict[str, Any]) -> bool:
    """按 typecode 白名单判断是不是景点（白名单与排除码见 _KEEP_TYPECODE_PREFIXES）。"""
    return _first_typecode(poi).startswith(_KEEP_TYPECODE_PREFIXES)


def _has_location(poi: dict[str, Any]) -> bool:
    """这条 POI 有没有能落到图上的坐标。高德少数 POI 只给地址串，location 为空。"""
    text = str(poi.get("location") or "")
    if "," not in text:
        return False
    lng_text, lat_text = text.split(",", 1)  # 高德是 "lng,lat"
    try:
        return float(lat_text) != 0.0 and float(lng_text) != 0.0
    except ValueError:
        return False


def _is_named_exactly(poi: dict[str, Any], keyword: str | None) -> bool:
    """名字是不是用户点的那个地方（去掉首尾空格后完全相等）。"""
    if not keyword:
        return False
    return str(poi.get("name") or "").strip() == keyword.strip()


def _norm_city(name: str) -> str:
    """去掉"市/地区/自治州"后缀，让"广州"和"广州市"能互相匹配。"""
    text = name.strip()
    for suffix in ("市", "地区", "自治州"):
        text = text.removesuffix(suffix)
    return text


def _belongs_to_city(poi: dict[str, Any], city: str) -> bool:
    """这个 POI 是否真在请求的城市里。

    实测：region 传高德不认识的城市名（如"火星"）时接口不报错，而是静默退化成
    全国搜索，返回一堆别的城市的景点。所以必须拿 cityname/adname/pname 回查。
    """
    wanted = _norm_city(city)
    if not wanted:
        return False
    for field in ("cityname", "adname", "pname"):
        found = _norm_city(str(poi.get(field) or ""))
        if found and (wanted in found or found in wanted):
            return True
    return False


def _category_of(typecode: str, type_str: str) -> str:
    for prefix, name in _TYPECODE_CATEGORY:
        if typecode.startswith(prefix):
            return name
    first_type = type_str.split("|")[0]
    for word, name in _TYPE_KEYWORDS:
        if word in first_type:
            return name
    return "城市地标"


def _tags_of(biz: dict[str, Any], type_str: str) -> list[str]:
    """标签 = 高德别名 + keytag + 分类名（最多 4 个去重）。

    keytag 原样放进去很重要：它带 "4A景区/5A景区/寺庙" 这类信息，
    是没有票价时判断"要不要买票"的唯一线索。
    """
    raw: list[str] = []
    alias = str(biz.get("alias") or "")
    if alias:
        raw.extend(part.strip() for part in alias.split("|"))
    keytag = str(biz.get("keytag") or "").strip()
    if keytag:
        raw.append(keytag)
    last_type = type_str.split("|")[0].split(";")[-1].strip()
    if last_type:
        raw.append(last_type)

    tags: list[str] = []
    for tag in raw:
        if tag and tag not in tags:
            tags.append(tag)
    return tags[:4]


def _hours_text(biz: dict[str, Any]) -> str:
    """从开放时间字段里抠一段 "hh:mm-hh:mm"；抠不到就返回空。

    opentime_week 常是几百字的排期表（布达拉宫、长隆都是），
    直接塞进 tips 会毁掉可读性，所以只保留第一段时间。
    """
    today = str(biz.get("opentime_today") or "").strip()
    week = str(biz.get("opentime_week") or "").strip()
    for raw in (today, week):
        match = _TIME_RANGE_RE.search(raw)
        if match:
            return match.group(0).replace(" ", "")
    if today and len(today) <= 20:
        return today
    return ""


def _tips_of(biz: dict[str, Any], name: str) -> str:
    """一句话提醒：简介 + 开放时间 +（收费类）票价提示。"""
    parts: list[str] = []
    rectag = str(biz.get("rectag") or "").strip()
    if rectag and not any(word in rectag for word in _RECTAG_NOISE):
        parts.append(rectag)

    hours = _hours_text(biz)
    if hours:
        parts.append(f"开放 {hours}")

    keytag = str(biz.get("keytag") or "")
    if any(word in keytag for word in _PRICE_HINT_KEYTAGS):
        parts.append(_PRICE_NOTE)

    if not parts:
        return f"{name} 高德未提供简介与开放时间，出发前请查景区官网"
    return " · ".join(parts)


def _parse_amap_location(location: str) -> tuple[float, float]:
    """高德 location 是 "经度,纬度" 的字符串，转成业务惯用的 (纬度, 经度)。

    为什么要换序：高德把经度写在前面（113.265561,23.140096），而下游算距离
    一律用 (lat, lng)。在这里换一次，后面就不用反复惦记顺序。
    少数 POI 不带坐标，解析失败一律返回 (0.0, 0.0)，下游看到 0.0 就知道不能用。
    """
    parts = location.split(",")
    if len(parts) != 2:
        return 0.0, 0.0
    try:
        lng = float(parts[0].strip())
        lat = float(parts[1].strip())
    except ValueError:
        return 0.0, 0.0
    return lat, lng


def _to_attraction(city: str, poi: dict[str, Any]) -> Attraction:
    biz: dict[str, Any] = poi.get("business") or {}
    typecode = _first_typecode(poi)
    type_str = str(poi.get("type") or "")
    category = _category_of(typecode, type_str)
    name = str(poi.get("name") or "").strip()
    lat, lng = _parse_amap_location(str(poi.get("location") or ""))
    return {
        "name": name,
        "city": city,
        "category": category,
        "ticket": 0,  # 见文件头"门票为什么恒为 0"
        "duration_hours": _DURATION_BY_CATEGORY.get(category, 2.0),
        "area": str(poi.get("adname") or "").strip(),
        "lat": lat,
        "lng": lng,
        "rating": _to_float(biz.get("rating")),
        "tags": _tags_of(biz, type_str),
        "tips": _tips_of(biz, name),
    }


# ══════════════════════════════════════════════════════════════════
# 取数
# ══════════════════════════════════════════════════════════════════


def _api_key() -> str:
    key = settings.amap_api_key.strip()
    if not key:
        msg = "AMAP_API_KEY 未配置：请在 .env 填高德「Web服务」类型的 Key（不是 JS API Key）"
        raise RuntimeError(msg)
    return key


def _search_pois(city: str, keyword: str, page_num: int = 1) -> list[dict[str, Any]]:
    """一次 place/text，返回原始 pois（不在这里过滤，过滤在上层）。

    page_num 从 1 开始：一页 25 条里几乎全挤在市中心同一片区，
    "给第二天补点"往往要靠翻页才有别片区的货。
    """
    params: dict[str, str | float] = {
        "key": _api_key(),
        "keywords": keyword,
        "region": city,
        "city_limit": "true",  # 只在本市找，否则「西湖」可能返回到惠州同名点
        "page_size": str(_PAGE_SIZE),
        "page_num": str(page_num),
        "show_fields": "business",  # 不传这个，rating/keytag/开放时间全都不返回
    }

    payload: dict[str, Any] = {}
    for attempt in range(1, _QPS_RETRIES + 1):
        payload = get_json(_POI_URL, params)
        if str(payload.get("status")) == "1":
            break
        infocode = str(payload.get("infocode") or "")
        # 个人认证 Key 的 QPS 很低，连着查几个城市就会撞上，属于可恢复错误
        if infocode in _QPS_INFCODES and attempt < _QPS_RETRIES:
            logger.warning(
                "高德 QPS 超限，%.1fs 后重试（%d/%d，%s「%s」）",
                _QPS_BACKOFF,
                attempt,
                _QPS_RETRIES - 1,
                city,
                keyword,
            )
            time.sleep(_QPS_BACKOFF)
            continue
        msg = f"高德返回错误：info={payload.get('info')} infocode={infocode}"
        raise RuntimeError(msg)

    pois: list[dict[str, Any]] = payload.get("pois") or []
    logger.info("高德取数：%s「%s」→ %d 条原始 POI", city, keyword, len(pois))
    return pois


def _search_around_pois(
    city: str,
    lat: float,
    lng: float,
    radius_m: int,
    keyword: str = "",
) -> list[dict[str, Any]]:
    """以某个坐标为中心搜周边 POI（高德 place/around）。

    == 为什么需要它 ==
    城市泛搜是"全城热门榜"，返回的一页几乎都挤在市中心同一个片区。
    实测广州泛搜 24 条里 16 条在越秀、只有 4 条在荔湾（其中 3 条已在行程里），
    于是用户说"第二天景点少"时，手上真正能加的新点只剩 1 个——
    模型要么不加，要么从别的片区硬凑，路线就歪了。

    周边搜把圆心放在"当天已经排好的景点中间"，货按片区出，才补得进那一天。
    """
    params: dict[str, str | float] = {
        "key": _api_key(),
        "location": f"{lng:.6f},{lat:.6f}",  # 高德要求经度在前
        "radius": str(radius_m),
        "types": "110000|110100|110200",  # 风景名胜 / 公园广场 / 博物馆
        "page_size": str(_PAGE_SIZE),
        "page_num": "1",
        "show_fields": "business",
        "sortrule": "weight",  # 按综合权重，不按距离：按距离会把"多宝路213号"这种门牌全顶到前面
        "region": city,
        "city_limit": "true",
    }
    if keyword:
        params["keywords"] = keyword

    payload: dict[str, Any] = {}
    for attempt in range(1, _QPS_RETRIES + 1):
        payload = get_json(_POI_AROUND_URL, params)
        if str(payload.get("status")) == "1":
            break
        infocode = str(payload.get("infocode") or "")
        if infocode in _QPS_INFCODES and attempt < _QPS_RETRIES:
            logger.warning("高德 QPS 超限，%.1fs 后重试（周边搜 %s）", _QPS_BACKOFF, city)
            time.sleep(_QPS_BACKOFF)
            continue
        msg = f"高德返回错误：info={payload.get('info')} infocode={infocode}"
        raise RuntimeError(msg)

    pois: list[dict[str, Any]] = payload.get("pois") or []
    logger.info(
        "高德周边搜：%s (%.4f,%.4f) %.1fkm → %d 条原始 POI",
        city,
        lat,
        lng,
        radius_m / 1000,
        len(pois),
    )
    return pois


def _fetch_attractions(city: str, keyword: str, page_num: int = 1) -> list[Attraction]:
    """取一页原始 POI → 过"是不是景点 + 在不在这个城市"两道 → 映射成 Attraction。

    点名搜索（keyword 非空）额外放行一类 POI：名字与关键词完全一致、同城、有坐标。
    高德的分类不总准——「人民大会堂」被归成「会展中心」(140300)、有些场馆被归进
    「政府机构」(1301)，只按 typecode 白名单会整个丢掉，用户点了名反而搜不到。
    只放"完全同名"这一条，同名的宾馆/售票处/宴会厅仍然筛掉，不会污染候选。
    """
    items: list[Attraction] = []
    for poi in _search_pois(city, keyword, page_num):
        if not _belongs_to_city(poi, city):
            continue
        named = _is_named_exactly(poi, keyword) and _has_location(poi)
        if not (_is_attraction(poi) or named):
            continue
        items.append(_to_attraction(city, poi))
    return items


def _amap_attractions(city: str, keyword: str | None, page_num: int = 1) -> list[Attraction]:
    """城市 + 关键词 + 页码 → Attraction 列表（已过滤、已映射、带 _CACHE_TTL 缓存）。"""
    cache_key = f"{city}|{keyword or ''}|{page_num}"
    hit = _CACHE.get(cache_key)
    if hit and time.monotonic() - hit[0] < _CACHE_TTL:
        logger.info("命中缓存：%s", cache_key)
        return hit[1]

    items = _fetch_attractions(city, keyword or _FREE_SEARCH_KEYWORD, page_num)

    # 高德对关键词的匹配不稳：同一简称有时 0 条、有时能中 25 条（"迪士尼"两种都见过）。
    # 所以本地一条都没匹配上时，回退泛搜，再按 名称+标签 在本地筛。
    if keyword and not any(keyword in it["name"] + "".join(it["tags"]) for it in items):
        logger.info("「%s」在 %s 没匹配到景点，回退泛搜", keyword, city)
        broad = _amap_attractions(city, None)  # 泛搜结果自带缓存，重复回退不再发请求
        items = [it for it in broad if keyword in it["name"] + "".join(it["tags"])]

    _CACHE[cache_key] = (time.monotonic(), items)
    return items


def _pick_by_name(pool: list[Attraction], name: str) -> Attraction | None:
    """在候选里找最贴切的那个：先精确匹配，再"名称包含"且唯一时认它。

    高德的名字常带后缀（"雷峰塔景区""南越王博物院(王墓展区)"），所以允许包含匹配；
    但包含到多个时不猜，宁可报错列出来让调用方自己选。
    """
    for it in pool:
        if it["name"] == name:
            return it
    loose = [it for it in pool if name in it["name"] or it["name"] in name]
    if len(loose) == 1:
        return loose[0]
    return None


# ══════════════════════════════════════════════════════════════════
# 对外 tool
# ══════════════════════════════════════════════════════════════════


@mcp.tool()
def search_attractions(
    city: str,
    keyword: str | None = None,
    max_ticket: int | None = None,
    category: str | None = None,
    limit: int = 6,
    page_num: int = 1,
) -> AttractionList:
    """搜索某个城市的景点，用于行程规划时挑候选。

    参数：
        city        城市名，如「杭州」「成都」
        keyword     模糊词，匹配景点名称与 tags（不含 tips 简介），如「熊猫」「西湖」「4A景区」
        max_ticket  门票上限（元）；0 表示只看免费景点（高德不返票价，这一项目前筛不动）
        category    类别精确匹配：历史文化 / 自然风光 / 主题乐园 / 城市地标 / 博物馆
        limit       最多返回几条，1~20，默认 6
        page_num    第几页，1~4，默认 1。每页 25 条原始 POI；
                    给"某一天补点"时翻几页才有别的片区的货（一页几乎全挤在市中心）

    返回：{city, total, items}，items 按 rating 从高到低排；total 是过滤后的总数，
    可能大于 len(items)，因为 limit 会截断。

    报错：城市查不到、或关键词在该市匹配不到任何景点，都抛 ValueError 并说明是哪种。
    """
    if not 1 <= limit <= 20:
        msg = f"limit 只支持 1~20，收到 {limit}"
        raise ValueError(msg)
    if not 1 <= page_num <= 4:
        msg = f"page_num 只支持 1~4，收到 {page_num}"
        raise ValueError(msg)
    if max_ticket is not None and max_ticket < 0:
        msg = f"max_ticket 不能为负，收到 {max_ticket}"
        raise ValueError(msg)

    items = _amap_attractions(city, keyword, page_num)
    if not items:
        # 两种空要分开说：城市本身没货，vs 城市有货但关键词没对上
        reason = f"关键词「{keyword}」在该市没匹配到景点" if keyword else f"没查到「{city}」的景点"
        msg = f"{reason}。city 请写中文城市名，如「广州」「杭州」"
        raise ValueError(msg)

    hits = [
        it
        for it in items
        if (category is None or it["category"] == category)
        and (max_ticket is None or it["ticket"] <= max_ticket)
    ]
    hits.sort(key=lambda it: it["rating"], reverse=True)

    logger.info(
        "search_attractions: %s keyword=%s max_ticket=%s category=%s → 命中 %s / 候选 %s",
        city,
        keyword,
        max_ticket,
        category,
        len(hits),
        len(items),
    )
    return {"city": city, "total": len(hits), "items": hits[:limit]}


@mcp.tool()
def search_around(
    city: str,
    latitude: float,
    longitude: float,
    radius_km: float = 2.0,
    keyword: str | None = None,
    limit: int = 10,
    min_rating: float = 4.0,
) -> AttractionList:
    """搜某个坐标周边的景点，用于"给某一天的行程补点"。

    和 search_attractions 的区别：那个是按全城热门，这个按地理半径。
    以"当天已有景点的中心"为圆心调本工具，返回的候选才在同一片区。

    参数：
        city        城市名（同时也用来挡掉跨城的同名 POI）
        latitude    纬度，如 23.1267（项目内部统一用"纬度在前"）
        longitude   经度，如 113.245
        radius_km   半径（公里），0.2~20，默认 2
        keyword     可选，在半径内再按关键词筛（如"博物馆"）
        limit       最多返回几条，1~20，默认 10
        min_rating  评分下限，默认 4.0；老城区半径里混着大量"XX号民居"（2~3 分），
                    挡掉它们才轮得到真景点。全被挡光时会退回未过滤的列表，不会返回空。

    返回：{city, total, items}，items 按评分从高到低。

    报错：半径超范围、或这个圆里没有可用的景点，都抛 ValueError 并说明是哪一种。
    """
    if not 1 <= limit <= 20:
        msg = f"limit 只支持 1~20，收到 {limit}"
        raise ValueError(msg)
    if not 0.2 <= radius_km <= 20:
        msg = f"radius_km 只支持 0.2~20，收到 {radius_km}"
        raise ValueError(msg)
    if not 0 <= min_rating <= 5:
        msg = f"min_rating 只支持 0~5，收到 {min_rating}"
        raise ValueError(msg)
    if not -90 <= latitude <= 90 or not -180 <= longitude <= 180:
        msg = f"坐标不合法：({latitude}, {longitude})"
        raise ValueError(msg)

    pois = _search_around_pois(
        city,
        latitude,
        longitude,
        int(radius_km * 1000),
        keyword or "",
    )
    items = [
        _to_attraction(city, poi)
        for poi in pois
        if (_is_attraction(poi) or (_is_named_exactly(poi, keyword) and _has_location(poi)))
        and _belongs_to_city(poi, city)
    ]
    # 老城区半径内会混进大量"XX号民居""XX巷15号"这类门牌级 POI（评分普遍 2~3 分），
    # 把真正的景点挤出前 10。按评分过一道，只留"值得专门去一趟"的。
    ranked = sorted(items, key=lambda it: it["rating"], reverse=True)
    good = [it for it in ranked if it["rating"] >= min_rating] or ranked
    if not good:
        msg = f"{city} ({latitude:.4f},{longitude:.4f}) 周边 {radius_km} 公里内没查到景点，可以把半径放宽一点"
        raise ValueError(msg)

    logger.info(
        "search_around: %s (%.4f,%.4f) %.1fkm → 过滤后 %s / 原始 %s",
        city,
        latitude,
        longitude,
        radius_km,
        len(good),
        len(items),
    )
    return {"city": city, "total": len(good), "items": good[:limit]}


@mcp.tool()
def get_attraction_detail(city: str, name: str) -> Attraction:
    """按名称精确查一个景点的详情，用于确认门票和游玩时长。

    参数：
        city  城市名，如「杭州」
        name  景点全名，如「西湖」「灵隐寺」；与搜索结果里的 name 一致最好

    返回：单个景点；找不到时报错并提示同城有哪些可选。
    """
    # 先在"同城候选"里找：规划时通常刚 search 过，这一步直接吃缓存，不再发请求
    pool = _amap_attractions(city, None)
    found = _pick_by_name(pool, name)
    if found is not None:
        logger.info("get_attraction_detail: %s / %s → %s（同城候选）", city, name, found["name"])
        return found

    # 泛搜一页只有 25 条，冷门景点不在其中：再用全名查一次
    precise = _amap_attractions(city, name)
    found = _pick_by_name(precise, name)
    if found is not None:
        logger.info("get_attraction_detail: %s / %s → %s（全名搜索）", city, name, found["name"])
        return found

    available = "、".join(it["name"] for it in pool[:5]) or "（高德没有返回任何景点）"
    msg = f"{city} 没有叫「{name}」的景点。可选：{available}"
    raise ValueError(msg)


# ══════════════════════════════════════════════════════════════════
# 自检：不启 server，直接跑一次真实取数看通不通（需联网 + AMAP_API_KEY）
# ══════════════════════════════════════════════════════════════════


def _selfcheck() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    print("=" * 60)
    print("attraction server 取数测试（直接调函数，不起 MCP 服务）")
    print("=" * 60)

    city = "广州"
    try:
        res = search_attractions(city, limit=8)
    except (ValueError, RuntimeError) as exc:
        print(f"\n取数失败：{exc}")
        print("提示：确认 .env 里 AMAP_API_KEY 是高德「Web服务」Key，且能访问 restapi.amap.com")
        return 1

    print(f"\n{city} 景点：total={res['total']}，返回 {len(res['items'])} 条（按评分排）")
    for s in res["items"]:
        print(f"  {s['rating']:<4} {s['name']}  [{s['category']}]  {s['area']}")
        print(f"       坐标 ({s['lat']:.5f}, {s['lng']:.5f})   {s['duration_hours']}h  门票 ¥{s['ticket']}")
        print(f"       {s['tags']}")
        print(f"       {s['tips']}")

    with_coords = sum(1 for s in res["items"] if s["lat"] or s["lng"])
    print(f"\n坐标覆盖率：{with_coords}/{len(res['items'])}（0.0 表示该 POI 没给坐标）")

    try:
        detail = get_attraction_detail(city, res["items"][0]["name"])
    except (ValueError, RuntimeError) as exc:
        print(f"\n详情查询失败：{exc}")
        return 1
    print(f"\n详情复用：{detail['name']} —— {detail['tips']}")

    print("\n成功：拿到真实景点数据")
    return 0


if __name__ == "__main__":
    if "--selfcheck" in sys.argv:
        sys.exit(_selfcheck())
    mcp.run()
