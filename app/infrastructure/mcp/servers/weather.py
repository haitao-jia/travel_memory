"""MCP Server：天气查询

== 这个文件干什么 ==

把"查天气"这件事变成一个 **MCP 工具**，让 LLM 能直接调。
MCP（Model Context Protocol）就是"给模型用的 USB 接口"：
    · 每个 server 声明几个 tool（名字 + 参数 + 说明）
    · 模型看到说明后自己决定调哪个、传什么参数
    · 结果是结构化 JSON，不用模型去猜

本 server 对外提供两个 tool：
    get_weather(city, travel_date)          → 某城某天
    get_forecast(city, start_date, days)    → 某城连续几天

== 数据来自哪 ==

全部走**高德开放平台**（`restapi.amap.com`），国内直连，不需要代理：
    1. 城市名 → adcode           /v3/geocode/geo
    2. adcode → 逐日预报          /v3/weather/weatherInfo?extensions=all

代价说清楚：高德 `extensions=all` 只给**今天起 4 天**预报，也不提供降水概率，
所以 `precipitation_prob` 固定为 None（前端判空就不显示这一项），
超出 4 天的行程只能拿到覆盖得到的部分，拿不到的日期直接不返回。

本文件不做任何模拟兜底：查不到就报错，由 client 转成 ok=False。

== 怎么单独跑 ==

    # 1) 不启 server，直接取一条真实数据看通不通（需联网 + AMAP_API_KEY）
    python -m app.infrastructure.mcp.servers.weather --selfcheck

    # 2) 作为 MCP server 起在 stdio 上（给 client 用；手动跑会一直等输入）
    python -m app.infrastructure.mcp.servers.weather

== 返回值长什么样（其余 server 都照这个形状来）==

    {
      "city": "杭州",
      "travel_date": "2026-11-20",
      "condition": "多云",          # 白天/夜间不同时会写成「小雨转阴」
      "temp_low": 12,               # ℃
      "temp_high": 20,              # ℃
      "precipitation_prob": None,   # 高德不给概率，固定 None
      "wind": "北风 1-3级",
      "advice": "早晚偏凉，带件外套",   # 一句人话建议，给 LLM 复述用
      "source": "amap",             # 数据来源
    }
"""

from __future__ import annotations

import logging
import sys
import time
from datetime import date, timedelta
from typing import Any

from mcp.server.fastmcp import FastMCP

# 注意：必须用 typing_extensions.TypedDict，不能用 typing.TypedDict ——
# Python < 3.12 时 pydantic 拿到 typing.TypedDict 会直接报
# PydanticUserError: Please use `typing_extensions.TypedDict` instead
from typing_extensions import TypedDict

from app.core.config import settings
from app.infrastructure.mcp.http import get_json

logger = logging.getLogger(__name__)

# 高德的 key 是走 URL query 传的，httpx 自己会在 INFO 级别把整条 URL 打出来，
# 等于把 AMAP_API_KEY 写进日志。压到 WARNING，密钥就不会落盘。
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

# FastMCP 实例：名字会出现在 client 的 list_tools 结果里
mcp = FastMCP("weather")


# ══════════════════════════════════════════════════════════════════
# 返回结构：TypedDict 让 mypy 能查字段名拼错，也能被 FastMCP 转成 schema
# ══════════════════════════════════════════════════════════════════


class WeatherDay(TypedDict):
    """单日天气。"""

    city: str
    travel_date: str
    condition: str
    temp_low: int
    temp_high: int
    precipitation_prob: int | None  # 高德不提供，固定 None
    wind: str
    advice: str
    source: str  # 数据来源，固定 "amap"


class ForecastResult(TypedDict):
    """连续多日天气。"""

    city: str
    days: list[WeatherDay]


# ══════════════════════════════════════════════════════════════════
# 高德接口配置
# ══════════════════════════════════════════════════════════════════

