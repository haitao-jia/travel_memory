"""app/infrastructure/vector_store/text_store.py —— 文本向量库（Milvus：text_collection）

== 这个文件干什么 ==

项目里唯一跟 Milvus 打交道的地方。上游 text_embedder 把一段文字算成 1024 个小数，
这里负责把这 1024 个小数存进 Milvus，再按"意思接近"把它们捞回来。

    写：攻略段落
        encode_texts() → 1024 维 → upsert_texts() → Milvus:text_collection

    读：按一句话查最像的攻略段落
        encode_texts(is_query=True) → 1024 维 → search_by_text() → list[VectorHit]
        → enrich_spots 拿命中的段落给 LLM 当"攻略参考"

== 为什么不把 pymilvus 散在业务代码里 ==

    ① 连接只有一条     每个函数都 MilvusClient(...) 会反复建连接，慢且容易泄漏
    ② 建表只有一处     谁先跑谁建，参数写岔了维度就对不上，还会静默写坏数据
    ③ 返回形状统一     上层不用知道 Milvus 返回的长相，统一拿 VectorHit
    ④ 不堵事件循环     pymilvus 全套是同步的，直接在 FastAPI 里调会把共用的
                       事件循环占住，表现是"一个人在传日记，别人连 /health 都超时"

== 四个关键设计 ==

① 客户端单例（get_client + 双检锁）
   连接本身不贵，但反复建会因为网络抖动偶发失败，而且 close 时机没人管。
   一个进程一条连接，跟 bge 的模型单例是同一套写法。

② 建表幂等 + 维度校验（ensure_collection）
   有就跳过、没有才建；建完立刻 load（Milvus 不 load 就搜不到，这是最常见的坑）。
   已存在但 embedding 维度不是 1024 时**直接抛错**，不静默将就 ——
   将就的后果是查询结果全错，比崩掉更难查。

③ 对外只认 VectorHit（app/core/types.py）
   id / score / text / metadata 四个字段。全项目只有 text_collection 这一个向量库
   （原 clip_collection 照片向量库已随照片记忆链路删除）

④ 同步是本体，异步只是包装
   真正干活的函数都是普通函数，另给一份 `a` 前缀的 async 版，内部
   `asyncio.to_thread`。这样脚本里能直接同步调，服务里能 await，两边不打架。

== 两个 Milvus 的脾气（踩过就知道）==

    load_collection  建好的 collection 必须 load 才允许 search，
                     否则报 collection not loaded。
    一致性级别       默认是 Bounded，写完**立刻**搜可能搜不到（数据还在路上）。
                     本项目数据量小，建表时直接指定 Strong（强一致）：
                     写入完成即对查询可见，省掉 flush 和"睡一秒再试"这些补丁。

== pymilvus 2.4.9 的 API 坑（已实测）==

    MilvusClient 上没有 num_entities()，也没有 flush()。
    数条数要用 query(filter="", output_fields=["count(*)"]) —— 它是实时的；
    get_collection_stats()["row_count"] 会滞后（刚写完还是 0），只能当兜底。

== 边界：这里不做什么 ==

    不做：文本分块（chunking，seed_guides 入库前自己切）
    不做：图片向量化（照片记忆链路已删）
    不做：业务判断（要不要写、要不要查，由 services 层决定）

== 出错时抛什么 ==

    Milvus 连不上 / 建表失败 → RuntimeError（基础设施故障，不是用户的错）
    维度不对、文本空、id 太长 → ValueError（调用方传错了参数）
"""

from __future__ import annotations

import asyncio
import logging
import threading
import uuid
from collections.abc import Sequence
from typing import Any, NotRequired, TypedDict

from pymilvus import DataType, MilvusClient

from app.core.config import settings
from app.core.types import VectorHit
from app.infrastructure.embedding.text_embedder import encode_texts

logger = logging.getLogger(__name__)

# ══════════════════════════════════════════════════════════════════
# 常量：表的形状写死在这里，改之前先想清楚 Milvus 里已有的数据
# ══════════════════════════════════════════════════════════════════

