"""app/infrastructure/database/repositories/diary.py —— 日记两张表的仓库层

== 这一层干什么 ==

管两张表：
    diary_entries  一条日记的主表（配文、心情、时间、位置；照片挂它下面）
    diary_photos   这条日记的照片专有字段（一条日记可挂多张）

业务单位是**"一条日记"** —— 用产品语言说，就是**发一条朋友圈**：
    一条配文（可以没有）
    + 若干张照片（可以没有）

这两个东西是**同时共存**的，不是"二选一"。
entry_type 只是"这条动态以谁为主"的展示标签，决定卡片长什么样，
不限制这条能装哪些素材。

所以只提供"整条写入 / 整条读出 / 删除"这类方法，
不给照片单独开增删改 —— 理由和 day_plan.py 里不给 spot 单独开方法一样：
一张表只有一个写入入口，才不会有"两边同时改、互相打架"的可能。

它同样：只存取、不判断业务、不 commit、session 作为第一个参数。

== 三个容易踩的点 ==

【点 1】两张表怎么一次写不半截？

    一条日记其实是"1 行 entry + N 行 photo"。
    做法：把它们全挂在同一条 entry 的关系上，一次 flush：

        entry = DiaryEntry(..., photos=[DiaryPhoto(...), ...])
        session.add(entry)
        await session.flush()

    ORM 知道"照片的 entry_id 依赖日记的主键"，会自动先 INSERT diary_entries、
    再用刚生成的 id INSERT diary_photos，
    全部发生在**同一个事务**里，且本文件不 commit。

    半截风险来自哪：如果先手动插 entry、再另起一个事务插照片，
    中间崩了就会留下"一条日记没有任何照片"的残缺数据。
    挂关系 + 一次 flush + 不 commit，从结构上排除了这种状态。

【点 2】日记只挂"哪趟旅行"，不挂"第几天"

    diary_entries 的父表只有 trip_id。早先这里有过 day_plan_id（指向具体某一天），
    后来去掉了：日程是会被整份覆盖的（day_plan.py 的 save_days 先删后插，
    改一次行程 day_plans 就换一批主键），日记跟着它走，迟早指向一行不存在的日程。
    日记是用户的真实记录，不该和"行程怎么排"绑在一起 —— 只记"这趟旅行、什么时候、
    在哪"就够了，哪天去的由 timestamp 自己说明。

【点 3】entry_type 不落库，读出时现算

    类型（photo / note）表示"这条动态以谁为主"，它完全由
    photos 是否为空推导出来 —— 存进数据库就是一份冗余，
    一旦和真实内容不一致（标 note 却挂着 9 张照片），查询和展示就会错。

    所以 models.py 里没有这一列，本文件在 _entry_to_dict 里当场算：
        有照片            → photo
        没照片（只有配文） → note
    对外返回的字典里照样有 entry_type 键，接口契约不变。

    为什么"现算"一定算得出来：create_entry 强制"配文 / 照片至少要有一样"，
    不存在空动态，所以两种情况被完全覆盖。
    "只看照片"这类筛选改用 EXISTS (diary_photos)，diary_photos.entry_id 上有索引。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, cast

from sqlalchemy import delete, select
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import noload, selectinload

from app.infrastructure.database.models import DiaryEntry, DiaryPhoto

# ══════════════════════════════════════════════════════════════════
# 查询选项：只取本表 + "自己的子表"，不要父表
# ══════════════════════════════════════════════════════════════════
# models.py 里 DiaryEntry.trip 是 lazy="joined"（子找父自动 JOIN），
# 而 photos 是 lazy="selectin"。本文件的字典里不需要父表内容
# （调用方要 trip 信息时自己会带 trip_id），所以把父表通道关掉；
# 照片则显式要，并用 .noload(...) 掐掉它"回头找 entry"的那一跳。
_ENTRY_ONLY = [
    noload(DiaryEntry.trip),
    selectinload(DiaryEntry.photos).noload(DiaryPhoto.entry),
]

# entry_type 的合法取值 —— 只出现在"返回给上层的字典"里，表里没有这一列。
# 常量放在这里是为了让 _infer_entry_type 的结果有唯一出处，别处引用它。
# ══════════════════════════════════════════════════════════════════
# 内部工具
# ══════════════════════════════════════════════════════════════════
def _as_datetime(value: Any) -> datetime:
    """字符串 / datetime 都接受。

    支持 "2026-05-01T10:30:00"（标准的）和 "2026-05-01 10:30:00"（数据库风格），
    fromisoformat 两种都能吃；只给日期时得到当天 0 点。
    """
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value))


def _check_range(name: str, value: float | None, low: float, high: float) -> None:
    """检查数值是否落在允许区间内，允许 None（表示"还没评分"）。

    为什么要在这里提前检查：数据库里这两个分数都有 CHECK 约束，
    但 MySQL 违反 CHECK 时抛的是 (3819, "Check constraint 'xxx' is violated.")，
    既不能一眼看出是哪条数据、也不告诉你合法范围。提前检查给的是人话。
    """
    if value is None:
        return
    if not (low <= float(value) <= high):
        raise ValueError(f"{name}={value} 超出允许范围 {low}–{high}")


def _infer_entry_type(photos: list[DiaryPhoto]) -> str:
    """按内容推导"这条动态以谁为主"。规则见文件头【点 3】。

    读的时候才调用（写的时候库里不存这个值，所以不可能和内容打架）。
    """
    if photos:
        return "photo"
    return "note"


def _photo_to_dict(photo: DiaryPhoto) -> dict[str, Any]:
    return {
        "photo_url": photo.photo_url,
        "description": photo.description,
        # Decimal → float，和本文件其他金额/分数处理一致（能直接 json.dumps）
        "aesthetics_score": (
            float(photo.aesthetics_score) if photo.aesthetics_score is not None else None
        ),
    }


def _entry_to_dict(entry: DiaryEntry) -> dict[str, Any]:
    """一条日记 → 字典。

    前面 10 个键和 core/types.py 的 DiaryEntryDict 完全对齐；
    额外多一个 photos（子表内容），
    因为"一条日记"必须带着它的照片才算完整，缺了就没法展示。
    这个键的类型在 types.py 里没有定义（那份形状只描述主表），
    在这里以注释形式约定：list[dict]，键见 _photo_to_dict。

    entry_type 不在表里，是这里**现算**的（见文件头【点 3】）：
    既然 photos 已经读出来了，算它不花任何额外查询。
    """
    photos = [_photo_to_dict(p) for p in entry.photos]
    return {
        "id": entry.id,
        # 归属：接口层用它确认"这条是不是当前用户的"
        "user_id": entry.user_id,
        "trip_id": entry.trip_id,
        # 现算的展示标签：photo / note
        "entry_type": _infer_entry_type(entry.photos),
        # datetime → "2026-05-01T10:30:00"，时间线按它排
        "timestamp": entry.timestamp.isoformat() if entry.timestamp else "",
        "content_text": entry.content_text,
        "mood_score": entry.mood_score,
        "tags": list(entry.tags or []),
        "location_city": entry.location_city,
        "location_name": entry.location_name,
        "location_lat": entry.location_lat,
        "location_lng": entry.location_lng,
        "photos": photos,
    }


# ══════════════════════════════════════════════════════════════════
# 1. 写入一条日记（含照片）
# ══════════════════════════════════════════════════════════════════
async def create_entry(session: AsyncSession, data: dict[str, Any]) -> dict[str, Any]:
    """写入一条日记（一次"发动态"）。一次调用 = 一条配文 + 它的全部照片。

    data 里认识的键：
        user_id           必填：这条是谁写的（历史游迹没有 trip 可问，只能靠自己记）
        trip_id           可选：挂着哪趟行程，None = 历史游迹
        timestamp         必填，"2026-05-01T10:30:00" 或 datetime
        content_text      用户自己写的配文，默认 ""
                          （注意：和照片的 description 不是一回事，
                            description 是 AI 看图后写的一句话，用来做图片检索）
        mood_score        可选，1–5（这条动态的心情）
        tags              可选，字符串列表
        location_city     可选，默认 ""
        location_lat / location_lng  可选，None = 没定位
        photos            可选，[{"photo_url":..., "description":..., "aesthetics_score":...}]

    配文 / 照片可以任意组合，但至少要有一样（不写空动态）。
    返回：整条日记的字典（含 photos）；其中的 entry_type 是现算的展示标签，
         不来自任何一列。
    注意：不 commit。请求结束时由 get_session 统一提交。
    """
    if not data.get("timestamp"):
        raise ValueError("缺少 timestamp（事情发生的时间）")

    mood = data.get("mood_score")
    # CHECK 约束是 mood_score BETWEEN 1 AND 5
    _check_range("mood_score", mood, 1, 5)

    # 照片：每张都检查美感分（CHECK 约束是 0–10）
    photo_objs: list[DiaryPhoto] = []
    for p in data.get("photos") or []:
        if not p.get("photo_url"):
            raise ValueError("photos 里有一项缺少 photo_url")
        _check_range("aesthetics_score", p.get("aesthetics_score"), 0, 10)
        photo_objs.append(
            DiaryPhoto(
                photo_url=p["photo_url"],
                description=p.get("description", ""),
                aesthetics_score=p.get("aesthetics_score"),
            )
        )

    # 点 3：一条动态不能什么都没有 —— 配文 / 照片至少要有一样
    content_text = data.get("content_text", "")
    if not content_text.strip() and not photo_objs:
        raise ValueError("一条日记至少要有一项内容：配文 / 照片")

    # 点 3：这里只管内容，不管"类型" —— 库里没有 entry_type 列，
    # 类型是读出时按内容现算的。调用方即使传了 entry_type 也不看它。
    entry = DiaryEntry(
        user_id=data["user_id"],
        trip_id=data.get("trip_id"),
        timestamp=_as_datetime(data["timestamp"]),
        content_text=content_text,
        mood_score=mood,
        tags=list(data.get("tags") or []),
        location_city=data.get("location_city", ""),
        location_name=data.get("location_name", ""),
        location_lat=data.get("location_lat"),
        location_lng=data.get("location_lng"),
        # 决定 1：子表挂在关系上，ORM 自动先插主表再插子表
        photos=photo_objs,
    )
    session.add(entry)
    # flush 一次：把两张表的 INSERT 一起发出去（拿 id），事务仍然开着。
    await session.flush()
    return _entry_to_dict(entry)


# ══════════════════════════════════════════════════════════════════
# 2. 按 id 查一条
# ══════════════════════════════════════════════════════════════════
async def get_entry(
    session: AsyncSession, entry_id: int, user_id: int
) -> dict[str, Any] | None:
    """查一条属于 user_id 的日记（含照片）。查不到返回 None。

    user_id 写进 WHERE：别人的游迹在这里就查不出来，和"不存在"一个结果（都 None）。
    """
    stmt = (
        select(DiaryEntry)
        .where(DiaryEntry.id == entry_id, DiaryEntry.user_id == user_id)
        .options(*_ENTRY_ONLY)
    )
    entry = (await session.execute(stmt)).scalar()
    return _entry_to_dict(entry) if entry else None


# ══════════════════════════════════════════════════════════════════
# 3. 按 trip_id 列时间线
# ══════════════════════════════════════════════════════════════════
async def list_entries(
    session: AsyncSession, trip_id: int, user_id: int, limit: int = 100, offset: int = 0
) -> list[dict[str, Any]]:
    """列出这趟旅行的全部日记，按事情发生的时间**从早到晚**。

    为什么是升序（和 trip.py 的创建时间倒序相反）：
        日记的用途是"回看时间线"，横轴从左到右就是时间往后走，
        先发生的事必须排在前面。要"最新的在最上面"是接口层再反转的事。

    limit 夹在 1–200：一天可能几十条（一次传 9 张照片算一条），默认 100 够用。
    固定 SQL 条数：1 条 entries + 1 条 photos，和条数无关。

    user_id 一起过滤：调用前已经把"这趟行程是你的"校验过了，这里再写一遍属于
    "同一条 SELECT 里两条条件"，成本为零，且不依赖调用顺序。
    """
    limit = max(1, min(limit, 200))
    offset = max(0, offset)
    stmt = (
        select(DiaryEntry)
        .where(DiaryEntry.trip_id == trip_id, DiaryEntry.user_id == user_id)
        # timestamp 相同的按 id 兜底，保证每次查出来顺序一致
        .order_by(DiaryEntry.timestamp.asc(), DiaryEntry.id.asc())
        .limit(limit)
        .offset(offset)
        .options(*_ENTRY_ONLY)
    )
    rows = (await session.execute(stmt)).scalars().all()
    return [_entry_to_dict(r) for r in rows]


# ══════════════════════════════════════════════════════════════════
# 3.5 全部游迹（跨行程，按时间倒序）
# ══════════════════════════════════════════════════════════════════
async def list_all_entries(
    session: AsyncSession,
    user_id: int,
    *,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """user_id 这个人的游迹流，**最新在最前**。

    档案页和城市档案页都一次拿全量（limit 上限 300），统计和按城市过滤在浏览器里做。
    超过 300 条仍会被截断，那时该改成后端聚合摘要，而不是继续抬上限。
    """
    limit = max(1, min(limit, 300))
    stmt = (
        select(DiaryEntry)
        .where(DiaryEntry.user_id == user_id)
        .order_by(DiaryEntry.timestamp.desc(), DiaryEntry.id.desc())
        .limit(limit)
        .options(*_ENTRY_ONLY)
    )
    rows = (await session.execute(stmt)).scalars().all()
    return [_entry_to_dict(r) for r in rows]


async def photo_keys_of_trip(session: AsyncSession, trip_id: int) -> list[str]:
    """这趟行程下所有游迹的照片 key（不是签名链接）。

    删整版行程前先用它把对象清单捞出来：行由外键 CASCADE 删，
    但 MinIO 里的照片对象数据库管不到，得自己删，否则会留下
    "库里没记录、桶里还躺着"的孤儿。
    """
    stmt = (
        select(DiaryPhoto.photo_url)
        .join(DiaryEntry, DiaryPhoto.entry_id == DiaryEntry.id)
        .where(DiaryEntry.trip_id == trip_id)
    )
    return list((await session.execute(stmt)).scalars().all())


# ══════════════════════════════════════════════════════════════════
# 3.4 改一条（局部更新，含照片整组替换）
# ══════════════════════════════════════════════════════════════════
async def update_entry(
    session: AsyncSession, entry_id: int, user_id: int, data: dict[str, Any]
) -> dict[str, Any] | None:
    """改一条属于 user_id 的日记。data 里**只放要改的键**，没出现的保持原样。

    认识的键：timestamp / content_text / mood_score / tags /
              location_city / location_name / location_lat / location_lng / photos。
    photos 传了就整组替换（传 [] = 全删），由 cascade="all, delete-orphan"
    自动删掉旧的那几行，不需要在这里逐个删。
    trip_id 不在可改范围内：把一条游迹搬到另一趟行程，属于另一件事。

    返回改完的字典；那条不存在（或不是你的）返回 None。不 commit。
    """
    entry = (
        await session.execute(
            select(DiaryEntry)
            .where(DiaryEntry.id == entry_id, DiaryEntry.user_id == user_id)
            .options(*_ENTRY_ONLY)
        )
    ).scalar()
    if entry is None:
        return None

    if "timestamp" in data and data["timestamp"] is not None:
        entry.timestamp = _as_datetime(data["timestamp"])
    if "content_text" in data and data["content_text"] is not None:
        entry.content_text = data["content_text"]
    if "mood_score" in data:
        _check_range("mood_score", data["mood_score"], 1, 5)
        entry.mood_score = data["mood_score"]
    if "tags" in data and data["tags"] is not None:
        entry.tags = list(data["tags"])
    if "location_city" in data and data["location_city"] is not None:
        entry.location_city = data["location_city"]
    if "location_name" in data and data["location_name"] is not None:
        entry.location_name = data["location_name"]
    if "location_lat" in data:
        entry.location_lat = data["location_lat"]
    if "location_lng" in data:
        entry.location_lng = data["location_lng"]

    if "photos" in data and data["photos"] is not None:
        photo_objs: list[DiaryPhoto] = []
        for p in data["photos"]:
            if not p.get("photo_url"):
                raise ValueError("photos 里有一项缺少 photo_url")
            _check_range("aesthetics_score", p.get("aesthetics_score"), 0, 10)
            photo_objs.append(
                DiaryPhoto(
                    photo_url=p["photo_url"],
                    description=p.get("description", ""),
                    aesthetics_score=p.get("aesthetics_score"),
                )
            )
        entry.photos = photo_objs           # 旧照片由 delete-orphan 跟着删
        if not entry.content_text.strip() and not photo_objs:
            raise ValueError("一条日记至少要有一项内容：配文 / 照片")

    await session.flush()
    return _entry_to_dict(entry)


# ══════════════════════════════════════════════════════════════════
# 4. 按 id 删一条
# ══════════════════════════════════════════════════════════════════
async def delete_entry(session: AsyncSession, entry_id: int, user_id: int) -> bool:
    """删一条属于 user_id 的日记。删到了返回 True，本来就没有（或不是他的）返回 False。

    用 SQL 层 DELETE：照片由外键 ON DELETE CASCADE 跟着删，
    不用在 Python 里逐个处理。user_id 一起放进 WHERE，多一道保险。
    """
    result = await session.execute(
        delete(DiaryEntry).where(DiaryEntry.id == entry_id, DiaryEntry.user_id == user_id)
    )
    # SQLAlchemy 把 execute 的返回标成 Result，但 DELETE 实际给的是 CursorResult
    # （带 rowcount 的那个）。类型检查器看不出这层，这里显式收窄一下。
    return bool(cast(CursorResult[Any], result).rowcount)
