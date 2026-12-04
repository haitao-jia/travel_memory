"""从广州市文旅局官网抓"线路型"攻略，解析成结构化数据 —— 本轮只解析，不写库

== 这个文件干什么 ==

`seed_guides.py` 灌的是"目录型"攻略（维基导游的 POI 罗列），回答不了
"一天串哪几个点、按什么顺序走"。本脚本补的就是这一块：

    官网页面 → 抽成行 → 按状态机切出 20 条线路 → 拆点位串 → 落 JSON

本轮停在"落 JSON"这一步。编码入库（bge → text_collection）等 JSON 人工核对完
再写，避免景点名拆错了还往库里灌，之后清库更麻烦。

== 数据是哪来的 ==

广州市文化广电旅游局官网公开发布的「20 条暑期精选旅游线路」（2026-07-13）：

    https://wglj.gz.gov.cn/gkmlpt/content/10/10898/mpost_10898321.html

选这一批的理由（另外三批已对比过）：
    ① 点位串是纯文本（`游玩点位：A→B→C`），不是印在海报图片里
    ② 三段式固定：`线路N（某区）：线路名` → `线路介绍：` → `游玩点位：`
    ③ 唯一带"区级"标签的一批（越秀区 / 荔湾区 / 从化区…）
    ④ 2026 年 7 月发布，点位最新（"读懂广州"那批停在 2022 年）

国内站点，**不要走代理**。所以 httpx 客户端显式 trust_env=False ——
本机如果设了 HTTPS_PROXY（抓维基导游时必须设），走代理反而连不上 gz.gov.cn。

== 为什么用状态机，而不是一条大正则 ==

页面的行结构是固定的，但行内容长度不一（有的线路介绍只有 40 字，有的 130 字），
而且中间夹着「微信图片_20260710171403_7496_37」这类图片占位文本。
正则一把梭很难写对；按行扫、记一个"当前在收介绍还是收点位"的状态，更好维护：

    遇到 `线路N（区）：名称`     → 开一条新线路
    遇到 `线路介绍：`            → 状态切到 intro
    遇到 `游玩点位：`            → 状态切到 spots
    遇到篇章主题（红韵人文…）    → 记下主题，并给上一条线路收尾

== 点位串怎么拆 ==

一堆景点名用 `→` 连成一行，先整行拼起来，按 `→` 切开。

括号是个坑，两个括号长得一样但意思完全不同：

    广州艺术博物院（广州美术馆）        → 括号里是同一个地方的别称
    永庆坊（粤剧艺术博物馆、李小龙祖居）  → 括号里是另外两个景点

所以第一版**两种都存**：spot 保留原文 `raw`，同时拆出括号外的 `name` 和括号内的
`note`。人工核对时一眼能看出是哪种，后面入库用哪个字段再定 —— 现在做语义判断
（这个括号是别名还是子景点）既容易错，也没必要，20 条人工过一遍更快。

== 怎么用 ==

    python -m scripts.seed_routes --raw-text    # 只看抽出来的行，核对解析前置是否对
    python -m scripts.seed_routes               # 跑完整解析，落 JSON
    python -m scripts.seed_routes --url <其他批次页> --out <别的文件名>

输出默认写到 scripts/data/gz_routes_2026summer.json。
"""

from __future__ import annotations

import argparse
import html as html_lib
import json
import logging
import re
import sys
import time
from pathlib import Path
from typing import Any

import httpx

logger = logging.getLogger(__name__)

# ── 数据源 ──
_URL = "https://wglj.gz.gov.cn/gkmlpt/content/10/10898/mpost_10898321.html"
_UA = "TravelAgentRouteSeed/1.0 (local development script)"
_TIMEOUT = 30.0
_RETRIES = 3
_RETRY_BACKOFF = 3.0

# 页面里的四个篇章主题，原文是加粗的独立一行。用来给线路打标签
_THEMES: tuple[str, ...] = ("红韵人文", "自然生态", "科创实践", "亲子潮玩")

# 城市名必须和 attraction / accommodation / weather 三个 server 一致，
# 否则 guide_rag 的 metadata["city"] 过滤会搜不到
_CITY = "广州"