# collection 名
_COLLECTION = "text_collection"

# 向量维度，必须和 bge-large-zh 的输出一致（text_embedder._DIM = 1024）
_DIM = 1024

# 相似度算法：余弦。bge 输出已经归一化，COSINE 下 score 越大越像，
# 正好符合 VectorHit 里"score 越大越像"的约定
_METRIC = "COSINE"

# 默认返回条数：按景点名查攻略参考，top5 够用
_DEFAULT_TOP_K = 5

# 单条文本最大字符数。Milvus VARCHAR 上限是 65535 字节，中文按 3 字节算，
# 这里留足余量卡 4096 字符 —— 超长文本应该在调用前自己切段
_MAX_TEXT_CHARS = 4096

# 主键最大长度（VARCHAR(64) 够放 uuid4 的 32 位十六进制）
_MAX_ID_CHARS = 64


class TextRecord(TypedDict):
    """要写进 text_collection 的一条记录。

    id 可以不传，upsert_texts 会自动生成 uuid4；重复写入同一条内容想覆盖时，
    才自己传 id（Milvus 的 upsert 语义 = 主键存在就覆盖，不存在就插入）。
    """

    text: str  # 原文（日记正文 / 攻略段落）
    embedding: list[float]  # 1024 维向量，来自 encode_texts
    metadata: NotRequired[dict[str, Any]]  # 附加信息，如 {"entry_id": 12, "source": "diary"}
    id: NotRequired[str]  # 主键，不传则自动生成


# ══════════════════════════════════════════════════════════════════
# 客户端单例
# ══════════════════════════════════════════════════════════════════

_client: Any | None = None
# 两把锁分工不同：
#   _client_lock  保证"连接"只建一次（多个线程同时发现没连接时只有一个动手）
#   _schema_lock  保证"建表"只做一次（避免并发 create_collection 撞车）
_client_lock = threading.Lock()
_schema_lock = threading.Lock()


def get_client() -> Any:
    """拿到全局唯一的 Milvus 客户端（没有就建一条连接）。"""
    global _client

    if _client is not None:
        return _client

    with _client_lock:
        if _client is None:
            uri = f"http://{settings.milvus_host}:{settings.milvus_port}"
            logger.info("连接 Milvus：%s", uri)
            try:
                _client = MilvusClient(uri=uri)
            except Exception as exc:  # pragma: no cover - 依赖真实服务
                msg = f"Milvus 连接失败（{uri}）：{exc}。请确认容器 travel-milvus 已启动"
                raise RuntimeError(msg) from exc
            logger.info("Milvus 连接成功")

    return _client


def close_client() -> None:
    """关掉连接。服务关闭时由 main.py 的 lifespan 调用，脚本里可省。"""
    global _client

    with _client_lock:
        if _client is not None:
            try:
                _client.close()
            except Exception:  # pragma: no cover - 关闭失败不影响退出
                logger.warning("关闭 Milvus 连接时出错，忽略", exc_info=True)
            _client = None
            logger.info("Milvus 连接已关闭")


# ══════════════════════════════════════════════════════════════════
# 建表（幂等）
# ══════════════════════════════════════════════════════════════════