_GEOCODE_URL = "https://restapi.amap.com/v3/geocode/geo"
_WEATHER_URL = "https://restapi.amap.com/v3/weather/weatherInfo"
_CACHE_TTL = 30 * 60
# 高德 extensions=all 的口径：今天起 4 天。写死成常量，校验和提示共用一份
_MAX_FORECAST_DAYS = 4

# 城市名 → adcode 的进程内缓存。adcode 不会变，所以不设过期时间
_ADCODE_CACHE: dict[str, str] = {}

# 缓存：key = 城市|起始日|天数，value = (写入时刻, 结果)。30 分钟内同参数不打接口
_CACHE: dict[str, tuple[float, list[WeatherDay]]] = {}


# ══════════════════════════════════════════════════════════════════
# 内部工具函数（不是 tool，模型看不到）
# ══════════════════════════════════════════════════════════════════


def _api_key() -> str:
    """读高德 Key，没配就直接报错，别拿空 key 去请求。"""
    key = settings.amap_api_key.strip()
    if not key:
        msg = "AMAP_API_KEY 未配置：请在 .env 填高德「Web服务」类型的 Key"
        raise RuntimeError(msg)
    return key


def _parse_date(raw: str) -> date:
    """校验并解析 YYYY-MM-DD；格式不对就直接报错，别把脏参数往下传。

    用 date 而不是 datetime：日期没有"时刻"，也不带时区，
    自然就避开了 ruff 的 DTZ007（naive datetime）和跨时区歧义。
    """
    try:
        return date.fromisoformat(raw.strip())
    except ValueError:
        msg = f"日期格式应为 YYYY-MM-DD，收到的是「{raw}」"
        raise ValueError(msg) from None


def _advice(condition: str, low: int, high: int) -> str:
    """把数值翻译成一句人话，给 LLM 直接复述给用户。

    用子串判断而不是精确匹配：高德的天气现象是"阴转多云""小雨转晴"这类组合词，
    只认单个词会漏判。
    """
    if "雨" in condition or "雪" in condition:
        return "有降水，记得带伞，行程留室内备选"
    if high >= 33:
        return "白天偏热，准备好防晒和补水"
    if low <= 0:
        return "低于冰点，羽绒服和保暖内衣都用得上"
    if high - low >= 10:
        return "早晚温差大，带件外套分层穿"
    return "温度舒适，正常出行即可"


def _temp(cast: dict[str, Any], key: str) -> int:
    """从一行 cast 里取温度。

    高德同时给 `daytemp`（整数串）和 `daytemp_float`（小数字串），优先用 float 版本；
    解析失败退 0 —— 不编造温度。
    """
    raw = cast.get(f"{key}_float") or cast.get(key) or 0
    try:
        return round(float(raw))
    except (TypeError, ValueError):
        return 0


def _wind_text(cast: dict[str, Any]) -> str:
    """高德直接给「风向 + 风力等级」，拼成一句人话；白天夜间不同向时写成「北风转东北风」。"""
    day_dir = str(cast.get("daywind") or "").strip()
    day_power = str(cast.get("daypower") or "").strip()
    night_dir = str(cast.get("nightwind") or "").strip()

    if not day_dir:
        return "风力未知"

    text = f"{day_dir}风 {day_power}级" if day_power else f"{day_dir}风"
    if night_dir and night_dir != day_dir:
        text += f"转{night_dir}风"
    return text


def _to_day(city: str, cast: dict[str, Any]) -> WeatherDay:
    """高德的一行 cast → WeatherDay。

    字段对应：date→travel_date、dayweather/nightweather→condition、
    nighttemp/daytemp→temp_low/temp_high、daywind+daypower→wind。
    """
    day_wx = str(cast.get("dayweather") or "").strip()
    night_wx = str(cast.get("nightweather") or "").strip()
    if not day_wx:
        condition = "未知"
    elif day_wx == night_wx:
        condition = day_wx
    else:
        condition = f"{day_wx}转{night_wx}"

    low = _temp(cast, "nighttemp")
    high = max(_temp(cast, "daytemp"), low)

    return {
        "city": city,
        "travel_date": str(cast.get("date") or ""),
        "condition": condition,
        "temp_low": low,
        "temp_high": high,
        "precipitation_prob": None,
        "wind": _wind_text(cast),
        "advice": _advice(condition, low, high),
        "source": "amap",
    }


