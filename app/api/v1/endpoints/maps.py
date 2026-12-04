"""app/api/v1/endpoints/maps.py —— 地图选位置用的两个代理端点

== 为什么要有后端这一层 ==

高德 Key 是「Web服务」类型的**服务端** Key。前端要是直接去 restapi.amap.com
搜地址，Key 就写进了浏览器请求（F12 里一条一条看得到，谁都能抄走）。
所以搜索和反查都从这里转发，Key 只待在 .env 里，响应里也绝不回显。

== 坐标基准 ==

高德返回 GCJ-02，跟高德瓦片同一套；spots 表里存的也是 GCJ-02。
所以前端把这里的 lat/lng 直接交给 Leaflet 就能落在正确位置，不用做偏移纠正。

== 为什么端点写成同步 def ==

底下的 get_json 是阻塞的 httpx（带 4 次重试，MCP 层统一用它）。
写成 async def 会卡住整个事件循环，而同步 def 在 FastAPI 里跑线程池，正合适。
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Query

from app.api.v1.schemas import PlaceOut, PlaceSearchOut, RegeoOut
from app.core.config import settings
from app.core.exceptions import AppException
from app.infrastructure.mcp.http import get_json

logger = logging.getLogger(__name__)

router = APIRouter()

# 高德 v5 的 POI 检索 / v3 的逆地理编码与城市名解析
_PLACE_URL = "https://restapi.amap.com/v5/place/text"
_REGEO_URL = "https://restapi.amap.com/v3/geocode/regeo"
_CITY_URL = "https://restapi.amap.com/v3/geocode/geo"


def _key() -> str:
    """取 Key。没配就直接说清楚，别让前端收到一条看不懂的高德错误。"""
    key = settings.amap_api_key.strip()
    if not key:
        raise AppException(
            "地图服务未配置：.env 里缺 AMAP_API_KEY（高德「Web服务」类型的 Key）",
            context={"env": "AMAP_API_KEY"},
        )
    return key


def _split_location(raw: object) -> tuple[float, float] | None:
    """高德的 location 是 "lng,lat" 字符串（注意不是 lat,lng）。解析失败返回 None。"""
    text = str(raw or "")
    if "," not in text:
        return None
    lng_text, lat_text = text.split(",", 1)
    try:
        return float(lat_text), float(lng_text)
    except ValueError:
        return None


# 城市名 → 中心坐标的缓存。只存查到的，查空的不要缓存：
# 网络抖一下没查到，下次写游迹还应该再试一次，而不是永远当成"没有坐标"
_CITY_KNOWN: dict[str, tuple[float, float]] = {}


def city_center(name: str) -> tuple[float, float] | None:
    """城市名 → (lat, lng)，GCJ-02。

    写游迹时"只填了城市、没给坐标"就用它补一个城市中心点，落库跟着一起存，
    地图和轨迹下次就不用再猜。查不到返回 None，调用方照常保存，不挡写入。
    """
    city = name.strip()
    if not city:
        return None
    if city in _CITY_KNOWN:
        return _CITY_KNOWN[city]

    try:
        payload = get_json(_CITY_URL, {"key": _key(), "address": city, "city": city})
    except Exception:  # 高德挂了不该让"写游迹"失败
        logger.warning("城市坐标查询失败：%s", city, exc_info=True)
        return None
    if str(payload.get("status")) != "1":
        logger.info("城市坐标查不到：%s（info=%s）", city, payload.get("info"))
        return None

    for geo in payload.get("geocodes") or []:
        point = _split_location(geo.get("location"))
        if point:
            _CITY_KNOWN[city] = point
            return point
    return None


@router.get("/search", response_model=PlaceSearchOut, summary="按关键词搜地点（日记选位置用）")
def search_place(
    q: str = Query(min_length=1, max_length=40, description="关键词，如「沙面岛」"),
    city: str = Query(default="", max_length=20, description="限定城市；空 = 全国范围"),
    limit: int = Query(default=8, ge=1, le=20, description="最多返回几条"),
) -> PlaceSearchOut:
    """关键词 → 候选地点列表。

    默认按城市限定搜索（表单传这趟行程的 destination）：
    不限定的话，搜「西湖」可能给到惠州那个同名点，用户在地图上完全对不上。
    """
    params: dict[str, str | float] = {
        "key": _key(),
        "keywords": q,
        "page_size": str(limit),
        "page_num": "1",
    }
    # city_limit 只有给了 region 才有意义，空城市时不要传
    if city:
        params["region"] = city
        params["city_limit"] = "true"

    payload = get_json(_PLACE_URL, params)
    if str(payload.get("status")) != "1":
        raise AppException(
            f"地图搜索失败：{payload.get('info')}（infocode={payload.get('infocode')}）",
            context={"query": q, "city": city},
        )

    places: list[PlaceOut] = []
    for poi in (payload.get("pois") or [])[:limit]:
        point = _split_location(poi.get("location"))
        if point is None:
            # 少数 POI 没有坐标（高德只给了地址串），这种点选了也落不到图上，跳过
            continue
        lat, lng = point
        places.append(
            PlaceOut(
                name=str(poi.get("name") or "").strip(),
                address=str(poi.get("address") or "").strip(),
                district=str(poi.get("adname") or "").strip(),
                lat=lat,
                lng=lng,
            )
        )
    logger.info("地图搜索：%s（city=%s）→ %d 条", q, city or "-", len(places))
    return PlaceSearchOut(query=q, places=places)


@router.get("/regeo", response_model=RegeoOut, summary="经纬度反查地址（点图后回填名字）")
def regeo(
    lat: float = Query(ge=-90, le=90, description="纬度（GCJ-02）"),
    lng: float = Query(ge=-180, le=180, description="经度（GCJ-02）"),
) -> RegeoOut:
    """点在地图上那一点是什么地方。

    逆地理编码偶尔查不到（郊野、海上、新建路段），这时 address 回空串，
    前端就显示"地图选点"——不是错误，位置坐标照样能用。
    """
    payload = get_json(
        _REGEO_URL,
        {
            "key": _key(),
            # 注意顺序：高德要 "lng,lat"
            "location": f"{lng},{lat}",
            "extensions": "base",
        },
    )
    if str(payload.get("status")) != "1":
        raise AppException(
            f"地址反查失败：{payload.get('info')}（infocode={payload.get('infocode')}）",
            context={"lat": lat, "lng": lng},
        )

    address = (payload.get("regeocode") or {}).get("formatted_address")
    # 查不到时高德给的是 []（空数组），不是字符串；统一收成空串
    address = address if isinstance(address, str) else ""
    return RegeoOut(address=address, lat=lat, lng=lng)