def _create_collection(client: Any) -> None:
    """按固定 schema 建 collection，并给 embedding 建索引。"""
    schema = client.create_schema(auto_id=False, enable_dynamic_field=False)

    # 主键：字符串，自己生成 uuid，关掉 auto_id 才能自己指定
    schema.add_field(
        field_name="id",
        datatype=DataType.VARCHAR,
        is_primary=True,
        max_length=_MAX_ID_CHARS,
    )
    # 原文：检索结果要能直接展示，所以文本也存一份（不是只存向量）
    schema.add_field(
        field_name="text",
        datatype=DataType.VARCHAR,
        max_length=_MAX_TEXT_CHARS,
    )
    # JSON 字段：entry_id / source / photo_url 这类附加信息都塞这里，
    # 以后加字段不用改表结构
    schema.add_field(field_name="metadata", datatype=DataType.JSON)
    # 向量字段：维度和 bge 对齐
    schema.add_field(field_name="embedding", datatype=DataType.FLOAT_VECTOR, dim=_DIM)

    # AUTOINDEX 让 Milvus 自己按数据量选索引类型，本地开发不用调参
    index_params = client.prepare_index_params()
    index_params.add_index(
        field_name="embedding",
        index_type="AUTOINDEX",
        metric_type=_METRIC,
    )

    client.create_collection(
        collection_name=_COLLECTION,
        schema=schema,
        index_params=index_params,
        # 强一致：写完立刻能搜到。数据量小（几千条），这点代价可以忽略，
        # 换来的是"自检不用 sleep、用户上传完马上能搜"。
        consistency_level="Strong",
    )
    logger.info("已创建 collection：%s（%d 维，%s）", _COLLECTION, _DIM, _METRIC)


def _count(client: Any) -> int:
    """当前 collection 的条数（实时）。

    两个 API 的差别是实测出来的：
        get_collection_stats()["row_count"]   统计滞后，刚写完 3 条仍返回 0
        query(filter="", output_fields=["count(*)"])   实时准确
    所以只用后者；不写 try/except 兜底 —— 万一哪天版本不认这个写法，
    让它直接报错，比悄悄返回一个错数字好。
    """
    rows: list[dict[str, Any]] = client.query(
        collection_name=_COLLECTION,
        filter="",
        output_fields=["count(*)"],
    )
    if not rows:
        return 0
    return int(rows[0].get("count(*)", 0))


def _verify_dim(client: Any) -> None:
    """已有 collection 的向量维度必须是 1024，否则后面的查询全是错的。"""
    info: dict[str, Any] = client.describe_collection(_COLLECTION)
    for field in info.get("fields", []):
        if field.get("name") == "embedding":
            dim = field.get("params", {}).get("dim")
            if dim != _DIM:
                msg = (
                    f"集合 {_COLLECTION} 的向量维度是 {dim}，但当前模型输出 {_DIM} 维。"
                    "要么换回原来的 embedding 模型，要么删掉集合重建（旧向量不可复用）。"
                )
                raise RuntimeError(msg)
            return
    msg = f"集合 {_COLLECTION} 里找不到 embedding 字段，表结构不对"
    raise RuntimeError(msg)


def ensure_collection(*, force: bool = False) -> None:
    """确保 collection 存在、维度正确、并且已加载。

    force=True 会先 drop 再建（只给自检和测试用，会清空数据）。
    """
    client = get_client()

    with _schema_lock:
        exists = client.has_collection(_COLLECTION)

        if exists and force:
            client.drop_collection(_COLLECTION)
            logger.warning("已删除 collection：%s（force=True）", _COLLECTION)
            exists = False

        if exists:
            _verify_dim(client)
        else:
            _create_collection(client)

        # 不 load 就搜不到，这一步不能省
        client.load_collection(_COLLECTION)
        logger.info("collection 就绪：%s", _COLLECTION)


# ══════════════════════════════════════════════════════════════════
# 写入
# ══════════════════════════════════════════════════════════════════


def _check_vector(embedding: Sequence[float]) -> list[float]:
    """校验一条向量，返回可以被 pymilvus 接受的 list[float]。"""
    if len(embedding) != _DIM:
        msg = f"向量维度是 {len(embedding)}，需要 {_DIM} 维（bge-large-zh 的输出）"
        raise ValueError(msg)
    return [float(x) for x in embedding]


