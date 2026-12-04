"""旅行日记（游迹）接口（/api/v1/diary）。

== 这一组端点做什么 ==

一条"游迹" = 一条动态：配文 + 若干照片，写进数据库的 diary_entries
（照片挂在 diary_photos 下），不是浏览器 localStorage 里的草稿。

    POST   /api/v1/diary/{trip_id}/entries     写一条
    GET    /api/v1/diary/{trip_id}/entries     列出一趟旅行的全部（时间正序）
    GET    /api/v1/diary/entries/{entry_id}    读一条
    PATCH  /api/v1/diary/entries/{entry_id}    改一条（局部更新，照片整组替换）
    DELETE /api/v1/diary/entries/{entry_id}    删一条（连照片对象一起删）

== 三个约定 ==

① 照片只收 key
   uploads 接口返回的 key（photos/YYYYMMDD/<uuid>.jpg）是永久门牌号，
   预签名 URL 会过期，存进库就是死链。所以入库的是 key，看的时候现签。

② 删除是真删
   DELETE 先删 diary_entries 那一行（diary_photos 由外键 CASCADE 跟着走），
   再把这条游迹引用的照片对象从 MinIO 里删掉 —— 不留"库里没记录、桶里还躺着"的孤儿。
   对象删除失败不回滚行删除（行没了才是用户看到的"删掉了"），只记 warning。

③ 一行的位置信息三件套
   location_city（城市）、location_name（具体地点名）、location_lat/lng（GCJ-02 坐标）。

== 刻意不做的（已确定不扩展）==

AI 情感分析、游记生成、情绪曲线、导出——这些都要在表上再算一层聚合，
且与"游迹"的定位不符，2026-11-23 起不再添加。
"""

import logging

from fastapi import APIRouter, Query, status
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from app.api.deps import CurrentUser, DbSession
from app.api.v1.endpoints.maps import city_center
from app.api.v1.schemas import (
    DiaryEntryIn,
    DiaryEntryOut,
    DiaryEntryUpdateIn,
    DiaryFeedOut,
    DiaryListOut,
    DiaryPhotoOut,
)
from app.core.exceptions import InvalidInputError, ResourceNotFoundError
from app.infrastructure.database.repositories import diary as diary_repo
from app.infrastructure.database.repositories import trip as trip_repo
from app.infrastructure.storage.minio import adelete_object

logger = logging.getLogger(__name__)

router = APIRouter()

# 照片 key 必须落在我们自己的前缀下，防止有人往库里塞任意 URL
_PHOTO_PREFIX = "photos/"


class DiaryDeleteOut(BaseModel):
    """删掉一条之后回执。"""

    entry_id: int
    deleted: bool
    photos_deleted: int


async def _fill_city_coords(payload: dict) -> None:
    """城市填了、坐标没给，就按城市名查一次中心点，跟着这条游迹一起存下来。

    存在日记行自己的 location_lat/lng 上（GCJ-02，和瓦片同一套基准），
    档案页的地图与轨迹读到就直接用，不用再维护一份"城市坐标表"。
    查不到就照原样保存 —— 坐标只是锦上添花，不能因为高德抽风就写不进游迹。
    """
    city = str(payload.get("location_city") or "").strip()
    if not city or payload.get("location_lat") is not None or payload.get("location_lng") is not None:
        return
    point = await run_in_threadpool(city_center, city)
    if point is None:
        logger.info("游迹城市 %s 查不到坐标，按原样保存", city)
        return
    payload["location_lat"], payload["location_lng"] = point
    logger.info("游迹城市 %s 没有坐标，补上城市中心 (%.4f, %.4f)", city, point[0], point[1])


def _to_out(d: dict) -> DiaryEntryOut:
    """仓库字典 → 响应模型。顺带把照片的 photo_url 改叫 key（对前端更直白）。"""
    return DiaryEntryOut(
        id=d["id"],
        trip_id=d["trip_id"],
        entry_type=d["entry_type"],
        timestamp=d["timestamp"],
        content_text=d["content_text"],
        mood_score=d["mood_score"],
        tags=list(d.get("tags") or []),
        location_city=d.get("location_city", ""),
        location_name=d.get("location_name", ""),
        location_lat=d.get("location_lat"),
        location_lng=d.get("location_lng"),
        photos=[
            DiaryPhotoOut(
                key=p["photo_url"],
                description=p.get("description", ""),
                aesthetics_score=p.get("aesthetics_score"),
            )
            for p in d.get("photos") or []
        ],
    )


