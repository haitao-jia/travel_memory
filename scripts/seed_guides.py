"""把攻略段落灌进 Milvus 的 text_collection —— 数据来自中文 Wikivoyage

== 这个文件干什么 ==

`guide_rag.py` 这个 MCP Server 只有在 text_collection 里有数据时才搜得出东西。
本脚本负责"离线灌数据"：

    中文 Wikivoyage 条目 → 繁转简 → 按章节切段 → bge 编码（is_query=False）
    → 写 text_collection

灌完之后 `guide_rag.search_guides` 才会返回 `ready=True`，规划 Agent 才能拿到"过来人经验"。

== 数据是哪来的 ==

中文维基导游（zh.wikivoyage.org）的 MediaWiki API，不需要 key、不需要注册：

    action=query&prop=extracts|revisions&explaintext=1&variant=zh-cn&titles=广州

几个实测出来的点：

    variant=zh-cn   直接在服务端把繁体转成简体（广州条目里"歷史"会变"历史"），
                    所以本机不需要装 opencc / zhconv 这类库。
    explaintext=1   返回纯文本，但保留 `== 章节 ==` 层级，正好拿来切段。
    必须带 UA     Wikimedia 会拒绝默认的 python-requests UA（403 Forbidden），
                    所以 _UA 里必须写一个能识别出处的字符串。
    代理            zh.wikivoyage.org 直连会 SSL 握手超时，必须走本机代理。
                    脚本用 httpx 的 trust_env（默认开），所以运行前先设：
                        $env:HTTPS_PROXY='http://127.0.0.1:7897'

== 章节怎么取舍 ==

维基导游的条目是按"旅行者需要什么"排的，但有几整章对本项目没用：

    保留  了解 / 区 / 观光 / 活动 / 购物 / 用餐 / 夜生活 / 住宿 / 安全 / 语言与文字
    丢弃  到达 / 交通（地铁 20 条线路、公交、出租车…）/ 学习 / 工作 / 通信 / 服务 / 下一站

丢弃理由：transport 模块已经从项目里删掉了，灌进去只会让 guide_rag 返回"怎么坐地铁"，
污染行程规划。_SKIP_TOP 就是这张丢弃名单，只匹配一级章节名。

== 切段与清洗 ==

一条记录 = 一个 180~900 字的自然段组合，不是整章。原因有两个：
    ① Milvus 单条文本上限 4096 字符（text_store._MAX_TEXT_CHARS）
    ② RAG 检索按段返回，段太长会把无关内容一起塞进上下文
单行超过上限时按句号切开；短于 180 字的碎片（比如"天气"那节 74 字）直接丢掉，
避免库里塞满半句话。

清洗只做三件事：去 📞 这类排版符号、去行首的 `1 ` 序号、压缩多余空格。

== 许可证 ==

维基导游全部内容按 CC BY-SA 4.0 发布，要求署名 + 相同方式共享。
所以每条 metadata 都带 url（原文地址）和 license（许可证），检索结果被展示时
可以据此标注出处。改这个脚本时不要把这两个字段删掉。

== 怎么用 ==

    $env:HTTPS_PROXY='http://127.0.0.1:7897'
    python -m scripts.seed_guides --city 广州 --dry-run   # 只抓取切段，不连库
    python -m scripts.seed_guides --city 广州             # 灌一个城
    python -m scripts.seed_guides                         # 全部 12 城

    --refresh    忽略本地缓存，强制重新抓（缓存默认走系统临时目录，不污染项目）
    --max-per-city 60   每个城市最多留多少条（12 城 × 60 = 720 条，够 RAG 用）

== 幂等性 ==

主键是 `guide_<md5(city|title) 前16位>`，同一段落重跑只覆盖、不新增。
但改了 _SKIP_TOP 或切段规则后 title 会变，旧主键就失去对应条目了，所以写完会跑
一次 _prune_city：把该城市里不在本次结果中的记录删掉。改规则后直接重跑即可，不用 drop 表。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import sys
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any, NamedTuple

# ── 必须在导入 text_store / text_embedder 之前设好 ──
# bge 模型已缓存在本机，但不设这两个开关，sentence-transformers 启动会去
# huggingface.co 做 HEAD 检查，离线环境下每次超时 10s × 5 轮重试，能把脚本卡几分钟。
os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")

import httpx

from app.infrastructure.embedding.text_embedder import encode_texts
from app.infrastructure.vector_store import text_store

logger = logging.getLogger(__name__)

# 必须与 text_store._COLLECTION 一致（1024 维 bge 的库）
_COLLECTION = "text_collection"

# ── 数据源 ──
_API = "https://zh.wikivoyage.org/w/api.php"
_PAGE_URL = "https://zh.wikivoyage.org/wiki/"
# Wikimedia 会拒绝 python-requests 默认 UA（403），必须带可识别的标识
_UA = "TravelAgentGuideSeed/1.0 (local development script)"
_TIMEOUT = 30.0
_RETRIES = 3
_RETRY_BACKOFF = 3.0

# 城市名必须和 attraction / accommodation / weather 三个 server 的写法完全一致，
# 否则 guide_rag 的 city 过滤会因为"一个叫杭州、一个叫杭州市"而搜不到。
_CITIES: tuple[str, ...] = (
    "北京",
    "上海",
    "广州",
    "杭州",
    "成都",
    "西安",
    "厦门",
    "三亚",
    "重庆",
    "苏州",
    "南京",
    "长沙",
)

# 一级章节丢弃名单：这些章节讲的是怎么来、怎么坐车，本项目已无 transport
_SKIP_TOP: frozenset[str] = frozenset(
    {"到达", "交通", "学习", "工作", "通信", "服务", "下一站"}
)

# 叶子章节丢弃名单：挂在"住宿""服务"下面，但内容不是住宿也不是游玩
_SKIP_LEAF: frozenset[str] = frozenset({"领事服务", "领事与英语医疗", "紧急电话"})

# ── 切段参数 ──
_MIN_CHARS = 180  # 短于这个丢，避免"天气"这种 74 字的碎片
_MAX_CHARS = 900  # 长于这个再切，4096 是硬上限，900 是给 RAG 上下文留余量
_BATCH = 32  # 一次编码多少条，bge-large 一次 32 条 × 512 token 比较稳

# 缓存目录走系统临时目录，不往项目里写文件
_CACHE_DIR = Path(tempfile.gettempdir()) / "travel_guides_cache"

# 清洗用的三条正则
# emoji 覆盖整个补充表情区 + 常用符号区：维基导游用 💰 标免费、📞 标电话
_NOISE_RE = re.compile(r"[\U0001f000-\U0001faff\u2600-\u27bf\ufe0f]|\*\*|'''|\[\[|\]\]")
_LISTNUM_RE = re.compile(r"^\d+\s+")
_SPACES_RE = re.compile(r"[ \t]{2,}")
# 句读后面的空格：维基模板拼出来常是"免费。 简介 是……"
_PUNCT_SPACE_RE = re.compile(r"([。！？；，、])\s+")
# "参见：广东话会话手册" 这类维基内部跳转，抓下来没有正文价值
_REF_RE = re.compile(r"^(参见|另见|主条目)[：:]")
# 标题行：== 二级 == / === 三级 === / ==== 四级 ====
_HEADING_RE = re.compile(r"^(=+)\s*(.+?)\s*\1$")
# 句子边界：中文句号、感叹号、问号、分号
_SENTENCE_RE = re.compile(r"(?<=[。！？；])")


class _Item(NamedTuple):
    """待灌库的一条。"""

    city: str
    title: str
    text: str
    url: str
    revid: int
    as_of: str


# ══════════════════════════════════════════════════════════════════
# 一、抓取
# ══════════════════════════════════════════════════════════════════


def _cache_path(city: str) -> Path:
    return _CACHE_DIR / f"{city}.json"


def _read_cache(city: str) -> dict[str, Any] | None:
    path = _cache_path(city)
    if not path.is_file():
        return None
    try:
        data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if data.get("text") else None


def _write_cache(city: str, payload: dict[str, Any]) -> None:
    _CACHE_DIR.mkdir(parents=True, exist_ok=True)
    _cache_path(city).write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )


def _fetch_one(client: httpx.Client, city: str) -> dict[str, Any]:
    """抓一个城市的条目，返回 {text, revid, as_of}。"""
    params: dict[str, str] = {
        "action": "query",
        "prop": "extracts|revisions",  # 正文 + 最后修订信息，一次请求拿全
        "explaintext": "1",  # 纯文本，但仍保留 == 章节 == 层级
        "variant": "zh-cn",  # 服务端繁转简，本机不用装转换库
        "redirects": "1",  # 别名条目（如"广州市"）自动跟到主条目
        "rvprop": "ids|timestamp",
        "rvlimit": "1",
        "format": "json",
        "titles": city,
    }

    payload = client.get(_API, params=params).json()
    pages: dict[str, Any] = payload.get("query", {}).get("pages", {})
    page: dict[str, Any] = next(iter(pages.values()), {})
    if not page or "missing" in page:
        msg = f"中文维基导游里没有「{city}」这个条目"
        raise RuntimeError(msg)

    text = str(page.get("extract") or "")
    if not text.strip():
        msg = f"「{city}」条目抓回来是空的，可能被重定向到了列表页"
        raise RuntimeError(msg)

    revisions: list[dict[str, Any]] = page.get("revisions") or [{}]
    rev = revisions[0]
    return {
        "text": text,
        "revid": int(rev.get("revid") or 0),
        "as_of": str(rev.get("timestamp") or "")[:10],
    }


def _fetch_city(city: str, *, refresh: bool) -> dict[str, Any]:
    """带缓存 + 重试地抓一个城市。"""
    if not refresh:
        cached = _read_cache(city)
        if cached:
            logger.info("命中缓存：%s（%d 字符）", city, len(cached["text"]))
            return cached

    # trust_env=True：从 HTTPS_PROXY 读代理。wikivoyage 直连会 SSL 握手超时。
    last_exc: Exception | None = None
    with httpx.Client(
        timeout=_TIMEOUT, headers={"User-Agent": _UA}, follow_redirects=True
    ) as client:
        for attempt in range(1, _RETRIES + 1):
            try:
                data = _fetch_one(client, city)
            except (httpx.HTTPError, RuntimeError) as exc:
                last_exc = exc
                if attempt == _RETRIES:
                    break
                logger.warning(
                    "抓取 %s 失败（%d/%d）：%s", city, attempt, _RETRIES, exc
                )
                time.sleep(_RETRY_BACKOFF)
                continue
            _write_cache(city, data)
            logger.info(
                "抓取完成：%s（%d 字符，revid=%s，as_of=%s）",
                city,
                len(data["text"]),
                data["revid"],
                data["as_of"] or "未知",
            )
            return data

    msg = (
        f"抓取「{city}」连续 {_RETRIES} 次失败，最后一次：{last_exc}。"
        "如果是 SSL 握手超时，先设 $env:HTTPS_PROXY='http://127.0.0.1:7897'"
    )
    raise RuntimeError(msg)


# ══════════════════════════════════════════════════════════════════
# 二、切段与清洗
# ══════════════════════════════════════════════════════════════════


def _clean(line: str) -> str:
    """去掉排版噪声，留可直接阅读的正文。"""
    out = _NOISE_RE.sub("", line.strip())
    out = _LISTNUM_RE.sub("", out)  # 维基导游的列表项带 "1 " "2 " 序号
    out = _PUNCT_SPACE_RE.sub(r"\1", out)
    out = _SPACES_RE.sub(" ", out)
    return out.strip(" ，,、\t")


def _parse_sections(text: str) -> list[dict[str, Any]]:
    """把整篇 extract 切成 [{path: [...], body: "..."}]。

    path 是章节路径，比如 ["观光", "历史遗迹"]，靠它决定丢还是留。
    """
    sections: list[dict[str, Any]] = []
    path: list[str] = []
    body: list[str] = []

    def flush() -> None:
        if path and body:
            sections.append({"path": list(path), "body": "\n".join(body)})

    for raw in text.split("\n"):
        match = _HEADING_RE.match(raw.strip())
        if match:
            flush()
            body = []
            level = len(match.group(1))
            title = match.group(2).strip()
            # 只保留最近三级：一级章节 → 二级 → 三级，四级以下并入三级
            if level <= 2:
                path = [title]
            elif level == 3:
                path = path[:1] + [title]
            else:
                path = path[:2] + [title]
        else:
            body.append(raw)
    flush()
    return sections


def _split_sentences(line: str, limit: int) -> list[str]:
    """单行超长时按句号切成若干块，每块不超过 limit。"""
    out: list[str] = []
    buf = ""
    for piece in _SENTENCE_RE.split(line):
        if not piece:
            continue
        if len(buf) + len(piece) > limit and buf:
            out.append(buf)
            buf = piece
        else:
            buf += piece
    if buf:
        out.append(buf)
    return out


def _chunks(body: str, min_chars: int, max_chars: int) -> list[str]:
    """把一章正文合并/切分成若干 180~900 字的段落块。"""
    units: list[str] = []
    for raw in body.split("\n"):
        line = _clean(raw)
        if len(line) < 10:  # 表格残渣、单个符号、空行
            continue
        if _REF_RE.match(line):  # "参见：xxx" 这类跳转提示，没有正文价值
            continue
        if len(line) <= max_chars:
            units.append(line)
        else:
            units.extend(_split_sentences(line, max_chars))

    chunks: list[str] = []
    buf = ""
    for unit in units:
        if buf and len(buf) + len(unit) > max_chars:
            chunks.append(buf)
            buf = unit
        else:
            buf = f"{buf}\n{unit}" if buf else unit
    if buf:
        chunks.append(buf)

    return [c for c in chunks if len(c) >= min_chars]


def _items_for_city(
    city: str, raw: dict[str, Any], *, max_per_city: int
) -> list[_Item]:
    """一个城市的原文 → 待灌库条目列表。"""
    url = f"{_PAGE_URL}{city}"
    revid = int(raw.get("revid") or 0)
    as_of = str(raw.get("as_of") or "")

    items: list[_Item] = []
    for section in _parse_sections(str(raw["text"])):
        path: list[str] = section["path"]
        if path[0] in _SKIP_TOP:
            continue
        if path[-1] in _SKIP_LEAF:
            continue

        # title 用完整章节路径，否则"购物/传统/商场"会退化成"传统/商场"，看不出归属
        label = "/".join(path)
        for index, chunk in enumerate(
            _chunks(str(section["body"]), _MIN_CHARS, _MAX_CHARS), start=1
        ):
            items.append(
                _Item(
                    city=city,
                    title=f"{label}·{index}",
                    text=chunk,
                    url=url,
                    revid=revid,
                    as_of=as_of,
                )
            )
            if len(items) >= max_per_city:
                logger.info("「%s」已满 %d 条，后面的章节不再收", city, max_per_city)
                return items
    return items


# ══════════════════════════════════════════════════════════════════
# 三、主键与统计
# ══════════════════════════════════════════════════════════════════


def _seed_id(city: str, title: str) -> str:
    """稳定的主键：同一段落每次跑都得到同一个 id，重跑只覆盖不新增。

    不用随机 uuid —— 那样每跑一次就多一份，检索结果里会出现重复段落。
    也不用中文城市名拼 id：主键走 ASCII 更省心，md5 前 16 位足够区分。
    """
    digest = hashlib.md5(f"{city}|{title}".encode()).hexdigest()[:16]
    return f"guide_{digest}"


def _count_by_city(client: Any, city: str) -> int:
    """某个城市库里有多少条（靠 metadata 标量过滤统计）。"""
    rows: list[dict[str, Any]] = client.query(
        collection_name=_COLLECTION,
        filter=f'metadata["city"] == "{city}"',
        output_fields=["count(*)"],
    )
    return int(rows[0].get("count(*)", 0)) if rows else 0


# ══════════════════════════════════════════════════════════════════
# 四、主流程
# ══════════════════════════════════════════════════════════════════


def _collect(cities: Sequence[str], *, refresh: bool, max_per_city: int) -> list[_Item]:
    items: list[_Item] = []
    for city in cities:
        raw = _fetch_city(city, refresh=refresh)
        city_items = _items_for_city(city, raw, max_per_city=max_per_city)
        logger.info("「%s」切出 %d 条", city, len(city_items))
        items.extend(city_items)
    return items


def _write(items: Sequence[_Item]) -> list[str]:
    """分批编码 + 写入，返回本批写入的主键。"""
    ids: list[str] = []
    total = len(items)
    for start in range(0, total, _BATCH):
        batch = items[start : start + _BATCH]
        vectors = encode_texts([it.text for it in batch], is_query=False)
        records: list[text_store.TextRecord] = [
            {
                "text": it.text,
                "embedding": vectors[i],
                "metadata": {
                    "city": it.city,  # 必填：guide_rag._city_expr 靠它过滤
                    "title": it.title,
                    "source": "wikivoyage",
                    "url": it.url,
                    "license": "CC BY-SA 4.0",
                    "revid": it.revid,
                    "as_of": it.as_of,
                },
                "id": _seed_id(it.city, it.title),
            }
            for i, it in enumerate(batch)
        ]
        ids.extend(text_store.upsert_texts(records))
        print(f"    已写入 {len(ids)}/{total}")
    return ids


def _prune_city(client: Any, city: str, keep_ids: set[str]) -> int:
    """删掉这个城市里不在本次结果中的旧记录。

    为什么需要：主键是 md5(city|title)，改了 _SKIP_TOP 或切段规则后 title 会变，
    旧主键就没有对应条目了，但数据还留在库里，检索时会返回"上一版"的内容。
    """
    rows: list[dict[str, Any]] = client.query(
        collection_name=_COLLECTION,
        filter=f'metadata["city"] == "{city}"',
        output_fields=["id"],
    )
    stale = [str(r.get("id") or "") for r in rows if str(r.get("id") or "") not in keep_ids]
    stale = [s for s in stale if s]
    if not stale:
        return 0
    deleted = text_store.delete_by_ids(stale)
    logger.info("清理「%s」陈旧记录 %d 条", city, deleted)
    return deleted


def _verify(city: str) -> int:
    """模拟 guide_rag 的 city 过滤，确认检索能命中且不串城。"""
    hits = text_store.search_by_text(
        f"{city} 怎么玩", top_k=3, expr=f'metadata["city"] == "{city}"'
    )
    if not hits:
        print("    !! 搜不到，检查 collection 是否已 load、数据是否真的写进去了")
        return 1
    for rank, hit in enumerate(hits, 1):
        got = hit["metadata"].get("city")
        title = hit["metadata"].get("title", "")
        print(f"    {rank}. score={hit['score']:.3f} [{got}] {title} {hit['text'][:24]}…")
        if got != city:
            print(f"    !! 城市过滤失效，混进了 {got}")
            return 1
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="从中文维基导游抓攻略并灌进 Milvus")
    parser.add_argument("--city", action="append", help="只做指定城市，可重复")
    parser.add_argument("--dry-run", action="store_true", help="只抓取切段，不编码不写库")
    parser.add_argument("--refresh", action="store_true", help="忽略缓存，强制重新抓")
    parser.add_argument("--max-per-city", type=int, default=60, help="每城最多留多少条")
    parser.add_argument("--skip-verify", action="store_true", help="写完不跑验证检索")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    cities = args.city or list(_CITIES)
    unknown = [c for c in cities if c not in _CITIES]
    if unknown:
        print(f"不认识的城市：{unknown}")
        print(f"可选：{'、'.join(_CITIES)}")
        return 2

    print("=" * 60)
    print(f"攻略灌库：{len(cities)} 个城市（源：zh.wikivoyage.org）")
    print("=" * 60)

    try:
        items = _collect(cities, refresh=args.refresh, max_per_city=args.max_per_city)
    except RuntimeError as exc:
        print(f"抓取失败：{exc}")
        return 1

    if not items:
        print("一条都没切出来，检查 _SKIP_TOP 是不是把整篇都过滤掉了")
        return 1

    by_city: dict[str, int] = {}
    for it in items:
        by_city[it.city] = by_city.get(it.city, 0) + 1
    for city, count in by_city.items():
        print(f"  {city}: {count} 条")
    print(f"  合计 {len(items)} 条，平均 {sum(len(i.text) for i in items) // len(items)} 字/条")

    if args.dry_run:
        print("\n--dry-run：不编码、不写库。抽样三条看质量：")
        for sample in items[:3]:
            print(f"\n  [{sample.city}] {sample.title}（{len(sample.text)} 字）")
            print(f"  {sample.text[:120]}…")
        return 0

    print("\n[1] bge 编码 + 写入 text_collection（入库模式，不加查询前缀）…")
    ids = _write(items)
    print(f"    写入 {len(ids)} 条")

    print("\n[2] 清理同城陈旧记录 + 按城市核对库内条数：")
    client = text_store.get_client()
    keep: dict[str, set[str]] = {}
    for it in items:
        keep.setdefault(it.city, set()).add(_seed_id(it.city, it.title))
    for city in by_city:
        pruned = _prune_city(client, city, keep.get(city, set()))
        print(f"    {city}: 库内 {_count_by_city(client, city)} 条（清理 {pruned} 条陈旧）")

    if not args.skip_verify:
        print(f"\n[3] 验证检索（{cities[0]}，模拟 guide_rag 的 city 过滤）：")
        if _verify(cities[0]):
            return 1

    print("\n灌库完成。下一步：python -m app.infrastructure.mcp.servers.guide_rag --selfcheck")
    return 0


if __name__ == "__main__":
    sys.exit(main())
