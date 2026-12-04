"""app/infrastructure/storage/minio.py —— 照片文件存储（MinIO / S3 兼容）

== 这个文件干什么 ==

照片的"文件柜"：一张照片进来，这里负责三件事：

    ① 收下字节，起一个不会重名的名字，放进桶 travel-photos   → upload_photo()
    ② 给前端一个带期限的可访问链接                      → presigned_get_url()
    ③ 照片不要了，把文件删掉                                  → delete_object()

它是照片链路的**第一步**：MinIO 没存好，游迹的日记条目（diary_photos）
就无从引用"这张图在哪"这个答案。

== 为什么图片不进 MySQL ==

一张 5MB 的照片如果进库：库体积几个月几十 GB、备份变慢、读一张图要占一条
数据库连接。对象存储天生按"桶 + 对象名"存大文件，还带**临时链接**能力。
所以分工是：MinIO 存字节，MySQL 的 diary_photos.photo_url 只存"门牌号"。

== 库里存什么：object key，不是完整 URL（重要决策）==

    key（存在 diary_photos.photo_url 里的）：
        photos/20261114/9f3c1a2b….jpg
    URL（展示时才现场生成，不落库）：
        http://127.0.0.1:9000/travel-photos/photos/20261114/9f3c1a2b….jpg?X-Amz-Signature=…

理由：presigned URL 是**有期限的通行证**（我们签 1 小时）。把它存进库，
第二天就是一堆死链；而且以后服务换地址部署，所有老 URL 全废。
key 是永久的门牌号，签名每次现算。

== 桶是私有的，不能公开读 ==

公开桶 = 谁拿到 key 谁就能看。这里存的是私人日记照片，所以桶保持私有。
合法看图方式有两种：后端同域转发（`GET /api/v1/uploads/file?key=…`，页面在用），
或临时预签名 URL（本文件的 presigned_get_url，只剩诊断脚本和自检在用）。
别人改了 URL 里的参数，签名立刻失效。

== 三个实战坑（都踩过或验证过）==

① endpoint 必须写 127.0.0.1，不能写 localhost
   Windows 上 localhost 先解析到 IPv6 的 ::1。实测：minio 客户端连
   localhost:9000 会在 5 秒后 ReadTimeoutError，连 127.0.0.1:9000 是 0.01 秒成功。
   （这是"localhost 走 IPv6"小坑在本项目的第二次出现，第一次是 MySQL。）

② 签名里带的是"主机名"，签名和访问必须用同一个地址
   presigned URL 长这样：http://<endpoint>/<bucket>/<key>?X-Amz-Signature=…
   这个 <endpoint> 就是创建 client 时用的地址。用 A 地址签名、用 B 地址访问，
   MinIO 会回 403 SignatureDoesNotMatch。
   所以配置分两项：
       MINIO_ENDPOINT          后端自己访问用（上传、下载、删除）
       MINIO_PUBLIC_ENDPOINT   签发给浏览器/前端用的对外地址
   现在两者都是 127.0.0.1:9000；将来把服务放到别的机器或手机访问时，
   只改这一行配置，代码不用动。

③ 对象名绝不用用户上传的原始文件名
   中文名、同名覆盖、`../` 路径穿越全是雷。统一用 uuid4，按日期分目录：
       photos/20261114/9f3c1a2b4d5e6f70.jpg
   好处：天然不重名、方便以后按日期批量清理。

== 边界：这里不做什么 ==

    不做：图片压缩、缩略图（上传前由前端压好再传，见 journal_edit.html / travel_book.html）
    不做：写 MySQL（repositories/diary.py）
    不做：删日记时的级联编排（api 层的事）
    不做：分片上传（单张卡在 10MB 以内，用不上）

== 出错时抛什么 ==

    MinIO 连不上 / 桶建不了 → RuntimeError
    类型不支持、超大小、空文件、key 非法 → ValueError
    key 不存在（stat） → ValueError（由 SDK 的 S3Error 翻译而来）
"""