@router.post(
    "/entries",
    response_model=DiaryEntryOut,
    status_code=status.HTTP_201_CREATED,
    summary="写一条不挂行程的游迹（历史记录）",
)
async def create_free_entry(
    body: DiaryEntryIn, db: DbSession, user: CurrentUser
) -> DiaryEntryOut:
    """不绑定任何行程的游迹：补记以前的旅行，或跟行程无关的随手记。

    落库时 trip_id 为空，但仍然进当前用户的档案页游迹流，按日期倒序、能按城市筛选。
    校验和挂行程那条完全一样，只是不需要 trip 存在。
    """
    if not body.content_text.strip() and not body.photos:
        raise InvalidInputError("一条游迹至少要有一项内容：正文 / 照片")

    bad_keys = [p.key for p in body.photos if not p.key.startswith(_PHOTO_PREFIX)]
    if bad_keys:
        raise InvalidInputError(
            "照片 key 必须以 photos/ 开头（用上传接口返回的 key）",
            context={"bad_keys": bad_keys},
        )

    try:
        payload = {
            # 这条游迹记在当前用户名下
            "user_id": user["id"],
            "trip_id": None,
            "timestamp": body.timestamp,
            "content_text": body.content_text,
            "mood_score": body.mood_score,
            "location_city": body.location_city,
            "location_name": body.location_name,
            "location_lat": body.location_lat,
            "location_lng": body.location_lng,
            "photos": [{"photo_url": p.key} for p in body.photos],
        }
        await _fill_city_coords(payload)
        row = await diary_repo.create_entry(db, payload)
    except ValueError as exc:
        raise InvalidInputError(str(exc)) from exc

    logger.info("写入历史游迹（不挂行程）entry=%s 照片=%s 张", row["id"], len(row["photos"]))
    return _to_out(row)


@router.post(
    "/{trip_id}/entries",
    response_model=DiaryEntryOut,
    status_code=status.HTTP_201_CREATED,
    summary="写一条游迹",
)
async def create_entry(
    trip_id: int, body: DiaryEntryIn, db: DbSession, user: CurrentUser
) -> DiaryEntryOut:
    """把一条游迹写进数据库。

    配文与照片可以任意组合，但不能两样都没有（否则就是一条空动态）。
    """
    trip = await trip_repo.get_trip(db, trip_id, user["id"])
    if trip is None:
        raise ResourceNotFoundError(f"行程 {trip_id} 不存在", context={"trip_id": trip_id})

    if not body.content_text.strip() and not body.photos:
        raise InvalidInputError("一条游迹至少要有一项内容：正文 / 照片")

    bad_keys = [p.key for p in body.photos if not p.key.startswith(_PHOTO_PREFIX)]
    if bad_keys:
        raise InvalidInputError(
            "照片 key 必须以 photos/ 开头（用上传接口返回的 key）",
            context={"bad_keys": bad_keys},
        )

    try:
        payload = {
            # 挂行程的游迹也记在用户身上：行程是谁的，这条就是谁的（上面已经校验过）
            "user_id": user["id"],
            "trip_id": trip_id,
            "timestamp": body.timestamp,
            "content_text": body.content_text,
            "mood_score": body.mood_score,
            "location_city": body.location_city,
            "location_name": body.location_name,
            "location_lat": body.location_lat,
            "location_lng": body.location_lng,
            "photos": [{"photo_url": p.key} for p in body.photos],
        }
        await _fill_city_coords(payload)
        row = await diary_repo.create_entry(db, payload)
    except ValueError as exc:
        # 时间格式不对、心情分越界、照片缺 key 这类，都归到"你给的参数有问题"
        raise InvalidInputError(str(exc)) from exc

    logger.info("写入游迹 trip=%s entry=%s 照片=%s 张", trip_id, row["id"], len(row["photos"]))
    return _to_out(row)


@router.get("/{trip_id}/entries", response_model=DiaryListOut, summary="列出一趟旅行的游迹")
async def list_entries(
    trip_id: int,
    db: DbSession,
    user: CurrentUser,
    limit: int = Query(default=100, ge=1, le=200, description="最多取几条"),
    offset: int = Query(default=0, ge=0, description="跳过前几条"),
) -> DiaryListOut:
    """按事情发生的时间从早到晚返回。前端要"最新在最上面"自己反转。

    别人的行程直接 404（和读行程一个口径），而不是"空列表"：
    空列表会让人以为这趟行程还没记过东西，实际是"这趟根本不是你的"。
    """
    trip = await trip_repo.get_trip(db, trip_id, user["id"])
    if trip is None:
        raise ResourceNotFoundError(f"行程 {trip_id} 不存在", context={"trip_id": trip_id})

    rows = await diary_repo.list_entries(
        db, trip_id, user["id"], limit=limit, offset=offset
    )
    return DiaryListOut(trip_id=trip_id, total=len(rows), entries=[_to_out(r) for r in rows])


@router.get("/entries", response_model=DiaryFeedOut, summary="游迹流（档案页一次拿全量）")
async def list_feed(
    db: DbSession,
    user: CurrentUser,
    limit: int = Query(default=4, ge=1, le=300, description="最多取几条（档案页一次拿全量，所以放到 300）"),
) -> DiaryFeedOut:
    """当前用户的跨行程游迹，最新在最前。

    档案页和城市档案页都一次拿全量、在浏览器里做统计/过滤，
    所以这里只留 limit，不提供按行程/城市筛选和翻页。
    """
    rows = await diary_repo.list_all_entries(db, user["id"], limit=limit)
    return DiaryFeedOut(entries=[_to_out(r) for r in rows])