# ── 正则 ──
# 块级标签 → 换行，这样才能把 HTML 还原成"一行一段"的结构
_BLOCK_BREAK = re.compile(r"</p\s*>|</div\s*>|</h[1-6]\s*>|</li\s*>|<br[^>]*>", re.IGNORECASE)
_ANY_TAG = re.compile(r"<[^>]+>")
# 线路标题行：线路1（越秀区）：红迹寻踪・五脉汇心阅羊城
_HEAD = re.compile(r"线路\s*([0-9]+)\s*（([^）]+)）\s*：\s*(.*)")
# 图片占位文本，形如「微信图片_20260710171403_7496_37」
_IMG_NOISE = re.compile(r"^微信图片_[0-9_]+$")
# 点位分隔符。A 页只有 →，另外两个批次用 -- 和 ——，这里一并认下，方便以后复用
_SPOT_SEP = re.compile(r"→|—+|-{2,}")
# 括号：中文全角优先，半角兜底
_PAREN = re.compile(r"^([^（()）]*?)[（(]([^）)]*)[）)]")


def _fetch(url: str) -> str:
    """抓页面 HTML，失败重试。国内站点，不走代理。"""
    last_exc: Exception | None = None
    for attempt in range(1, _RETRIES + 1):
        try:
            with httpx.Client(
                timeout=_TIMEOUT,
                # 关键：trust_env=False 让 httpx 忽略 HTTPS_PROXY。
                # 本机为抓维基导游设了 7897 代理，走代理反而访问不了 gz.gov.cn
                trust_env=False,
                follow_redirects=True,
                headers={"User-Agent": _UA},
            ) as client:
                resp = client.get(url)
                resp.raise_for_status()
                return resp.text
        except httpx.HTTPError as exc:
            last_exc = exc
            logger.warning("抓取失败 %d/%d：%s: %s", attempt, _RETRIES, type(exc).__name__, exc)
            if attempt < _RETRIES:
                time.sleep(_RETRY_BACKOFF)
    msg = f"连续 {_RETRIES} 次抓取失败：{last_exc}"
    raise RuntimeError(msg)


def _html_to_lines(raw: str) -> list[str]:
    """HTML → 一行一段的纯文本。去掉空行和图片占位。"""
    text = _BLOCK_BREAK.sub("\n", raw)
    text = _ANY_TAG.sub("", text)
    text = html_lib.unescape(text)

    lines: list[str] = []
    for line in text.split("\n"):
        stripped = line.strip()
        if not stripped:
            continue
        if _IMG_NOISE.match(stripped):
            continue
        lines.append(stripped)
    return lines


def _split_spot(raw: str) -> tuple[str, str]:
    """把一个点位拆成（主名, 括号内备注）。

    「广州艺术博物院（广州美术馆）」→ ("广州艺术博物院", "广州美术馆")
    「永庆坊（粤剧艺术博物馆、李小龙祖居）」→ ("永庆坊", "粤剧艺术博物馆、李小龙祖居")
    没有括号时备注为空串。
    """
    raw = raw.strip().rstrip("。")
    match = _PAREN.match(raw)
    if match:
        return match.group(1).strip(), match.group(2).strip()
    return raw, ""


def parse_routes(lines: list[str]) -> list[dict[str, Any]]:
    """按行扫，切出每条线路的 名称 / 区 / 主题 / 介绍 / 点位。"""
    routes: list[dict[str, Any]] = []
    theme = ""
    cur: dict[str, Any] | None = None
    state: str | None = None  # "intro" | "spots"

    def flush() -> None:
        nonlocal cur, state
        if cur is not None:
            routes.append(cur)
        cur = None
        state = None

    for line in lines:
        # 篇章主题行：给已有线路收尾，再记住当前主题
        if line in _THEMES:
            theme = line
            flush()
            continue

        # 线路标题行
        match = _HEAD.search(line)
        if match:
            flush()
            cur = {
                "no": int(match.group(1)),
                "district": match.group(2).strip(),
                "name": match.group(3).strip(),
                "theme": theme,
                "intro": "",
                "spot_lines": [],
            }
            continue

        if cur is None:
            # 第一条线路之前的导语、图片说明等，一律跳过
            continue

        # 标签行：可能写成「线路介绍：」也可能写成「线路介绍」
        if line.rstrip("：:") == "线路介绍":
            state = "intro"
            continue
        if line.rstrip("：:") == "游玩点位":
            state = "spots"
            continue

        if state == "intro":
            cur["intro"] += line
        elif state == "spots":
            cur["spot_lines"].append(line)

    flush()
    return routes