from __future__ import annotations

import asyncio
import io
import logging
import threading
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from minio import Minio
from minio.error import S3Error

from app.core.config import settings

logger = logging.getLogger(__name__)

# ══════════════════════════════════════════════════════════════════
# 常量
# ══════════════════════════════════════════════════════════════════

# 桶名：全局唯一、只能小写字母数字和连字符。compose 注释里也是这个名字
_BUCKET = "travel-photos"

# 单张照片上限 10MB。
_MAX_BYTES = 10 * 1024 * 1024

# 只收这三种。gif 是动图，bmp/tiff 还得转换，都不收
_ALLOWED_CONTENT_TYPES = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
}

# 后缀 → content_type（从本地文件上传时用）
_SUFFIX_TO_TYPE = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}

# 预签名默认有效期 1 小时；S3 协议上限 7 天
_DEFAULT_EXPIRES = 3600
_MIN_EXPIRES = 60
_MAX_EXPIRES = 7 * 24 * 3600


# ══════════════════════════════════════════════════════════════════
# 客户端单例（两个：后端访问用、签发给前端用）
# ══════════════════════════════════════════════════════════════════

_client: Minio | None = None
_public_client: Minio | None = None
# 必须是可重入锁：get_public_client() 在持锁期间会调 get_client()，
# 后者也要拿这把锁。用普通 Lock 会在"两个客户端都还没建"的首个请求上死锁，
# 之后所有要签名 URL 的请求都卡在锁上（表现为图片加载不出来、页面其它请求排队）
_client_lock = threading.RLock()


def _make_client(endpoint: str) -> Minio:
    client = Minio(
        endpoint,
        access_key=settings.minio_access_key,
        secret_key=settings.minio_secret_key,
        secure=False,  # 本地 http；上线换 https 时这里改 True
    )
    logger.info("MinIO 客户端已创建：%s", endpoint)
    return client


def get_client() -> Minio:
    """后端自己用的客户端（上传 / 删除 / 查询）。"""
    global _client

    if _client is not None:
        return _client

    with _client_lock:
        if _client is None:
            endpoint = settings.minio_endpoint
            try:
                probe = _make_client(endpoint)
                # 探一下：连不上就别等到真正上传时才炸
                probe.bucket_exists(_BUCKET)
                _client = probe
            except Exception as exc:  # pragma: no cover - 依赖真实服务
                msg = (
                    f"MinIO 连接失败（{endpoint}）：{type(exc).__name__}: {exc}。"
                    "请确认容器 travel-minio 已启动，且 MINIO_ENDPOINT 用 127.0.0.1 而不是 localhost"
                )
                raise RuntimeError(msg) from exc

    return _client


def get_public_client() -> Minio:
    """签发预签名 URL 用的客户端（地址对浏览器可达）。

    没配 MINIO_PUBLIC_ENDPOINT 时回退到 MINIO_ENDPOINT —— 本地开发两者相同。
    """
    global _public_client

    if _public_client is not None:
        return _public_client

    with _client_lock:
        if _public_client is None:
            endpoint = settings.minio_public_endpoint or settings.minio_endpoint
            if endpoint == settings.minio_endpoint:
                # 地址一样就复用同一个客户端，不重复建连接池
                _public_client = get_client()
            else:
                _public_client = _make_client(endpoint)

    return _public_client


def close_client() -> None:
    """释放客户端。minio 客户端是无状态 HTTP 池，置空即可让下次重建。"""
    global _client, _public_client

    with _client_lock:
        _client = None
        _public_client = None
        logger.info("MinIO 客户端已关闭（storage/minio）")


# ══════════════════════════════════════════════════════════════════
# 桶
# ══════════════════════════════════════════════════════════════════


