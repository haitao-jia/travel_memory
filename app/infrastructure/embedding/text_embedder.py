"""app/infrastructure/embedding/text_embedder.py —— 中文文本向量化（bge-large-zh）

== 这个文件干什么 ==

把一段文字变成 1024 个小数（一个"意思坐标"）。
它出现在链路里的两个地方：

    写：用户写完一篇随笔 / 存一篇攻略
        文字 → encode_texts() → 1024 维 → 交给 vector_store 存进 Milvus

    读：用户搜"去年在成都吃火锅那次"
        查询词 → encode_texts(is_query=True) → 1024 维 → 去 Milvus 找最近的

== 为什么是"向量"，不是关键词 ==

关键词搜索只能命中同样的字。"火锅"搜不到"牛油锅底真香"。
向量搜索比的是"意思的坐标"：意思相近，坐标就接近，就能互相对上。

== 为什么用 bge-large-zh-v1.5，而且是本地跑 ==

    中文检索强   BAAI 出的中文检索专用模型，中文语义匹配是强项
    1024 维      维度高，能装下更细的语义差别
    能本地跑     1.3GB 权重，CPU 也能算；不花钱、不联网、不用 key

对比调 API：每写一条日记都要算一次，属于高频操作，本地最划算。

== 首次使用要下模型 ==

权重约 1.3GB，从 HuggingFace 直连国内常超时。第一次跑之前先设镜像：

    $env:HF_ENDPOINT = "https://hf-mirror.com"

下完缓存在 C:\\Users\\<你>\\.cache\\huggingface，之后加载只读本地
（实测缓存 1370MB / 22 个文件，加载约 10 秒）。

== 三个关键设计 ==

① 模型全局只加载一次（单例 + 加锁）
   加载要读 1.3GB 权重、初始化 torch，10~30 秒。每次请求都加载一遍，
   等于每个用户都要等半分钟，内存里还会堆好几份同样的权重。

② 输出必须归一化（normalize_embeddings=True）
   归一化 = 把每个向量缩放到长度 1。这样余弦相似度就等于内积，
   Milvus 用内积（IP）算得比余弦（COSINE）快。
   而且长度统一之后，比较的就只剩"方向"，方向才是意思。

③ CPU 推理必须丢到线程池（asyncio.to_thread）
   后端是异步的，所有请求共用一条事件循环。模型推理是纯 CPU 计算，
   稳定后单条约 50ms、12 条一批 0.3 秒，但**首次**要 30 秒上下
   （加载权重 + torch 首次推理预热）。这期间如果占住事件循环，
   表现就是"一个人在上传日记，别人连 /health 都打不开"。
   所以对外提供 async 版本，把计算放进线程。

== 查询侧的前缀（bge 特有的用法）==

bge 系列中文检索模型建议：**查询侧**在句子前加一句指令

    为这个句子生成表示以用于检索相关文章：

入库侧（攻略段落）不加。这样"被查的东西"和"要查的话"分别落在
略有差异的位置，检索准确率会提升。参数 is_query=True 就是干这个用的。

== 一个实测出来的经验值 ==

同一模型、都是中文短句时，余弦分值整体偏"平"：
    意思相关的两句  常在 0.40~0.65（实测两个火锅句子 0.490）
    意思无关的两句  常在 0.25~0.35（实测火锅 vs 股票 0.292）

所以判"相关"的阈值**不能按 0.7 这种想法设**（那会一条都搜不出来），
要按 0.45~0.5 起步。判断相关性永远看"相对排序 + 经验阈值"，不看绝对分值。

== 出错时抛什么 ==

这里不涉及网络和外部服务，所以不套 LLMServiceError：
    传错类型（不是字符串）→ TypeError   （"类型不对"用 TypeError，这是 Python 的约定）
    传空字符串            → ValueError
    模型加载失败 / 维度不对 → RuntimeError
上层按普通异常处理即可。
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from collections.abc import Sequence
from typing import Any, cast

import numpy as np

from app.core.config import settings

logger = logging.getLogger(__name__)

# ══════════════════════════════════════════════════════════════════
# 离线开关：必须在 sentence-transformers 真正加载模型之前设好
# ══════════════════════════════════════════════════════════════════
# 权重已经缓存在本机（约 1370MB），但 sentence-transformers 默认会去
# huggingface.co 做一次 HEAD 检查：每个文件超时 10 秒、最多重试 5 轮。
# 离线环境下这一步能把"预热"拖成 40 秒以上的纯等待，日志里还刷一屏
# ConnectTimeout —— 看起来像模型坏了，其实只是它在等一个连不上的域名。
#
# 为什么用 setdefault 而不是直接赋值：别覆盖用户显式设置，
# 真想在线更新模型时仍然可以 HF_HUB_OFFLINE=0 覆盖回来。
#
# 为什么放这里而不是文件开头：sentence_transformers 是懒加载的
# （get_model 内部才 import），所以模块级任何位置设置都来得及，
# 放 logger 之后还能避开"import 不在文件顶部"的 lint 提示。
# guide_rag.py 里那段同样的 setdefault 管的是 server 子进程，各管各的。
os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")

# 输出维度。写死成常量，是为了在 Milvus 建集合时能对上（那边也要 1024）
_DIM = 1024

# bge 的查询前缀：只加在"查询词"上，入库的段落不加（见文件头说明）
_QUERY_PREFIX = "为这个句子生成表示以用于检索相关文章："

# 单批送进模型的最大条数。批量太大会一口气吃光内存，32 是稳的默认值
_BATCH_SIZE = 32

# 模型能吃的最大长度（token）。bge 默认 512，超了会被截断，
# 超长文本（比如一整篇攻略）应该在调用前自己切段。
_MAX_SEQ_LENGTH = 512

# ══════════════════════════════════════════════════════════════════
# 模型单例
# ══════════════════════════════════════════════════════════════════
_model: Any | None = None
# 加锁的原因：async 版本跑在线程池里，两个请求可能同时发现"还没加载"，
# 于是同时加载两份模型（内存翻倍 + 加载时间翻倍）。锁保证只有一个动手。
_model_lock = threading.Lock()


def get_model() -> Any:
    """拿到全局唯一的向量模型（没有就加载一个）。

    返回类型写成 Any 是为了不让 heavy 的 SentenceTransformer 类型
    渗透到每个调用方的类型签名里；本文件内部所有用法都受这里的实现约束。
    """

    global _model

    if _model is not None:
        return _model

    with _model_lock:
        # 双检：可能在等锁的时候，别的线程已经把模型建好了
        if _model is None:
            from sentence_transformers import SentenceTransformer

            started = time.perf_counter()
            try:
                model = SentenceTransformer(
                    settings.embedding_model,
                    # cpu / cuda，来自 .env 的 EMBEDDING_DEVICE
                    device=settings.embedding_device,
                )
            except Exception as exc:
                raise RuntimeError(
                    f"文本向量模型加载失败（{settings.embedding_model}）：{exc}。"
                    "首次使用需要下载约 1.3GB，建议先设 HF_ENDPOINT=https://hf-mirror.com"
                ) from exc

            # 超长文本会被模型静默截断，这里显式设一下，让行为写明白
            model.max_seq_length = _MAX_SEQ_LENGTH
            _model = model
            logger.info(
                "文本向量模型已加载：%s（device=%s，耗时 %.1fs）",
                settings.embedding_model,
                settings.embedding_device,
                time.perf_counter() - started,
            )

    return _model


def warm_up() -> None:
    """预热：把模型加载进内存，并且**真的算一次**。

    为什么加载完还要再 encode 一句：
        光 get_model() 只是把 1.3GB 权重读进来。torch 的"首次推理"还要额外
        初始化算子、分配内存，实测再加约 25 秒（第 1 次 encode 37s，第 2 次 0.14s）。
        如果预热只加载不推理，这 25 秒就原封不动留给第一个真实用户，
        等于白预热。所以这里拿一句废话真跑一遍，把首次推理的开销提前付掉。

    可选调用。不预热也能用（第一次请求会慢三十多秒），
    需要启动时预热的上层自己调 —— 本项目的 `app/main.py` 就在 lifespan
    里用后台任务的方式调了它，服务起来约 1 分钟后模型是热的。
    """

    get_model()
    encode_texts(["预热"])  # 结果丢掉，只为了让 torch 走完第一次完整的推理路径


# ══════════════════════════════════════════════════════════════════
# 编码：文字 → 向量
# ══════════════════════════════════════════════════════════════════
def encode_texts(texts: Sequence[str], *, is_query: bool = False) -> list[list[float]]:
    """把 N 段文字编成 N 个 1024 维向量（同步函数，CPU 计算）。

    参数：
        texts     一维的字符串序列。空列表返回空列表，不是错误
        is_query  True = 这是"查询词"，会加 bge 的检索前缀；
                  False（默认）= 这是"被查的内容"，不加

    返回：list[list[float]]，长度和 texts 一致，每个内层列表 1024 个 float，
          且每个向量的长度（L2 范数）都是 1（已归一化）。

    注意：不要在这里做的事 —— 不要 commit、不要碰数据库、不要写 Milvus。
          本文件只负责"文字进，数字出"这一件事。
    """

    if not texts:
        return []

    for i, text in enumerate(texts):
        if not isinstance(text, str):
            raise TypeError(f"encode_texts 只接受字符串，第 {i} 项是 {type(text).__name__}")
        if not text.strip():
            raise ValueError(f"encode_texts 第 {i} 项是空字符串（空串没有语义，算出来也没用）")

    payload = [f"{_QUERY_PREFIX}{t}" for t in texts] if is_query else list(texts)

    model = get_model()
    started = time.perf_counter()
    vectors = model.encode(
        payload,
        # 归一化：让每行长度变成 1，余弦相似度就等价于内积
        normalize_embeddings=True,
        # 返回 numpy 数组（更快），最后再转成 Python list 给上层
        convert_to_numpy=True,
        batch_size=_BATCH_SIZE,
        show_progress_bar=False,
    )
    elapsed_ms = (time.perf_counter() - started) * 1000

    vectors = np.asarray(vectors, dtype=np.float32)
    # 形状必须是 (条数, 1024)。对不上说明模型选错了，Milvus 那边建集合也会错
    if vectors.ndim != 2 or vectors.shape[1] != _DIM:
        raise RuntimeError(
            f"向量维度异常：期望 (N, {_DIM})，实际 {vectors.shape}。"
            "检查 EMBEDDING_MODEL 是否是 bge-large-zh-v1.5"
        )

    logger.debug(
        "文本编码 %d 条（is_query=%s）耗时 %.1f ms",
        len(vectors),
        is_query,
        elapsed_ms,
    )

    # tolist() 之后就是 list[list[float]]，能直接 json.dumps，也能直接喂给 Milvus。
    # numpy 把这个方法的返回标成 Any，所以 cast 一下，让类型信息继续往下传。
    return cast(list[list[float]], vectors.tolist())


async def aencode_texts(texts: Sequence[str], *, is_query: bool = False) -> list[list[float]]:
    """encode_texts 的异步版本 —— **API / service 层用这个**。

    为什么必须走线程池：见文件头【设计 ③】。直接 await encode_texts 也不行，
    它是同步函数，await 一个普通函数没有意义；在协程里直接调它，
    则会在计算期间阻塞整条事件循环。
    """

    return await asyncio.to_thread(encode_texts, texts, is_query=is_query)


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    """两个向量的余弦相似度。给自检和上层排序用。

    因为 encode 已经归一化过，这里其实算的就是内积；
    但仍然按余弦公式写，万一以后传进来未归一化的向量也不会算错。
    """

    va = np.asarray(a, dtype=np.float32)
    vb = np.asarray(b, dtype=np.float32)
    norm = float(np.linalg.norm(va) * np.linalg.norm(vb))
    if norm == 0.0:
        return 0.0
    return float(np.dot(va, vb) / norm)


# ══════════════════════════════════════════════════════════════════
# 自检：直接 python -m app.infrastructure.embedding.text_embedder
# ══════════════════════════════════════════════════════════════════
_SELF_CHECK_TEXTS = ["成都牛油锅底真香", "锦里那家火锅很辣", "今天股票跌了"]


async def _selfcheck() -> None:
    started = time.perf_counter()
    vectors = await aencode_texts(_SELF_CHECK_TEXTS)
    print(f"[1] 编码 {len(vectors)} 条耗时 {time.perf_counter() - started:.2f}s")
    print(f"    维度 = {len(vectors[0])}（应为 {_DIM}）")
    lengths = [round(float(np.linalg.norm(np.array(v, dtype=np.float32))), 4) for v in vectors]
    print(f"    每行长度 = {lengths}（应为 1.0，说明已归一化）")

    print("[2] 余弦相似度矩阵")
    names = ["牛油锅底", "火锅很辣", "股票跌了"]
    print("           " + "  ".join(f"{n:>8s}" for n in names))
    for i, name in enumerate(names):
        row = "  ".join(f"{cosine(vectors[i], vectors[j]):8.3f}" for j in range(len(names)))
        print(f"{name:>8s}  {row}")

    print(
        f"[3] 期望：两个火锅句子 > 火锅与股票；实测 "
        f"{cosine(vectors[0], vectors[1]):.3f} vs {cosine(vectors[0], vectors[2]):.3f}"
    )
    print(
        "    提示：这一组实测约 0.49 / 0.29 —— bge 的分值整体偏平，"
        "检索阈值取 0.45~0.5，不要按 0.7 设。"
    )

    # 最后验证查询前缀是不是真的改了向量（加了前缀的查询词应该和原句不同）
    query = "去年吃火锅那次"
    plain = await aencode_texts([query])
    with_prefix = await aencode_texts([query], is_query=True)
    print(
        f"[4] 查询前缀效果：加前缀后与原句的余弦 = {cosine(plain[0], with_prefix[0]):.3f}"
        "（应明显小于 1，说明前缀确实参与了编码）"
    )
    print(f"    查询 vs 段落（不加前缀）= {cosine(plain[0], vectors[0]):.3f}")
    print(f"    查询 vs 段落（加前缀）  = {cosine(with_prefix[0], vectors[0]):.3f}")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    asyncio.run(_selfcheck())
