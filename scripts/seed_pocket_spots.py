"""scripts/seed_pocket_spots.py —— 把《都市游口袋书·广州》的景点细节灌进 text_collection

== 这个脚本干什么 ==

读 ``scripts/data/gz_pocketbook_spots.json``（21 条，一景点一条，视觉逐页转写而来），
把每条拼成一段 text，转向量后写进 Milvus 的 ``text_collection``。

和 seed_guides.py 的差别只有一个，但很关键：

    seed_guides  灌的是「整章切段」——一条里混着好几个景点，靠语义相似召回
    本脚本       灌的是「一景点一条」——查「陈家祠」能精准拿到它自己那一条

两者共用同一个 collection，靠 ``metadata["doc_type"]`` 区分：
    "guide"（旧，维基导游整章） / "spot"（新，口袋书单景点）

== 为什么 facts 不进 text ==

门票、开放时间、电话这些字段，纸书上的数字查不到出版年份，可能已经过时。
一旦进 text 被检索出来，模型会当真话讲给用户；而高德那边有实时的平台价，
两边一冲突用户不知道该信谁。

所以：

    text      = 景点名 + intro + tips          ← 进向量，参与检索
    metadata  = 门票/时间/电话/地址 + 来源标注  ← 只做展示，不参与检索

== 用法 ==

    python -m scripts.seed_pocket_spots --dry-run    # 只打印拼好的 text，不写库
    python -m scripts.seed_pocket_spots              # 写入 + 自动验证
    python -m scripts.seed_pocket_spots --verify     # 只验证，不写库
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
from collections.abc import Sequence
from pathlib import Path
from typing import Any

# ── 必须在导入 text_store / text_embedder 之前设好 ──
# bge 模型已缓存在本机，但不设这两个开关，sentence-transformers 启动会去
# huggingface.co 做 HEAD 检查，离线环境下每次超时 10s × 5 轮重试，能把脚本卡几分钟。
os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")

# ── 也必须在导入 text_embedder 之前设好 ──
# 本机实测（torch 2.14.0+cpu / numpy 2.4.6）：MKLDNN(oneDNN) 后端一进 bge 前向就
# 0xC0000005（访问违规），整个进程直接消失、Python 层连 traceback 都来不及打。
# 关掉它之后 encode 立刻正常（1024 维）。CPU 上编码短文本，mkldnn 的加速本来也有限。
import torch

torch.backends.mkldnn.enabled = False
torch.set_num_threads(1)

from app.infrastructure.embedding.text_embedder import encode_texts
from app.infrastructure.vector_store import text_store

logger = logging.getLogger(__name__)

# 必须与 text_store._COLLECTION 一致（1024 维 bge 的库）
_COLLECTION = "text_collection"
_DATA = Path(__file__).resolve().parent / "data" / "gz_pocketbook_spots.json"

# 21 条一次性编码也没问题，分批只是为了以后扩到几百条时不用改代码
_BATCH = 8

_ID_PREFIX = "spot"
_DOC_TYPE = "spot"

# 验证用的查询：前 4 个应当排第一，第 5 个库里没有，用来看"查不到时会召回到什么"
_VERIFY_QUERIES: tuple[str, ...] = (
    "陈家祠",
    "广州塔",
    "沙面",
    "珠江夜游",
    "白云山",
)


def _load() -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """读 JSON，返回 (头部信息, spots)。"""
    payload: dict[str, Any] = json.loads(_DATA.read_text(encoding="utf-8"))
    spots = payload.get("spots") or []
    if not spots:
        msg = f"{_DATA} 里没有 spots，检查文件是否完整"
        raise ValueError(msg)
    return payload, spots


def _text_of(spot: dict[str, Any]) -> str:
    """拼进向量库的正文：景点名（别名）+ 介绍 + 游玩提示。

    别名一起放，是因为搜「陈氏书院」也应该能命中「陈家祠」。
    """
    name = str(spot.get("spot_name") or "").strip()
    alias = str(spot.get("alias") or "").strip()
    head = f"{name}（{alias}）" if alias and alias != name else name

    parts = [head]
    intro = str(spot.get("intro") or "").strip()
    if intro:
        parts.append(intro)
    tips = str(spot.get("tips") or "").strip()
    if tips:
        parts.append(f"游玩提示：{tips}")
    return "\n".join(parts)


def _metadata_of(spot: dict[str, Any], city: str) -> dict[str, Any]:
    """metadata 只放标量，方便 Milvus 做 expr 过滤和前端直接取用。"""
    facts: dict[str, Any] = spot.get("facts") or {}
    return {
        "city": city,  # 必填：guide_rag._city_expr 靠它过滤
        "doc_type": _DOC_TYPE,  # 区分于 seed_guides 灌的整章攻略
        "spot_name": str(spot.get("spot_name") or ""),
        "alias": str(spot.get("alias") or ""),
        "district": str(spot.get("district") or ""),
        "category": str(spot.get("category") or ""),
        "page": int(spot.get("page") or 0),
        "ticket": str(facts.get("ticket") or ""),
        "hours": str(facts.get("hours") or ""),
        "tel": str(facts.get("tel") or ""),
        "site": str(facts.get("site") or ""),
        "address": str(facts.get("address") or ""),
        "facts_source": str(facts.get("source") or ""),
        "facts_year": str(facts.get("year") or "unknown"),
        "source": "pocketbook_gz",
    }


def _spot_id(city: str, name: str) -> str:
    """主键 = spot_ + md5(city|景点名) 前 16 位。

    和 seed_guides 的 guide_xxx 前缀不同，一眼能看出这条是谁灌的；
    同名景点重跑时主键不变，upsert 覆盖，不会写两份。
    """
    digest = hashlib.md5(f"{city}|{name}".encode()).hexdigest()[:16]
    return f"{_ID_PREFIX}_{digest}"


def _write(spots: Sequence[dict[str, Any]], city: str) -> list[str]:
    """分批编码 + 写入，返回本批写入的主键。"""
    ids: list[str] = []
    total = len(spots)

    for start in range(0, total, _BATCH):
        batch = spots[start : start + _BATCH]
        texts = [_text_of(s) for s in batch]
        vectors = encode_texts(texts, is_query=False)
        records: list[text_store.TextRecord] = [
            {
                "text": texts[i],
                "embedding": vectors[i],
                "metadata": _metadata_of(batch[i], city),
                "id": _spot_id(city, str(batch[i].get("spot_name") or "")),
            }
            for i in range(len(batch))
        ]
        ids.extend(text_store.upsert_texts(records))
        print(f"    已写入 {len(ids)}/{total}")
    return ids


def _prune(city: str, keep_ids: set[str]) -> int:
    """删掉本次没再出现的 spot 记录。

    改了景点名、或删了某条之后重跑，旧主键仍在库里，检索时会返回"上一版"内容。
    只清 doc_type=spot 的，不碰 seed_guides 灌的整章攻略。
    """
    client = text_store.get_client()
    rows: list[dict[str, Any]] = client.query(
        collection_name=_COLLECTION,
        filter=f'metadata["doc_type"] == "{_DOC_TYPE}" and metadata["city"] == "{city}"',
        output_fields=["id"],
    )
    stale = [str(r.get("id") or "") for r in rows]
    stale = [s for s in stale if s and s not in keep_ids]
    if not stale:
        return 0
    deleted = text_store.delete_by_ids(stale)
    logger.info("清理「%s」陈旧 spot 记录 %d 条", city, deleted)
    return deleted


def _top3(query: str, expr: str) -> list[str]:
    """跑一次检索，把 top3 压成可打印的一行。"""
    hits = text_store.search_by_text(query, top_k=3, expr=expr)
    if not hits:
        return [f"「{query}」→ 0 条"]
    rows: list[str] = []
    for rank, hit in enumerate(hits, 1):
        meta: dict[str, Any] = hit.get("metadata") or {}
        name = meta.get("spot_name") or meta.get("title") or "(无名称)"
        kind = meta.get("doc_type") or "guide"
        rows.append(f"{rank}. {hit['score']:.3f} [{kind}] {name}")
    return rows


def _verify(city: str) -> int:
    """验证两件事，缺一不可。

    A. 纯新数据（只查 doc_type=spot）：切分本身对不对 —— 查「陈家祠」第一是不是陈家祠
    B. 混合数据（只按 city 过滤，模拟 guide_rag 真实链路）：在旧攻略干扰下还排不排第一
       这一项才是决定"能不能接进链路"的，因为线上查询不会带 doc_type。
    """
    only_spot = f'metadata["doc_type"] == "{_DOC_TYPE}" and metadata["city"] == "{city}"'
    only_city = f'metadata["city"] == "{city}"'

    print("\nA. 只看新数据（doc_type=spot）")
    for q in _VERIFY_QUERIES:
        for line in _top3(q, only_spot):
            print("    " + line)

    print("\nB. 混合新旧数据（只按 city 过滤，模拟真实链路）")
    for q in _VERIFY_QUERIES:
        for line in _top3(q, only_city):
            print("    " + line)

    print("\nC. 模糊问句（真实用户不会只说景点名）")
    for q in ("广州有什么好玩的", "广州半天能去哪儿"):
        for line in _top3(q, only_city):
            print("    " + line)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="把口袋书景点细节灌进向量库")
    parser.add_argument("--dry-run", action="store_true", help="只打印拼好的 text，不写库")
    parser.add_argument("--verify", action="store_true", help="只验证检索，不写库")
    parser.add_argument("--limit", type=int, default=0, help="只处理前 N 条（0=全部）")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(message)s")

    header, spots = _load()
    city = str(header.get("city") or "广州")
    if args.limit > 0:
        spots = spots[: args.limit]

    print(f"数据源：{_DATA.name}  城市：{city}  条数：{len(spots)}")

    if args.dry_run:
        for spot in spots:
            print("\n" + "─" * 60)
            print(_text_of(spot))
            print(f"[metadata] {_metadata_of(spot, city)}")
        return 0

    if not args.verify:
        ids = _write(spots, city)
        print(f"写入完成：{len(ids)} 条")
        keep = {_spot_id(city, str(s.get("spot_name") or "")) for s in spots}
        pruned = _prune(city, keep)
        print(f"清理陈旧记录：{pruned} 条")

    return _verify(city)


if __name__ == "__main__":
    raise SystemExit(main())