def ensure_bucket(bucket: str = _BUCKET) -> None:
    """确保桶存在（幂等）。桶默认就是私有的，不设置任何公开读策略。"""
    client = get_client()

    if client.bucket_exists(bucket):
        logger.info("桶已存在：%s", bucket)
        return

    client.make_bucket(bucket)
    logger.info("已创建私有桶：%s", bucket)


# ══════════════════════════════════════════════════════════════════
# 上传
# ══════════════════════════════════════════════════════════════════


def build_object_key(content_type: str, *, day: datetime | None = None) -> str:
    """生成对象名：photos/20261114/<uuid4>.jpg

    不用原始文件名：中文、同名覆盖、路径穿越都是雷。
    """
    suffix = _ALLOWED_CONTENT_TYPES.get(content_type)
    if suffix is None:
        msg = f"不支持的图片类型：{content_type}，只收 {sorted(_ALLOWED_CONTENT_TYPES)}"
        raise ValueError(msg)

    # tz-aware 再转本地：对象名里用本地日期（凌晨传的照片不该被算到前一天）
    day = day or datetime.now(tz=UTC).astimezone()
    return f"photos/{day:%Y%m%d}/{uuid.uuid4().hex}{suffix}"


def _check_content(data: bytes, content_type: str) -> None:
    if not data:
        msg = "照片内容为空"
        raise ValueError(msg)
    if len(data) > _MAX_BYTES:
        msg = f"照片 {len(data) / 1024 / 1024:.1f}MB，超过上限 {_MAX_BYTES // 1024 / 1024}MB"
        raise ValueError(msg)
    if content_type not in _ALLOWED_CONTENT_TYPES:
        msg = f"不支持的图片类型：{content_type}，只收 {sorted(_ALLOWED_CONTENT_TYPES)}"
        raise ValueError(msg)


def upload_photo(data: bytes, content_type: str) -> str:
    """把照片字节写进桶，返回 object key（存进 diary_photos.photo_url 的就是它）。

    参数：
        data          图片字节
        content_type  必须是 image/jpeg | image/png | image/webp
    """
    _check_content(data, content_type)
    ensure_bucket()

    client = get_client()
    object_key = build_object_key(content_type)

    # 千万别把 "content-type" 塞进 metadata：实测 minio 7.2.7 里它会和签名的
    # Content-Type 头打架，put_object 直接报 SignatureDoesNotMatch（桶和密钥都对）。
    client.put_object(
        bucket_name=_BUCKET,
        object_name=object_key,
        data=io.BytesIO(data),
        length=len(data),
        content_type=content_type,
    )
    logger.info(
        "照片已上传：%s（%.1fKB，%s）",
        object_key,
        len(data) / 1024,
        content_type,
    )
    return object_key


def upload_photo_file(path: str | Path) -> str:
    """从本地文件上传（读字节后走 upload_photo，类型按后缀推断）。"""
    file_path = Path(path)
    if not file_path.exists():
        msg = f"文件不存在：{file_path}"
        raise FileNotFoundError(msg)

    content_type = _SUFFIX_TO_TYPE.get(file_path.suffix.lower())
    if content_type is None:
        msg = f"不支持的文件后缀：{file_path.suffix}，只收 .jpg/.jpeg/.png/.webp"
        raise ValueError(msg)

    return upload_photo(file_path.read_bytes(), content_type)


def upload_photos(items: Sequence[tuple[bytes, str]]) -> list[str]:
    """一次传多张（日记一条带好几张照片的情况），返回 key 列表。"""
    return [upload_photo(data, content_type) for data, content_type in items]


# ══════════════════════════════════════════════════════════════════
# 取图：后端转发 / 预签名 URL
# ══════════════════════════════════════════════════════════════════