def _finalize(route: dict[str, Any]) -> dict[str, Any]:
    """把内部字段拼成对外结构：一条线路 → 可直接核对/入库的记录。"""
    spot_text = "".join(route["spot_lines"]).rstrip("。")
    parts = [s.strip() for s in _SPOT_SEP.split(spot_text)]
    spots = []
    for part in parts:
        if not part:
            continue
        name, note = _split_spot(part)
        if name:
            spots.append({"raw": part, "name": name, "note": note})

    return {
        "route_id": f"gz-summer-{route['no']:02d}",
        "no": route["no"],
        "city": _CITY,
        "district": route["district"],
        "theme": route["theme"],
        "name": route["name"],
        "days": 1,  # 官方这批全部是一日线，写死；以后有多日线再改
        "spots": spots,
        "spot_count": len(spots),
        "intro": route["intro"].strip(),
        "source": "广州市文化广电旅游局",
        "url": _URL,
        "published": "2026-07-13",
    }


def _report(routes: list[dict[str, Any]]) -> None:
    """打印一份摘要，让人不用开 JSON 也能判断解析对不对。"""
    print(f"\n解析出 {len(routes)} 条线路\n")
    print(f"{'编号':<6}{'区':<8}{'主题':<8}{'点数':<5}线路名")
    print("-" * 62)
    for route in routes:
        print(
            f"{route['no']:<6}{route['district']:<8}{route['theme'] or '-':<8}"
            f"{route['spot_count']:<5}{route['name']}"
        )

    print("\n异常检查：")
    problems = 0
    for route in routes:
        if route["spot_count"] == 0:
            print(f"  !! 线路{route['no']} 点位为空")
            problems += 1
        if not route["intro"]:
            print(f"  !! 线路{route['no']} 介绍为空")
            problems += 1
        if not route["theme"]:
            print(f"  !! 线路{route['no']} 没有主题标签")
            problems += 1
    if problems == 0:
        print("  全部有介绍、有点位、有主题")

    print("\n前 2 条点位明细：")
    for route in routes[:2]:
        print(f"\n  线路{route['no']}（{route['district']}）：{route['name']}")
        for order, spot in enumerate(route["spots"], start=1):
            note = f"  ← 括号：{spot['note']}" if spot["note"] else ""
            print(f"    {order}. {spot['name']}{note}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="解析广州官方线路攻略（仅解析，不入库）")
    parser.add_argument("--url", default=_URL, help="页面地址，默认暑期 20 条那页")
    parser.add_argument(
        "--out",
        default=str(Path(__file__).parent / "data" / "gz_routes_2026summer.json"),
        help="JSON 输出路径",
    )
    parser.add_argument(
        "--raw-text",
        action="store_true",
        help="只打印抽出来的行（不解析），用来核对 HTML→行 这一步对不对",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    print(f"抓取：{args.url}")
    raw = _fetch(args.url)
    print(f"拿到 HTML {len(raw)} 字符")

    lines = _html_to_lines(raw)
    print(f"抽出 {len(lines)} 行非空文本")

    if args.raw_text:
        print("\n" + "=" * 62)
        for index, line in enumerate(lines, start=1):
            print(f"{index:>4}| {line[:100]}")
        return 0

    routes = [_finalize(r) for r in parse_routes(lines)]

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "source": "广州市文化广电旅游局",
        "url": args.url,
        "published": "2026-07-13",
        "city": _CITY,
        "count": len(routes),
        "routes": routes,
    }
    out_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"\n已写入：{out_path}（{out_path.stat().st_size} 字节）")

    _report(routes)
    return 0


if __name__ == "__main__":
    sys.exit(main())