def _resolve_adcode(city: str) -> str:
    """城市名 → adcode（高德的城市编码，天气接口只认它）。

    为什么不在代码里写死城市表：写死只能覆盖少数几城，而"能查任意目的地"
    是这个 server 该有的能力；写死还得每个模块各抄一份，改一处忘另一处。
    """
    key = city.strip()
    if not key:
        msg = "城市名不能为空"
        raise ValueError(msg)

    cached = _ADCODE_CACHE.get(key)
    if cached:
        return cached

    params = {"address": key, "key": _api_key()}
    payload = get_json(_GEOCODE_URL, params)
    if payload.get("status") != "1":
        msg = f"高德地理编码失败：{payload.get('info')}（{payload.get('infocode')}）"
        raise RuntimeError(msg)

    geocodes: list[dict[str, Any]] = payload.get("geocodes") or []
    if not geocodes:
        msg = f"没找到城市「{city}」，换个写法再试（如「广州市」或英文名）"
        raise ValueError(msg)

    first = geocodes[0]
    adcode = str(first.get("adcode") or "").strip()
    if not adcode:
        msg = f"城市「{city}」没拿到 adcode（只匹配到「{first.get('formatted_address', '')}」）"
        raise ValueError(msg)

    _ADCODE_CACHE[key] = adcode
    logger.info("地理编码：%s → adcode %s（%s）", city, adcode, first.get("formatted_address", ""))
    return adcode


def _fetch_casts(adcode: str) -> list[dict[str, Any]]:
    """一次 weatherInfo 请求，返回原始 casts（通常 4 条，日期递增）。"""
    params = {"city": adcode, "extensions": "all", "key": _api_key()}
    payload = get_json(_WEATHER_URL, params)
    if payload.get("status") != "1":
        msg = f"高德天气失败：{payload.get('info')}（{payload.get('infocode')}）"
        raise RuntimeError(msg)

    forecasts: list[dict[str, Any]] = payload.get("forecasts") or []
    casts: list[dict[str, Any]] = (forecasts[0].get("casts") or []) if forecasts else []
    if not casts:
        msg = f"高德天气没有返回预报数据（检查 adcode {adcode} 是否正确）"
        raise RuntimeError(msg)
    return casts


def _request_forecast(city: str, start: date, days: int) -> list[WeatherDay]:
    """取「start 起 days 天」，带 30 分钟内存缓存。

    为什么按窗口查而不是逐天查：一次请求就能拿全整段，省往返；
    也避免同一次行程里不同天拿到不同时刻的预报，前后矛盾。

    高德只覆盖今天起 4 天，所以不够的天数不报错、直接少返回：
    宁可给 2 天的真实预报，也不要因为第 3 天取不到就把整段天气丢掉。
    一条都匹配不到才报错。
    """
    today = date.today()
    offset = (start - today).days
    if offset < 0:
        msg = f"高德天气预报不含过去日期，无法查询 {start.isoformat()}"
        raise ValueError(msg)
    if offset >= _MAX_FORECAST_DAYS:
        msg = (
            f"高德天气预报只覆盖今天起 {_MAX_FORECAST_DAYS} 天，"
            f"无法查询 {start.isoformat()}"
        )
        raise ValueError(msg)

    cache_key = f"{city}|{start.isoformat()}|{days}"
    hit = _CACHE.get(cache_key)
    if hit and time.monotonic() - hit[0] < _CACHE_TTL:
        logger.info("命中缓存：%s %s × %d 天", city, start.isoformat(), days)
        return hit[1]

    adcode = _resolve_adcode(city)
    casts = _fetch_casts(adcode)

    wanted = {(start + timedelta(days=i)).isoformat() for i in range(days)}
    result = [_to_day(city, cast) for cast in casts if str(cast.get("date") or "") in wanted]

    if not result:
        msg = (
            f"高德没有给出 {start.isoformat()} 起的预报"
            f"（这次只拿到 {len(casts)} 天，发布日期 {casts[0].get('date')}）"
        )
        raise RuntimeError(msg)

    if len(result) < days:
        logger.warning(
            "高德只覆盖到 %s，本次 %s 起 %d 天中缺 %d 天",
            casts[-1].get("date"),
            start.isoformat(),
            days,
            days - len(result),
        )

    _CACHE[cache_key] = (time.monotonic(), result)
    logger.info("高德取数：%s %s 起 %d 天（实得 %d 天）", city, start.isoformat(), days, len(result))
    return result