def get_object_bytes(object_key: str) -> tuple[bytes, str]:
    """把对象内容整块读出来，返回（字节, 内容类型）。

    为什么需要它：预签名 URL 的主机名来自 MINIO_PUBLIC_ENDPOINT。页面一旦走
    HTTPS（隧道、域名、反代），那个 http:// 的图片链接会被浏览器当成混合内容拦掉，
    表现为"照片全裂"。由后端把图转发出去，浏览器只认页面自己这一个域名，
    http / https 都成立，也不用把 MinIO 的端口暴露给公网。
    """
    if not object_key:
        msg = "object_key 不能为空"
        raise ValueError(msg)

    client = get_client()
    try:
        resp = client.get_object(_BUCKET, object_key)
    except S3Error as exc:
        msg = f"对象不存在或无法访问：{object_key}（{exc.code}）"
        raise ValueError(msg) from exc

    try:
        data = resp.read()
        content_type = resp.headers.get("Content-Type") or "application/octet-stream"
    finally:
        resp.close()
        resp.release_conn()
    return data, content_type


def presigned_get_url(object_key: str, *, expires: int = _DEFAULT_EXPIRES) -> str:
    """给一个 object key，签一个有时效的访问链接。

    这是私有桶唯一的看图方式。链接里的签名由密钥算出，改任何参数都会失效。
    """
    if not object_key:
        msg = "object_key 不能为空"
        raise ValueError(msg)
    if not _MIN_EXPIRES <= expires <= _MAX_EXPIRES:
        msg = f"expires 需在 {_MIN_EXPIRES}~{_MAX_EXPIRES} 秒之间，收到 {expires}"
        raise ValueError(msg)

    client = get_public_client()
    url = client.presigned_get_object(
        bucket_name=_BUCKET,
        object_name=object_key,
        expires=timedelta(seconds=expires),
    )
    logger.info("已签发预签名 URL：%s（%d 秒有效）", object_key, expires)
    return str(url)


# ══════════════════════════════════════════════════════════════════
# 查询 / 删除
# ══════════════════════════════════════════════════════════════════


def exists(object_key: str) -> bool:
    """对象在不在。"""
    client = get_client()
    try:
        client.stat_object(_BUCKET, object_key)
        return True
    except S3Error as exc:
        if exc.code in {"NoSuchKey", "NoSuchObject", "NoSuchBucket"}:
            return False
        raise


def stat_object(object_key: str) -> dict[str, Any]:
    """查大小和类型（排查"传上去了但页面打不开"时用）。"""
    client = get_client()
    try:
        stat = client.stat_object(_BUCKET, object_key)
    except S3Error as exc:
        msg = f"对象不存在或无法访问：{object_key}（{exc.code}）"
        raise ValueError(msg) from exc

    return {
        "size": stat.size,
        "content_type": stat.content_type,
        "last_modified": stat.last_modified,
    }


def delete_object(object_key: str) -> bool:
    """删一张照片（只删 MinIO 这一个文件，MySQL / Milvus 由上层编排）。

    不做"删前先查存在"这一步：S3 的 DELETE 本身是**幂等**的，对象不存在也返回
    成功，多查一次只是多一次 HTTP 请求，还带"查完到删之间被别人删掉"的竞态。
    返回 True 表示删除请求成功（对象已不在），False 只在 object_key 为空时出现。

    注意：删日记时要**同时**删 MySQL 行和这里这个文件，
    少删一个就留下孤儿数据 —— 但那个编排属于 api 层，不归这里管。
    """
    if not object_key:
        return False

    client = get_client()
    client.remove_object(_BUCKET, object_key)
    logger.info("照片已删除：%s", object_key)
    return True


def list_object_keys(prefix: str = "photos/") -> list[str]:
    """列出桶内对象名（自检用；线上不做全量遍历）。"""
    client = get_client()
    ensure_bucket()
    return [obj.object_name for obj in client.list_objects(_BUCKET, prefix=prefix, recursive=True)]


