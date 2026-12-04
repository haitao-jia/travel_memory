"""app/api/v1/endpoints/uploads.py —— 日记配图：上传一张、按 key 取图

== 图片为什么不进浏览器本地 ==

日记条目存在数据库里（一条文字 + 一串 key，几十字节），
但照片不能也塞进去：localStorage 一共 5~10MB，两三张原图就填满，而且没有压缩能力。

所以照片走对象存储（MinIO 私有桶 travel-photos），条目里只留 key。

== key 与地址的分工 ==

key（形如 photos/20261122/<uuid>.jpg）是永久的门牌号，存进库里；
地址由后端同域转发（/api/v1/uploads/file?key=…），不签名、不过期，
前端拿到 key 自己拼这个地址就行。
"""

from __future__ import annotations

import logging
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, File, Query, Response, UploadFile

from app.api.deps import CurrentUser
from app.api.v1.schemas import PhotoOut
from app.core.exceptions import InvalidInputError, ResourceNotFoundError
from app.infrastructure.storage import minio as photo_store

logger = logging.getLogger(__name__)

router = APIRouter()

# 与 storage/minio.py 里的 _MAX_BYTES 对齐：这里先挡一道，用户能立刻看到人话报错
_MAX_BYTES = 10 * 1024 * 1024
_ALLOWED = {"image/jpeg", "image/png", "image/webp"}

# 只认这个前缀：防止拿 key 去签桶里别的东西（比如以后别的业务对象）
_KEY_PREFIX = "photos/"


def photo_serve_url(key: str) -> str:
    """交给浏览器的图片地址：走后端转发，跟页面同一个域名。

    不再返回 MinIO 的预签名链接。原因只有一条：预签名 URL 的主机名是
    MINIO_PUBLIC_ENDPOINT，页面一旦跑在 HTTPS 上（隧道 / 域名 / 反代），
    那个 http:// 链接会被浏览器按混合内容拦掉，照片全裂。转发就没这个问题，
    MinIO 的 9000 端口也不用对公网开放。
    """
    return "/api/v1/uploads/file?key=" + quote(key, safe="")


def _check(data: bytes, content_type: str) -> None:
    if content_type not in _ALLOWED:
        raise InvalidInputError(
            f"只收 JPG / PNG / WebP，收到 {content_type or '未知类型'}",
            context={"content_type": content_type},
        )
    if not data:
        raise InvalidInputError("图片是空的（0 字节）")
    if len(data) > _MAX_BYTES:
        raise InvalidInputError(
            f"图片 {len(data) / 1024 / 1024:.1f}MB，超过 {_MAX_BYTES // 1024 / 1024}MB 上限",
            context={"size": len(data)},
        )


@router.post("/photo", response_model=PhotoOut, summary="上传一张日记配图")
async def upload_photo(_user: CurrentUser, file: Annotated[UploadFile, File()]) -> PhotoOut:
    """收一张图 → 存进私有桶 → 返回 key 和同域看图地址。

    要先登录：没登录的人不许往桶里塞任何东西（否则谁都能把盘和桶当免费图床）。
    前端存进条目/档案的只有 key；url 是给"上传完立刻预览"用的。
    """
    content_type = (file.content_type or "").split(";")[0].strip().lower()
    data = await file.read()
    _check(data, content_type)

    try:
        key = await photo_store.aupload_photo(data, content_type)
    except RuntimeError as exc:
        # MinIO 没起 / endpoint 写错，storage 层会抛出带指引的 RuntimeError
        raise InvalidInputError(
            f"照片存储不可用：{exc}",
            context={"endpoint": "minio"},
        ) from exc
    except ValueError as exc:
        raise InvalidInputError(str(exc), context={"content_type": content_type}) from exc

    url = photo_serve_url(key)
    logger.info("日记配图已上传：%s（%.1fKB）", key, len(data) / 1024)
    return PhotoOut(key=key, url=url)


@router.get("/file", summary="按 key 取图（后端转发，不跳 MinIO）")
async def photo_file(
    _user: CurrentUser,
    key: str = Query(
        min_length=1,
        max_length=200,
        description="上传时返回的 key，形如 photos/20261122/<uuid>.jpg",
    ),
) -> Response:
    """<img> 直接打这个地址，由后端去私有桶里读原图再吐回来。

    要登录：否则知道 key 的人不登录也能看别人照片。
    """
    if not key.startswith(_KEY_PREFIX):
        raise InvalidInputError("key 不合法：只认 photos/ 开头的对象名", context={"key": key})

    try:
        data, content_type = await photo_store.aget_object_bytes(key)
    except ValueError as exc:
        raise ResourceNotFoundError(str(exc), context={"key": key}) from exc

    return Response(
        content=data,
        media_type=content_type,
        # 私有内容：只允许这个浏览器缓存一天，别让中间代理存
        headers={"Cache-Control": "private, max-age=86400"},
    )
