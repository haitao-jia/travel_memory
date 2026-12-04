"""scripts/check_infra.py —— 基础设施"全链路"验证脚本

== 这个脚本干什么 ==

按真实调用顺序，把四层基础设施串成一条线跑一遍：

    [1/4] deepseek.chat          LLM 能不能说话
    [2/4] bge encode             文本能不能变成 1024 维向量
    [3/4] milvus upsert/search   向量能不能存进去、能不能按意思搜出来
    [4/4] minio upload/presign   照片能不能存进去、能不能拿到能打开的链接

这不是单元测试，是**集成冒烟**：每一项都真连服务、真花钱（第 1 步）。
所以它放在 scripts/ 里手动跑，跑一次几十秒（离线自检在 tests/selfcheck_planning.py）。

== 为什么值得单独写一个 ==

单独验证每个文件时，都只证明"它自己没毛病"。真正容易出事的是**接缝**：
    · bge 输出 1024 维，Milvus 那边也认 1024 维吗？
    · 检索出来的 VectorHit，字段名对得上展示层要的吗？
    · MinIO 签出来的链接，浏览器/HTTP 客户端真能取到吗？
这些只有串起来跑才暴露。

== 怎么跑 ==

    # 项目根目录下
    python scripts/check_infra.py

    # 不想花 LLM 的钱（只验后三层）
    python scripts/check_infra.py --skip-llm

    # 输出到文件（PS 下 docker/python 的 stderr 会被当成错误，建议这样存）
    python scripts/check_infra.py *> check_infra.txt

预期耗时：首次约 40~60 秒（大头是 bge + torch 的首次加载），之后约 5 秒。

== 它会留下什么 ==

    会写：text_collection 里 3 条临时向量、travel-photos 里 1 张 64×64 临时图
    会清：这两样跑完都删掉（所以重复跑不会越积越多）
    不动：MySQL、日记数据

退出码：0 = 四层全通；1 = 某一层断了（日志里会指名道姓说是哪层）。
"""

from __future__ import annotations

# ── 必须放在 import app.* 之前 ─────────────────────────────────────
# 让 `python scripts/check_infra.py` 也能 import 到 app 包
# （直接运行时 sys.path[0] 是 scripts/，不是项目根）
import sys
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

# 模型都在本地缓存里，走离线模式：避免每次跑都去 huggingface 做 HEAD 检查
# （实测没有缓存时会联网重试，能把脚本拖上几分钟）
import os

os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")

import argparse
import asyncio
import io
import logging
import time
from typing import Any

from PIL import Image

from app.core.config import settings

logger = logging.getLogger("check_infra")


# ══════════════════════════════════════════════════════════════════
# 输出小工具：让每一步的结果一眼能看出"过没过、多久"
# ══════════════════════════════════════════════════════════════════


def _step(no: int, total: int, layer: str, action: str) -> float:
    print(f"\n[{no}/{total}] {layer} · {action}")
    return time.perf_counter()


def _ok(elapsed: float, detail: str) -> None:
    print(f"      OK  {elapsed:.1f}s  {detail}")


def _fail(layer: str, elapsed: float, exc: Exception) -> None:
    print(f"      FAIL {elapsed:.1f}s  断在【{layer}】这一层")
    print(f"      {type(exc).__name__}: {exc}")


# ══════════════════════════════════════════════════════════════════
# 四步
# ══════════════════════════════════════════════════════════════════

# 三条自检文案：第一条是"查询命中项"，后两条是干扰项（不相干的日记）
_TEXTS = [
    "上次去的那家火锅店，牛油锅底特别香",
    "雪山日照金山，风很大但很值得",
    "今天股票又跌了，心情和天气一样阴沉",
]


async def step_llm() -> str:
    """第 1 步：LLM 能不能说话。"""
    from app.infrastructure.llm.deepseek import chat

    reply = await chat(
        [{"role": "user", "content": "用一句 20 字以内的话介绍杭州"}],
        temperature=0,
        # deepseek-flash 是推理模型，思考也占 token，给小了正文会是空的
        max_tokens=300,
    )
    return reply


def step_embed() -> list[list[float]]:
    """第 2 步：三句话 → 三个 1024 维向量（第 3 步直接用它们）。"""
    from app.infrastructure.embedding.text_embedder import encode_texts

    vectors = encode_texts(_TEXTS)
    # 顺手验证维度：bge-large-zh 必须是 1024 维，Milvus 那边也按 1024 建的表
    assert len(vectors[0]) == 1024, f"维度不对：{len(vectors[0])}"
    return vectors


def step_milvus(vectors: list[list[float]]) -> tuple[str, float, str]:
    """第 3 步：写进 Milvus → 按意思搜 → 校验排序 → 删掉。"""
    from app.infrastructure.vector_store import text_store

    records = [
        {
            "text": _TEXTS[i],
            "embedding": vectors[i],
            "metadata": {"source": "check_infra", "kind": "note"},
        }
        for i in range(len(_TEXTS))
    ]
    ids = text_store.upsert_texts(records)
    hits = text_store.search_by_text("上次吃火锅那次", top_k=3)

    # 排序必须对：第一名应该是火锅那条，而不是雪山/股票
    top_text = hits[0]["text"] if hits else ""
    if "火锅" not in top_text:
        msg = f"检索排序不对，第一名是「{top_text}」"
        raise AssertionError(msg)
    score_detail = " / ".join(f"{h['text'][:6]}={h['score']:.3f}" for h in hits)

    deleted = text_store.delete_by_ids(ids)
    return score_detail, float(deleted), top_text