@router.get("/entries/{entry_id}", response_model=DiaryEntryOut, summary="读一条游迹")
async def get_entry(entry_id: int, db: DbSession, user: CurrentUser) -> DiaryEntryOut:
    """按主键读一条。前端查看页用它。别人的游迹同样是 404。"""
    row = await diary_repo.get_entry(db, entry_id, user["id"])
    if row is None:
        raise ResourceNotFoundError(
            f"游迹 {entry_id} 不存在（可能已经被删了）", context={"entry_id": entry_id}
        )
    return _to_out(row)


@router.patch(
    "/entries/{entry_id}",
    response_model=DiaryEntryOut,
    summary="改一条游迹（配文 / 心情 / 位置 / 照片）",
)
async def update_entry(
    entry_id: int, body: DiaryEntryUpdateIn, db: DbSession, user: CurrentUser
) -> DiaryEntryOut:
    """局部更新：只传要改的字段，没传的保持原样。

    照片传了就整组替换（空数组 = 全删）。被换掉的旧照片对象顺手从 MinIO 删掉，
    不留"库里没记录、桶里还躺着"的孤儿；删对象失败不影响这次更新。
    """
    row = await diary_repo.get_entry(db, entry_id, user["id"])
    if row is None:
        raise ResourceNotFoundError(
            f"游迹 {entry_id} 不存在（可能已经被删了）", context={"entry_id": entry_id}
        )

    data = body.model_dump(exclude_unset=True)

    if "photos" in data and data["photos"] is not None:
        bad_keys = [p["key"] for p in data["photos"] if not p["key"].startswith(_PHOTO_PREFIX)]
        if bad_keys:
            raise InvalidInputError(
                "照片 key 必须以 photos/ 开头（用上传接口返回的 key）",
                context={"bad_keys": bad_keys},
            )
        data["photos"] = [{"photo_url": p["key"]} for p in data["photos"]]

    # 改了城市却只给了城市名：按城市补一个中心点，别把旧城市的坐标留在上面
    if "location_city" in data:
        await _fill_city_coords(data)

    try:
        updated = await diary_repo.update_entry(db, entry_id, user["id"], data)
    except ValueError as exc:
        raise InvalidInputError(str(exc)) from exc
    if updated is None:
        raise ResourceNotFoundError(f"游迹 {entry_id} 不存在", context={"entry_id": entry_id})

    # 旧照片里这次没再用到的，对象一并删掉
    old_keys = {p.get("photo_url") or "" for p in row.get("photos") or []}
    new_keys = {p.get("photo_url") or "" for p in updated.get("photos") or []}
    for key in old_keys - new_keys:
        if not key.startswith(_PHOTO_PREFIX):
            continue
        try:
            await adelete_object(key)
        except Exception:  # 删对象失败不该让"改记录"回滚
            logger.warning("游迹 %s 的旧照片对象没删掉：%s", entry_id, key, exc_info=True)

    logger.info("更新游迹 entry=%s 改了 %s 项", entry_id, len(data))
    return _to_out(updated)


@router.delete("/entries/{entry_id}", response_model=DiaryDeleteOut, summary="删一条游迹")
async def delete_entry(
    entry_id: int, db: DbSession, user: CurrentUser
) -> DiaryDeleteOut:
    """真删：数据库那一行 + 它引用的照片对象。

    顺序说明：先读一遍拿到照片 key，再删行，最后删对象。
    行删除失败会抛异常、事务回滚，此时还没有动桶里的东西，不会出现
    "照片没了但记录还在"这种最难解释的状态。
    """
    row = await diary_repo.get_entry(db, entry_id, user["id"])
    if row is None:
        raise ResourceNotFoundError(
            f"游迹 {entry_id} 不存在（可能已经被删了）", context={"entry_id": entry_id}
        )

    ok = await diary_repo.delete_entry(db, entry_id, user["id"])
    if not ok:
        raise ResourceNotFoundError(f"游迹 {entry_id} 删除失败", context={"entry_id": entry_id})

    # 照片对象：只删自己前缀下的 key。删不掉不算失败 —— 记录已经没了，
    # 剩下的孤儿对象顶多占点存储，不影响任何数据正确性。
    photos_deleted = 0
    for p in row.get("photos") or []:
        key = p.get("photo_url") or ""
        if not key.startswith(_PHOTO_PREFIX):
            continue
        try:
            await adelete_object(key)
            photos_deleted += 1
        except Exception:  # 删对象失败不该让"删记录"回滚
            logger.warning("游迹 %s 的照片对象没删掉：%s", entry_id, key, exc_info=True)

    logger.info("删除游迹 entry=%s，照片对象 %s 张", entry_id, photos_deleted)
    return DiaryDeleteOut(entry_id=entry_id, deleted=True, photos_deleted=photos_deleted)