# ══════════════════════════════════════════════════════════════════
# 异步包装
# ══════════════════════════════════════════════════════════════════
# minio SDK 是同步的（urllib3），直接在 async 函数里调会堵住整个事件循环。
# 一律丢到线程池：asyncio.to_thread。


async def aupload_photo(data: bytes, content_type: str) -> str:
    """upload_photo 的异步版。"""
    return await asyncio.to_thread(upload_photo, data, content_type)


async def aget_object_bytes(object_key: str) -> tuple[bytes, str]:
    """get_object_bytes 的异步版。"""
    return await asyncio.to_thread(get_object_bytes, object_key)


async def adelete_object(object_key: str) -> bool:
    """delete_object 的异步版。"""
    return await asyncio.to_thread(delete_object, object_key)


# ══════════════════════════════════════════════════════════════════
# 自检
# ══════════════════════════════════════════════════════════════════

_SELFCHECK_SIZE = 64  # 64×64 足够验证链路，不占桶


def _make_selfcheck_image() -> bytes:
    """现造一张 64×64 的渐变 JPEG（Pillow 已装，不依赖外部素材）。"""
    from PIL import Image

    image = Image.new("RGB", (_SELFCHECK_SIZE, _SELFCHECK_SIZE))
    pixels = image.load()
    if pixels is None:  # pragma: no cover - 理论上不会发生
        msg = "创建自检图片失败"
        raise RuntimeError(msg)
    for x in range(_SELFCHECK_SIZE):
        for y in range(_SELFCHECK_SIZE):
            pixels[x, y] = (x * 4 % 256, y * 4 % 256, (x + y) * 2 % 256)

    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=85)
    return buffer.getvalue()


def _http_get_no_proxy(url: str) -> tuple[int, str]:
    """不带系统代理地 GET 一次，返回 (状态码, content-type)。"""
    import urllib.request

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(url, timeout=10) as response:
        return response.status, response.headers.get("Content-Type", "")


def _selfcheck() -> None:
    """真跑一遍：建桶 → 上传 → 签链接 → 真去 HTTP 取 → 删。

        D:\\toolcode\\anaconda3\\envs\\langgraph311\\python.exe -m app.infrastructure.storage.minio
    """
    print("=" * 60)
    print("minio.py 自检")
    print("=" * 60)

    print(f"\n[1/6] 桶检查：{_BUCKET}")
    ensure_bucket()
    print(f"      现有对象数：{len(list_object_keys())}")

    print("\n[2/6] 造一张 64×64 的 JPEG 并上传……")
    data = _make_selfcheck_image()
    key = upload_photo(data, "image/jpeg")
    print(f"      object key = {key}")
    print(f"      大小 {len(data)} 字节")

    print("\n[3/6] 查对象状态：")
    stat = stat_object(key)
    print(f"      size={stat['size']}  type={stat['content_type']}")

    print("\n[4/6] 签发预签名 URL（1 小时有效）：")
    url = presigned_get_url(key)
    print(f"      {url[:120]}…")

    print("\n[5/6] 不带代理、真去 HTTP 取一次：")
    status, ctype = _http_get_no_proxy(url)
    print(f"      HTTP {status}, Content-Type = {ctype}")
    if status == 200 and ctype.startswith("image/"):
        print("      链接可用，私有桶的预签名路径打通")
    else:
        print("      !! 链接不可用，检查 MINIO_PUBLIC_ENDPOINT")

    print("\n[6/6] 删除并确认：")
    deleted = delete_object(key)
    print(f"      delete_object -> {deleted}, 仍然存在？ {exists(key)}")
    # 再删一次：S3 的 DELETE 幂等，对象已经没了也返回成功 —— 这是删掉"删前检查"后的行为
    print(f"      再删一次 -> {delete_object(key)}（幂等，不存在也算成功）")
    print(f"      剩余对象数：{len(list_object_keys())}")

    print("\n自检结束。桶保留（空桶），下次直接复用。")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    _selfcheck()