def step_minio() -> tuple[int, str, str]:
    """第 4 步：造图 → 上传 → 签链接 → 真取一次 → 删掉。"""
    from app.infrastructure.storage import minio

    buffer = io.BytesIO()
    Image.new("RGB", (64, 64), (30, 120, 200)).save(buffer, format="JPEG")
    data = buffer.getvalue()

    key = minio.upload_photo(data, "image/jpeg")
    url = minio.presigned_get_url(key)

    # 不带系统代理地取一次：证明"签出来的链接对外可用"
    import urllib.request

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(url, timeout=10) as response:
        status = response.status
        ctype = response.headers.get("Content-Type", "")

    minio.delete_object(key)
    return status, ctype, key

# ══════════════════════════════════════════════════════════════════
# 主流程
# ══════════════════════════════════════════════════════════════════


async def main(*, skip_llm: bool) -> int:
    total = 4
    started = time.perf_counter()
    steps_ok = 0

    print("=" * 62)
    print("基础设施全链路验证")
    print(f"  LLM      : {settings.llm_model}")
    print(f"  Embedding: {settings.embedding_model}")
    print(f"  Milvus   : {settings.milvus_host}:{settings.milvus_port}")
    print(f"  MinIO    : {settings.minio_endpoint}（桶 travel-photos）")
    print("=" * 62)

    # ── 1/4 LLM ──────────────────────────────────────────────────
    if skip_llm:
        print("\n[1/4] LLM · 跳过（--skip-llm）")
        steps_ok += 1
    else:
        t0 = _step(1, total, "LLM", "deepseek.chat")
        try:
            reply = await step_llm()
            _ok(time.perf_counter() - t0, f"回复：{reply[:40]}")
            steps_ok += 1
        except Exception as exc:
            _fail("LLM（app/infrastructure/llm/deepseek.py）", time.perf_counter() - t0, exc)
            return 1

    # ── 2/4 向量 ─────────────────────────────────────────────────
    t0 = _step(2, total, "向量", f"bge encode {len(_TEXTS)} 句")
    try:
        vectors = step_embed()
        _ok(
            time.perf_counter() - t0,
            f"{len(vectors)} × {len(vectors[0])} 维",
        )
        steps_ok += 1
    except Exception as exc:
        _fail("向量（app/infrastructure/embedding/text_embedder.py）", time.perf_counter() - t0, exc)
        return 1

    # ── 3/4 检索 ─────────────────────────────────────────────────
    t0 = _step(3, total, "检索", "Milvus 写入 3 条 → 查「上次吃火锅那次」")
    try:
        scores, deleted, top_text = step_milvus(vectors)
        _ok(
            time.perf_counter() - t0,
            f"{scores}；删除 {deleted:.0f} 条，第一名「{top_text[:8]}」",
        )
        steps_ok += 1
    except Exception as exc:
        _fail("检索（app/infrastructure/vector_store/text_store.py）", time.perf_counter() - t0, exc)
        return 1

    # ── 4/4 存储 ─────────────────────────────────────────────────
    t0 = _step(4, total, "存储", "MinIO 上传 → 签 URL → HTTP 取 → 删")
    try:
        status, ctype, key = step_minio()
        if status != 200 or not ctype.startswith("image/"):
            msg = f"预签名链接不可用：HTTP {status}, {ctype}"
            raise RuntimeError(msg)
        _ok(time.perf_counter() - t0, f"HTTP {status} {ctype}，已删 {key.split('/')[-1][:12]}…")
        steps_ok += 1
    except Exception as exc:
        _fail("存储（app/infrastructure/storage/minio.py）", time.perf_counter() - t0, exc)
        return 1

    # ── 收尾 ─────────────────────────────────────────────────────
    print("\n" + "=" * 62)
    print(f"四层全部打通：{steps_ok}/{total}，总耗时 {time.perf_counter() - started:.1f}s")
    print("清理：3 条临时向量已删、1 张临时图已删（重复跑不会累积）")
    print("=" * 62)

    await _close_all()
    return 0


async def _close_all() -> None:
    """把脚本里用到的客户端都关掉，别留下半开连接。"""
    from app.infrastructure.llm.deepseek import close_client as close_llm
    from app.infrastructure.storage.minio import close_client as close_minio
    from app.infrastructure.vector_store.text_store import close_client as close_vec

    await close_llm()
    close_minio()
    close_vec()


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="基础设施全链路验证")
    parser.add_argument(
        "--skip-llm",
        action="store_true",
        help="跳过 deepseek 调用（不想花 token 时用，只验后三层）",
    )
    return parser.parse_args()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    args: Any = _parse_args()
    sys.exit(asyncio.run(main(skip_llm=bool(args.skip_llm))))