# ══════════════════════════════════════════════════════════════════
# 对外 tool（模型能看到的只有这两个）
# 注意：docstring 就是给 LLM 看的"使用说明"，写清楚参数含义和边界
# ══════════════════════════════════════════════════════════════════


@mcp.tool()
def get_weather(city: str, travel_date: str) -> WeatherDay:
    """查询某个城市某一天的天气，用于出发前判断穿什么、带不带伞。

    参数：
        city         城市名，任意城市均可，如「杭州」「拉萨」，内部自动做地理编码
        travel_date  日期，格式 YYYY-MM-DD，如「2026-11-20」

    返回：天气 + 温度区间 + 风力 + 一句出行建议。
    说明：真实预报（高德开放平台），只覆盖今天起 4 天；超出范围会报错。
    """
    start = _parse_date(travel_date)
    result = _request_forecast(city, start, 1)[0]
    logger.info(
        "get_weather: %s %s → %s %s~%s℃",
        city,
        travel_date,
        result["condition"],
        result["temp_low"],
        result["temp_high"],
    )
    return result


@mcp.tool()
def get_forecast(city: str, start_date: str, days: int = 3) -> ForecastResult:
    """查询某个城市从某天起连续几天的天气，用于排行程时避开雨天。

    参数：
        city        城市名，任意城市均可，如「杭州」「拉萨」
        start_date  起始日期，格式 YYYY-MM-DD
        days        连续天数，1~7，默认 3；超出 4 天的部分拿不到就少返回

    返回：days 列表，每项字段同 get_weather。
    """
    if not 1 <= days <= 7:
        msg = f"days 只支持 1~7，收到 {days}"
        raise ValueError(msg)

    start = _parse_date(start_date)
    return {"city": city, "days": _request_forecast(city, start, days)}


# ══════════════════════════════════════════════════════════════════
# 自检：不启 server，直接跑一次真实取数看通不通
# ══════════════════════════════════════════════════════════════════


def _selfcheck() -> int:
    """自检：只验一件事——能不能真的取到一条天气数据（需联网 + AMAP_API_KEY）。"""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    # 用"本机今天 + 1 天"而不是写死日期：写死的日期迟早会滑出 4 天窗口
    probe_day = (date.today() + timedelta(days=1)).isoformat()

    print(f"取数测试：广州 {probe_day}")
    try:
        day = get_weather("广州", probe_day)
    except (ValueError, RuntimeError) as exc:
        print(f"失败  {type(exc).__name__}: {exc}")
        print("提示：确认 .env 里 AMAP_API_KEY 是高德「Web服务」类型的 Key，且能访问 restapi.amap.com")
        return 1

    for key, value in day.items():
        print(f"  {key}: {value}")
    print("成功：拿到真实数据")
    return 0


if __name__ == "__main__":
    # `--selfcheck` 用来自测；不带参数时按标准方式把 server 起在 stdio 上
    if "--selfcheck" in sys.argv:
        sys.exit(_selfcheck())
    mcp.run()
