"""MCP 层共用的 HTTP 取数小工具（不放 servers/ 下：那里一个文件 = 一个可独立启动的 server）。

为什么不复用 httpx 内置的 retries：本机走代理访问境外接口时，实测约 1/5 的请求会在
TLS 握手阶段超时（成功的那几次也要 2~8 秒）。这类抖动发生在"连接建立"阶段，
httpx 自己那套重试接不住，所以这里显式重试到 _RETRIES 次；
全失败抛 RuntimeError，绝不返回编造的数据。

谁在用：servers/weather.py（Nominatim 地理编码 + Open-Meteo 预报）、servers/attraction.py（高德 POI）。
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

import httpx

logger = logging.getLogger(__name__)

_TIMEOUT = 8.0
_RETRIES = 4


def get_json(
    url: str,
    params: Mapping[str, str | float],
    headers: Mapping[str, str] | None = None,
) -> Any:
    """GET → 解析后的 JSON（dict 或 list 都可能，由调用方按接口约定接收）。

    返回值故意是 Any：Nominatim 回 list、Open-Meteo 回 dict、高德回 dict 外套 pois 数组，
    各自的形状在调用方那里收窄，公共层不替它们猜。
    """
    last_error = "未知"
    for attempt in range(1, _RETRIES + 1):
        try:
            with httpx.Client(timeout=_TIMEOUT, headers=headers) as client:
                resp = client.get(url, params=params)
        except httpx.TransportError as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            logger.warning("网络失败 %d/%d：%s", attempt, _RETRIES, last_error)
            continue

        if resp.status_code != 200:
            msg = f"{url} 返回 {resp.status_code}：{resp.text[:200]}"
            raise RuntimeError(msg)

        return resp.json()

    msg = f"{url} 连续 {_RETRIES} 次网络失败，最后一次：{last_error}"
    raise RuntimeError(msg)
