"""MCP Server：攻略检索（全项目唯一一条 RAG 链，也是唯一依赖 Milvus 的 server）

== 这个文件干什么 ==

把「广州怎么玩、住哪片合适」这类问题，去向量库里捞出最相关的攻略段落，
连同相似度一起交给规划 Agent，让它"有据可依"地写行程，而不是凭训练记忆瞎编。

对外两个 tool：
    search_guides(city, question, top_k, min_score) → 检索结果
    check_guide_index()                            → 索引健康状态

== 数据流 ==

    离线：scripts/seed_guides.py
        攻略原文 → 切段 → bge 编码（is_query=False）→ text_collection（1024 维）

    在线：本 server
        问题 → bge 编码（is_query=True）→ text_collection 检索 → score 过滤 → 返回

**入库不加前缀、查询要加前缀**，这是 bge 的规矩（见 text_embedder.py 文件头）。
text_store.asearch_by_text 已经封装好了，这里不要再自己编码。

== 为什么按 city 过滤 ==

攻略段落里"西湖""沙面"这些词会互相干扰，跨城市检索很容易捞错城。
所以写入时 metadata 里存了 city，检索时用 Milvus 标量表达式
`metadata["city"] == "广州"` 先圈定城市，再做向量相似度。

== 怎么单独跑 ==

    python -m app.infrastructure.mcp.servers.guide_rag --selfcheck
    python -m app.infrastructure.mcp.servers.guide_rag
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import time
from typing import Any

from mcp.server.fastmcp import FastMCP

# Python < 3.12 必须用 typing_extensions 的 TypedDict
from typing_extensions import TypedDict

# 必须在导入 text_embedder 之前设好：bge 已缓存在本机（约 1370MB），但
# sentence-transformers 启动时默认去 huggingface.co 做 HEAD 检查，离线环境下
# 每个文件超时 10s 再重试 5 轮，实测能把 server 启动拖到 5 分钟以上。
os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")

from app.core.types import VectorHit
from app.infrastructure.embedding.text_embedder import encode_texts
from app.infrastructure.vector_store import text_store

logger = logging.getLogger(__name__)

mcp = FastMCP("guide_rag")

# 必须与 text_store._COLLECTION 一致（那边是 1024 维 bge 的库）
_COLLECTION = "text_collection"

# bge 实测相似度分布：同义 0.490 / 弱相关 0.292（见 text_embedder 文件头），
# 所以阈值取 0.45，低于它的基本是"字面像但意思不同"的噪音。
_DEFAULT_MIN_SCORE = 0.45
_DEFAULT_TOP_K = 4


# ══════════════════════════════════════════════════════════════════
# 返回结构
# ══════════════════════════════════════════════════════════════════


class GuideHit(TypedDict):
    """一条命中的攻略段落。

    spot_name / ticket / hours 只有在景点类文档（doc_type=spot）上才有值，
    老攻略段落这三项都是空串，调用方按"空就忽略"处理。
    """

    text: str  # 原文段落
    score: float  # 余弦相似度，0~1，越大越像
    city: str  # 来自 metadata，便于人工核对没串城
    spot_name: str  # 景点名，来自 metadata；攻略段落为空
    ticket: str  # 门票文字原样（"免费" / "¥20"）；空表示库里没写
    hours: str  # 开放时间文字原样；空表示库里没写


class GuideSearchResult(TypedDict):
    """检索结果。"""

    city: str
    question: str
    total: int  # 通过阈值且属于该城市的条数
    items: list[GuideHit]
    ready: bool  # 索引里有数据才算 ready
    note: str  # 一句话说明，如"索引为空，先跑 scripts/seed_guides.py"


class GuideIndexStatus(TypedDict):
    """索引健康状态。"""

    collection: str
    total: int  # 库里总条数
    ready: bool  # total > 0 即视为可检索
    note: str


# ══════════════════════════════════════════════════════════════════
# 内部逻辑
# ══════════════════════════════════════════════════════════════════


def _count_rows() -> int:
    """库里有多少条（实时 count(*)；get_collection_stats 的 row_count 会滞后）。"""
    text_store.ensure_collection()
    client = text_store.get_client()
    rows: list[dict[str, Any]] = client.query(
        collection_name=_COLLECTION,
        filter="",
        output_fields=["count(*)"],
    )
    if not rows:
        return 0
    return int(rows[0].get("count(*)", 0))


def _city_expr(city: str) -> str:
    """Milvus 标量过滤表达式：只在本城范围内检索。

    metadata 是 JSON 字段，取值语法是 metadata["city"]，值是字符串要加双引号。
    city 来自参数，所以先做一次引号检查，避免拼出非法表达式。
    """
    if '"' in city:
        msg = f"city 里不允许出现双引号，收到「{city}」"
        raise ValueError(msg)
    return f'metadata["city"] == "{city}"'


def _to_hit(hit: VectorHit) -> GuideHit:
    """把 VectorHit 转成本 server 的输出形状。

    metadata 里的 ticket / hours 一并带出去：下游要拿它们写"几点关门、要不要买票"，
    只给一段正文的话模型只能瞎猜。
    """
    meta = hit.get("metadata") or {}
    return {
        "text": hit["text"],
        "score": round(float(hit["score"]), 4),
        "city": str(meta.get("city", "未知")),
        "spot_name": str(meta.get("spot_name") or ""),
        "ticket": str(meta.get("ticket") or ""),
        "hours": str(meta.get("hours") or ""),
    }


# ══════════════════════════════════════════════════════════════════
# 对外 tool
# ══════════════════════════════════════════════════════════════════


@mcp.tool()
async def search_guides(
    city: str,
    question: str,
    top_k: int = _DEFAULT_TOP_K,
    min_score: float = _DEFAULT_MIN_SCORE,
) -> GuideSearchResult:
    """在城市范围内检索攻略段落，用于写行程时找"过来人经验"。

    参数：
        city       城市名，如「广州」；只在该城范围内检索（靠 metadata 过滤）
        question   自然语言问题，如「广州塔怎么安排」「本地人吃哪儿」
        top_k      最多返回几条，1~10，默认 4
        min_score  相似度阈值，0~1，默认 0.45（bge 实测：同义约 0.49，弱相关约 0.29）

    返回：{city, question, total, items, ready, note}
    ready=False 表示索引里没数据，此时 items 一定为空，应走"无参考"分支。
    """
    if not isinstance(question, str) or not question.strip():
        msg = "question 必须是非空字符串"
        raise ValueError(msg)
    # 参数校验必须在查库之前：库里 0 条时会提前 return，那时再校验就永远测不到
    city_expr = _city_expr(city)
    if not 1 <= top_k <= 10:
        msg = f"top_k 只支持 1~10，收到 {top_k}"
        raise ValueError(msg)
    if not 0.0 <= min_score <= 1.0:
        msg = f"min_score 只支持 0~1，收到 {min_score}"
        raise ValueError(msg)

    db_total = await asyncio.to_thread(_count_rows)
    if db_total == 0:
        logger.warning("search_guides: %s 索引为空，跳过检索", _COLLECTION)
        return {
            "city": city,
            "question": question,
            "total": 0,
            "items": [],
            "ready": False,
            "note": "攻略索引为空（text_collection 0 条），先跑 scripts/seed_guides.py 灌数据",
        }

    hits = await text_store.asearch_by_text(question, top_k=top_k, expr=city_expr)
    items = [_to_hit(h) for h in hits if h["score"] >= min_score]

    if not items:
        note = f"库里共 {db_total} 条，但本城没有得分 ≥ {min_score} 的段落（可降低 min_score 或换个问法）"
    else:
        note = f"命中 {len(items)} 条，最高分 {items[0]['score']:.3f}（{city}）"

    logger.info(
        "search_guides: %s / %s → %s 条（阈值 %.2f）", city, question, len(items), min_score
    )
    return {
        "city": city,
        "question": question,
        "total": len(items),
        "items": items,
        "ready": True,
        "note": note,
    }


@mcp.tool()
async def check_guide_index() -> GuideIndexStatus:
    """检查攻略索引是否可用，供调用方决定走不走 RAG。

    返回：{collection, total, ready, note}
    ready=False 时规划应走"无参考写作"，不要反复检索空库。
    """
    try:
        total = await asyncio.to_thread(_count_rows)
    except RuntimeError as exc:
        # text_store 连不上 Milvus 时抛的是 RuntimeError（基础设施故障）
        logger.warning("check_guide_index: Milvus 不可用：%s", exc)
        return {
            "collection": _COLLECTION,
            "total": 0,
            "ready": False,
            "note": f"Milvus 不可用：{exc}。请确认容器 travel-milvus 已启动",
        }

    ready = total > 0
    note = "索引就绪" if ready else "索引为空，先跑 scripts/seed_guides.py 灌数据"
    return {"collection": _COLLECTION, "total": total, "ready": ready, "note": note}


# ══════════════════════════════════════════════════════════════════
# 自检：只读真库，不往库里写任何数据
# ══════════════════════════════════════════════════════════════════


async def _run_selfcheck() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    print("=" * 60)
    print("guide_rag server 自检（只读真库）")
    print("=" * 60)

    status = await check_guide_index()
    print(
        f"\n[1] 索引状态：{status['collection']} 共 {status['total']} 条，"
        f"ready={status['ready']} → {status['note']}"
    )
    if not status["ready"]:
        print("    索引为空，先跑 scripts/seed_guides.py 灌数据，再回来自检")
        return 1

    result = await search_guides("广州", "广州怎么玩")
    print(f"\n[2] 检索「广州怎么玩」：命中 {result['total']} 条 → {result['note']}")
    for hit in result["items"]:
        print(f"    {hit['score']:.3f}  [{hit['city']}] {hit['text'][:40]}…")
    if not result["items"]:
        print("    !! 库里有数据却搜不到，检查 city 过滤 / 阈值")
        return 1
    if any(hit["city"] != "广州" for hit in result["items"]):
        print("    !! 城市过滤失效，跨城结果混进来了")
        return 1

    print("\n[3] 异常参数应报错：")
    for label, coro in (
        ("空 question", search_guides("广州", "  ")),
        ("top_k 越界", search_guides("广州", "广州塔", top_k=50)),
        ("min_score 越界", search_guides("广州", "广州塔", min_score=1.5)),
        ("city 带引号", search_guides('广"州', "广州塔")),
    ):
        try:
            await coro
        except ValueError as exc:
            print(f"    OK  {label}: {exc}")
        else:
            print(f"    !! {label} 没有报错")
            return 1

    print("\n自检结束：通过")
    return 0


def _warmup_model() -> None:
    """在服务启动时、主线程里先把 bge 跑一遍。

    不能让它懒加载：text_embedder 里那句 `from sentence_transformers import ...`
    冷启动要 20 秒以上，若发生在 asyncio 工作线程里，Windows 上会一直卡住不返回
    （实测 160 秒没走完）；放主线程则是 21 秒正常完成。
    代价是启动慢 20 秒，换"第一次检索不假死"。模型是进程级单例，之后只是纯推理。
    """
    started = time.monotonic()
    try:
        encode_texts(["预热"])
    except Exception:
        # 预热失败不该拦住 server 起不来；真失败时第一次检索会报同样的错
        logger.warning("bge 预热失败，首次检索会很慢", exc_info=True)
        return
    logger.info("bge 预热完成，耗时 %.1fs", time.monotonic() - started)


if __name__ == "__main__":
    if "--selfcheck" in sys.argv:
        sys.exit(asyncio.run(_run_selfcheck()))
    _warmup_model()
    mcp.run()