def upsert_texts(records: Sequence[TextRecord]) -> list[str]:
    """写入/覆盖一批文本向量，返回这一批记录的主键。

    语义：主键已存在 → 覆盖；不存在 → 插入。所以重复调用同一个 id 不会写两份。
    """
    if not records:
        return []

    client = get_client()
    ensure_collection()

    data: list[dict[str, Any]] = []
    ids: list[str] = []

    for record in records:
        text = record["text"]
        if not isinstance(text, str) or not text.strip():
            msg = "text 必须是非空字符串"
            raise ValueError(msg)
        if len(text) > _MAX_TEXT_CHARS:
            msg = f"单条文本 {len(text)} 字符，超过上限 {_MAX_TEXT_CHARS}。请先切段再写入"
            raise ValueError(msg)

        record_id = record.get("id") or uuid.uuid4().hex
        if len(record_id) > _MAX_ID_CHARS:
            msg = f"id 长度 {len(record_id)} 超过上限 {_MAX_ID_CHARS}"
            raise ValueError(msg)

        data.append(
            {
                "id": record_id,
                "text": text,
                "embedding": _check_vector(record["embedding"]),
                "metadata": record.get("metadata") or {},
            }
        )
        ids.append(record_id)

    client.upsert(collection_name=_COLLECTION, data=data)
    logger.info("写入 %d 条文本向量到 %s", len(data), _COLLECTION)
    return ids


# ══════════════════════════════════════════════════════════════════
# 检索
# ══════════════════════════════════════════════════════════════════


def _to_hits(raw: Any) -> list[VectorHit]:
    """把 pymilvus 的返回（嵌套 list[dict]）转成 VectorHit 列表。

    pymilvus 每条结果长这样：
        {"id": "...", "distance": 0.83, "entity": {"text": "...", "metadata": {...}}}
    字段名叫 distance，但 COSINE 下它就是余弦相似度，越大越像。
    """
    hits: list[VectorHit] = []
    for group in raw:
        for item in group:
            entity = item.get("entity") or {}
            hits.append(
                VectorHit(
                    id=str(item.get("id", "")),
                    score=float(item.get("distance", 0.0)),
                    text=str(entity.get("text", "")),
                    metadata=dict(entity.get("metadata") or {}),
                )
            )
    return hits


def search_texts(
    query_embedding: Sequence[float],
    *,
    top_k: int = _DEFAULT_TOP_K,
    expr: str | None = None,
) -> list[VectorHit]:
    """按向量检索，返回最像的 top_k 条。

    expr 是 Milvus 的标量过滤表达式，比如只查本城攻略：
    'metadata["city"] == "广州"'（guide_rag 和种子脚本都这么用）。
    """
    if top_k <= 0:
        msg = f"top_k 必须大于 0，收到 {top_k}"
        raise ValueError(msg)

    client = get_client()
    ensure_collection()

    raw = client.search(
        collection_name=_COLLECTION,
        data=[_check_vector(query_embedding)],
        anns_field="embedding",
        limit=top_k,
        output_fields=["text", "metadata"],
        search_params={"metric_type": _METRIC, "params": {}},
        filter=expr or "",
    )
    hits = _to_hits(raw)
    logger.info("检索 %s 返回 %d 条（top_k=%d）", _COLLECTION, len(hits), top_k)
    return hits


def search_by_text(
    query: str,
    *,
    top_k: int = _DEFAULT_TOP_K,
    expr: str | None = None,
) -> list[VectorHit]:
    """便利函数：给一句中文，内部先算向量再检索。

    攻略检索 MCP（guide_rag）和种子脚本都直接用这个，
    免得每个调用点都写一遍 encode_texts。
    """
    if not isinstance(query, str) or not query.strip():
        msg = "query 必须是非空字符串"
        raise ValueError(msg)

    # 查询侧要加 bge 的前缀指令，入库侧不加（见 text_embedder.py 文件头）
    vector = encode_texts([query], is_query=True)[0]
    return search_texts(vector, top_k=top_k, expr=expr)


# ══════════════════════════════════════════════════════════════════
# 删除
# ══════════════════════════════════════════════════════════════════


def delete_by_ids(ids: Sequence[str]) -> int:
    """按主键删除，返回删除条数。日记被删时上层要记得调这里，否则会留下孤儿向量。"""
    if not ids:
        return 0

    client = get_client()
    ensure_collection()

    result: Any = client.delete(collection_name=_COLLECTION, ids=list(ids))
    count = int((result or {}).get("delete_count", 0))
    logger.info("从 %s 删除 %d 条向量", _COLLECTION, count)
    return count


def drop_collection() -> None:
    """整表删除（自检和测试专用）。生产别调。"""
    client = get_client()
    client.drop_collection(_COLLECTION)
    logger.warning("已删除 collection：%s", _COLLECTION)


# ══════════════════════════════════════════════════════════════════
# 异步包装：把同步的 pymilvus 丢进线程池，别堵事件循环
# ══════════════════════════════════════════════════════════════════


async def aupsert_texts(records: Sequence[TextRecord]) -> list[str]:
    """upsert_texts 的异步版。"""
    return await asyncio.to_thread(upsert_texts, records)


async def asearch_texts(
    query_embedding: Sequence[float],
    *,
    top_k: int = _DEFAULT_TOP_K,
    expr: str | None = None,
) -> list[VectorHit]:
    """search_texts 的异步版。"""
    return await asyncio.to_thread(search_texts, query_embedding, top_k=top_k, expr=expr)


async def asearch_by_text(
    query: str,
    *,
    top_k: int = _DEFAULT_TOP_K,
    expr: str | None = None,
) -> list[VectorHit]:
    """search_by_text 的异步版（bge 编码本身也会在线程里算）。"""
    return await asyncio.to_thread(search_by_text, query, top_k=top_k, expr=expr)


async def adelete_by_ids(ids: Sequence[str]) -> int:
    """delete_by_ids 的异步版。"""
    return await asyncio.to_thread(delete_by_ids, ids)


# ══════════════════════════════════════════════════════════════════
# 自检：真库跑一遍"建表 → 写 → 搜 → 删"
# ══════════════════════════════════════════════════════════════════


def _selfcheck() -> None:
    """跑一次就知道 Milvus 通不通。直接执行本文件即可：

        D:\\toolcode\\anaconda3\\envs\\langgraph311\\python.exe -m app.infrastructure.vector_store.text_store
    """
    print("=" * 60)
    print("text_store 自检")
    print("=" * 60)

    ensure_collection()
    client = get_client()
    print(f"collection 就绪，当前条数：{_count(client)}")

    samples = [
        ("成都的宽窄巷子人挤人，晚上找了家小店吃牛油锅底，辣得直冒汗，但真香。", {"entry_id": 1}),
        ("雪山日照金山那十分钟，风大到手抖，照片还是拍虚了两张。", {"entry_id": 2}),
        ("今天股票又跌了，心情跟天气一样阴。", {"entry_id": 3}),
    ]
    texts = [s[0] for s in samples]
    print(f"\n[1/4] 用 bge 编码 {len(texts)} 段日记……")
    vectors = encode_texts(texts)

    records: list[TextRecord] = [
        {"text": texts[i], "embedding": vectors[i], "metadata": samples[i][1]} for i in range(3)
    ]
    print("[2/4] 写入 Milvus……")
    ids = upsert_texts(records)
    print(f"      主键：{ids}")

    print(f"      当前条数：{_count(client)}")

    print("\n[3/4] 查'上次吃火锅那次'：")
    hits = search_by_text("上次吃火锅那次", top_k=3)
    for rank, hit in enumerate(hits, start=1):
        print(f"      {rank}. score={hit['score']:.3f}  {hit['text'][:34]}…  {hit['metadata']}")

    if not hits:
        print("      !! 一条都没搜到，检查 load_collection 和 flush")
    elif hits[0]["metadata"].get("entry_id") == 1:
        print("      排序正确：火锅那条排第一")
    else:
        print("      !! 排序异常：第一条不是火锅那条")

    print("\n[4/4] 删掉自检写入的数据：")
    deleted = delete_by_ids(ids)
    print(f"      删除 {deleted} 条，剩余 {_count(client)} 条")

    print("\n自检结束。collection 保留（空表），下次直接复用。")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    _selfcheck()
