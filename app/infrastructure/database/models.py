"""app/infrastructure/database/models.py —— 6 张表的 ORM 定义

== 这个文件干什么 ==

把 docs/architecture.md 里设计的表，变成 6 个 Python 类。
一个类 = 一张表，一个类属性 = 一列，一个实例 = 一行数据。

    users  一个人（登录名唯一不可改 + 昵称 / 头像 / 密码）
      ├─ trips            一次旅行的整体（目的地、日期、风格…）
      │    ├─ day_plans   第几天、当天备注
      │    │    └─ spots  当天去哪几个景点、顺序、票价、坐标
      │    └─ diary_entries  一条日记 = 一条动态（配文 + 可选照片）
      │          └─ diary_photos  只有照片才有的：URL、描述、美感分
      └─ diary_entries    不挂行程的历史游迹也直接属于某个人

== 这个文件不干什么（很重要）==

    ✗ 不建表。建表由 Alembic 迁移（deploy/alembic，行程/游迹 5 张表）+
      scripts/migrate_users.py（users 表 + user_id 外键）完成。这里只"定义表长什么样"。
    ✗ 不连数据库。连接在 session.py 里，两边互不 import，避免循环依赖。
    ✗ 不写查询。查询属于 repositories，这里只管结构。

== 三个刻意的设计决定 ==

① 金额一律 Numeric，不用 Float
   Float 是二进制近似值：0.1 存进去是 0.100000001490116…，累加几次就对不上账。
   Numeric(10, 2) 表示"总共 10 位、其中 2 位是小数"，读出来是 Decimal，精确。
   注意：JSON 序列化时 Decimal 不能直接转，要 float(x) 或 str(x)。

② diary_entries 不存 entry_type（原文档里写的是 enum，已按实际需求调整）
   一条日记就是一个"动态"：配文、照片可以同时存在，
   类型（photo / note）完全由 photos 是否为空推导出来。
   存一列就是冗余，且会出现"标 note 却挂着 9 张照片"这种自相矛盾的数据。
   所以表里没有这一列，仓库层读出时现算（repositories/diary.py）。
   筛选"只看照片"改用 EXISTS (diary_photos)，diary_photos.entry_id 上有索引。

③ JSON 列用 MutableList 包一层
   trip.styles.append("美食") 这种就地修改，SQLAlchemy 察觉不到变化，commit 后
   数据库里没变也不报错（最难查的那种 bug）。包上 MutableList 后它能感知增删改。

== 异步环境下的关系加载 ==

所有 relationship 都设了 lazy="selectin"（或 joined），也就是"查询时顺手一起捞"。
不这么设的话，访问 trip.day_plans 会触发懒加载，异步里没有 await 的机会，
直接报 MissingGreenlet。写成 selectin 就不会有这个问题。
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    JSON,
    CheckConstraint,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.ext.mutable import MutableList
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


# ══════════════════════════════════════════════════════════════════
# 0. Base：所有模型的父类
# ══════════════════════════════════════════════════════════════════
# DeclarativeBase 是 SQLAlchemy 2.0 的写法。它做了两件事：
#   ① 记住所有继承它的类 —— 子类一被 import，表定义就注册到 Base.metadata
#   ② 提供 metadata 这个"总清单"，alembic 靠它知道"该建哪些表"
#
# 所以只要 alembic 或建表脚本 import 了这个文件，6 张表就全在清单里了。
# 反过来说：哪个模型忘了继承 Base，它就不会被建表，而且不报错。
class Base(DeclarativeBase):
    """所有 ORM 模型的基类。"""


# ══════════════════════════════════════════════════════════════════
# 0.5 users —— 谁在用这个档案
# ══════════════════════════════════════════════════════════════════
class User(Base):
    """一个人。账号的底子：登录名唯一 + 可选密码。

    password_hash 可空，是给加登录之前就存在的老档案留的：
    老档案（比如存量数据的「我」）没有密码，不能为了加一列就把老数据锁死；
    它先空着，需要时在登录页"认领"一次给自己设上密码（认领只补密码，数据不动）。

    有密码的档案必须登录才能进：密码用 scrypt 哈希存在这一列，
    库里永远不存明文（见 core/security.py）。

    name 唯一，是"登录名"，注册后就不改：它是认人的钥匙，改了等于换档，
    还要把所有旧登录态一起作废，得不偿失。

    想换称呼用 nickname（昵称，可空）：只影响显示，改名不影响登录、也不动作任何数据。
    avatar_key 是 MinIO 里头像对象的 key（私有桶，展示时由后端同域转发），可空 = 没设头像。
    """

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(50), nullable=False, unique=True)
    # 昵称：显示用，"我" 这类登录名留着不动，界面上写"阿涛"
    nickname: Mapped[str | None] = mapped_column(String(50), nullable=True)
    # 头像对象 key（photos/avatar/<uuid>.jpg 这种），不存 url：看图地址由前端按 key 拼
    avatar_key: Mapped[str | None] = mapped_column(String(200), nullable=True)
    # 255 是 scrypt 这类哈希的常规余量：盐 + 参数标记 + 64~128 字节摘要
    password_hash: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # 密码最后一次被改的时间（unix 秒，可空 = 从没改过，只有初次设置）。
    # 用整数秒而不是 DATETIME：它要和 sid 里那个"签发时间戳"直接比大小，
    # 同一种刻度就不必操心时区（DB 容器的 now() 是 UTC，宿主是 CST，一混就错 8 小时）。
    # 用途：改密码之后，签发时间早于这一刻的旧 cookie 全部作废。
    password_changed_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )

    def __repr__(self) -> str:
        return f"<User id={self.id} name={self.name!r}>"


# ══════════════════════════════════════════════════════════════════
# 1. trips —— 一次旅行（整棵表的根）
# ══════════════════════════════════════════════════════════════════
class Trip(Base):
    """一次旅行规划的整体信息。

    对应接口：POST /trips/ 的入参落库、GET /trips/{id} 的返回值。
    """

    __tablename__ = "trips"

    # ── 主键 ──
    # 自增整数主键。为什么不用 UUID：本地单库、数据量小，自增更省空间也更好读
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    # ── 归属：这趟行程是谁的 ──
    # 没有这一列的话，两个人在同一台电脑上一个档案里看同一批行程，删谁的都说不清。
    # 为什么要索引：几乎每个查询都要先按"这个人"过滤一遍，没索引就是全表扫。
    # 为什么 ondelete 是 RESTRICT：项目里没有"删用户"这个功能；就算以后加，
    # 也不该让删一个用户顺手把别人的行程一起炸掉，宁可让它报错拦下来。
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True
    )

    # ── 基本信息 ──
    # String(100)：城市名很短，给个上限可以挡住"有人塞一整段话进来"
    destination: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    # Date 而不是 DateTime：行程只有"哪一天"，没有"几点几分"
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date] = mapped_column(Date, nullable=False)
    # 节奏：relaxed / normal / intense（和 types.py 的 TripRequirements 对齐）
    pace: Mapped[str] = mapped_column(String(20), nullable=False, default="normal")

    # ── 确认状态 ──
    # 空 = 草稿：生成完还没定下来，用户可以继续删/加景点。
    # 有值 = 用户点过"确认并保存这版"，此后这趟行程冻结：删/加景点都会被拒（409）。
    # 为什么用可空时间戳而不是 status 字符串：确认只有两态，空/非空本身就是状态，
    # 还顺带记下了确认时刻；不用维护枚举，也不用写 CHECK 约束。
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    # ── JSON 列：存"列表"而不是"一段文本" ──
    # styles 形如 ["人文历史", "美食探索"]；companions 已废弃（见下）
    # MutableList.as_mutable(JSON)：允许就地 append/remove 后仍被识别为已修改
    # default=list：注意写 list 而不是 list()。写 list 是传"函数本身"，
    # 每次插入才调一次；写 list() 是传"一个共享的空列表"，多行会串在一起
    styles: Mapped[list[str]] = mapped_column(
        MutableList.as_mutable(JSON), nullable=False, default=list
    )
    # == 已废弃：规划链路不再读写同行人 ==
    # 列先留着：删列要写迁移，而且会把 25 条历史行程里已存的旧值一起抹掉。
    # 现在建行程恒写空数组，读出来也不再往接口上抛（见 trip.py 的两个函数）。
    companions: Mapped[list[str]] = mapped_column(
        MutableList.as_mutable(JSON), nullable=False, default=list
    )

    # ── JSON 列：整块存的天气预报 ──
    # 形如 {city: "广州", days: [{date, condition, temp_low, temp_high,
    # precipitation_prob, wind, advice}, ...]}。
    # 为什么不拆成"每天一行"的子表：它只有"整份读出来画天气卡"这一种用法，
    # 没有按天查询/更新的需求，拆表只会多一次 JOIN 和一套 save/read。
    # 这里用普通 JSON 而不是 MutableList：weather 永远是整份替换，不会就地追加。
    # default=dict 传的是函数本身，每次插入才调一次（写 {} 会变成共享的同一个对象）
    weather: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)

    # ── 长文本 ──
    # Text：用户可能写一整段"带老人小孩、不吃辣、想住民宿"，长度不定
    special_requirements: Mapped[str] = mapped_column(Text, nullable=False, default="")

    # ── 创建时间 ──
    # server_default=func.now()：由 MySQL 自己在插入时填 NOW()，
    # 不信 Python 的时钟（多进程/多机器时 Python 时间可能不一致）
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )

    # ── 关系：一对多 ──
    # cascade="all, delete-orphan"：删 trip 时把它的日程、日记一起删。
    #   虽然外键上也写了 ondelete="CASCADE"，但那是数据库层的行为；
    #   这里是 ORM 层的行为，两边都写才是"程序删"和"绕过程序直接删"都安全
    # lazy="selectin"：查 Trip 时用一条额外的 SELECT 把日程全捞回来，不会懒加载报错
    day_plans: Mapped[list[DayPlan]] = relationship(
        back_populates="trip",
        cascade="all, delete-orphan",
        lazy="selectin",
        order_by="DayPlan.day_number",
    )
    entries: Mapped[list[DiaryEntry]] = relationship(
        back_populates="trip",
        cascade="all, delete-orphan",
        lazy="selectin",
    )

    def __repr__(self) -> str:
        # 调试时 print(trip) 能直接看出来是哪一条，不用猜 id
        return f"<Trip id={self.id} destination={self.destination!r}>"


# ══════════════════════════════════════════════════════════════════
# 2. day_plans —— 第几天
# ══════════════════════════════════════════════════════════════════
class DayPlan(Base):
    """一趟旅行里的一天。

    一天可以只有备注没有景点（比如"今天休息/赶路"），所以 spots 允许是空列表。
    """

    __tablename__ = "day_plans"

    # 同一趟旅行的 day_number 不能重复，否则会出现两个 Day 3
    __table_args__ = (
        UniqueConstraint("trip_id", "day_number", name="uq_day_plans_trip_day"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    # 外键 = "这一行属于哪趟旅行"。列名 trip_id 指向 trips 表的 id 列。
    # ondelete="CASCADE"：数据库层删父表就跟着删
    # index=True：查"这次旅行的所有日程"是按 trip_id 过滤，没索引就全表扫
    trip_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("trips.id", ondelete="CASCADE"), nullable=False, index=True
    )

    day_number: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    # 具体日期。和 trips.start_date 一起用来算"第几天对应哪一天"
    date: Mapped[date] = mapped_column(Date, nullable=False)
    # 当天的补充说明：交通、休息、注意事项。500 字够用，真长就改 Text
    note: Mapped[str] = mapped_column(String(500), nullable=False, default="")

    # 多对一：这一天属于哪趟旅行。lazy="joined" 表示查 DayPlan 时顺手 JOIN 出 Trip
    trip: Mapped[Trip] = relationship(back_populates="day_plans", lazy="joined")
    # 一对多：这一天有哪几个景点
    # order_by="Spot.sort_order"：取出来就按顺序排好，前端不用再排
    spots: Mapped[list[Spot]] = relationship(
        back_populates="day_plan",
        cascade="all, delete-orphan",
        lazy="selectin",
        order_by="Spot.sort_order",
    )

    def __repr__(self) -> str:
        return f"<DayPlan trip_id={self.trip_id} day={self.day_number} date={self.date}>"


# ══════════════════════════════════════════════════════════════════
# 3. spots —— 一天里的一个景点
# ══════════════════════════════════════════════════════════════════
class Spot(Base):
    """一个景点（或餐厅、商场等任何"要去的地方"）。

    数据来源：MCP 的 attraction server。
    注意 types.py 的 SpotDict 里还有一个 source 字段（记录来自哪个工具），
    它只用于排查，不入库 —— 库里再存一份"来自哪个工具"没有意义。
    """

    __tablename__ = "spots"

    # 同一天里 sort_order 不能重复，否则"第 2 个去哪"说不清
    __table_args__ = (
        UniqueConstraint("day_plan_id", "sort_order", name="uq_spots_day_order"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    day_plan_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("day_plans.id", ondelete="CASCADE"), nullable=False, index=True
    )

    name: Mapped[str] = mapped_column(String(100), nullable=False)
    # 自然 / 人文 / 美食 / 购物 …，用来做"老人友好""节奏"这类过滤
    category: Mapped[str] = mapped_column(String(30), nullable=False, default="")
    # 建议游玩时长，分钟。90 / 120 这种，用 Integer 比 SmallInteger 更直观
    duration_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=60)
    # 门票价。0 表示免费。Numeric 而不是 Float，理由同上
    ticket_price: Mapped[Decimal] = mapped_column(Numeric(8, 2), nullable=False, default=0)

    # 口碑分（高德 business.rating，5 分制）。0 = 高德没给评分，不是"0 分"。
    # 用 Float 而不是 Numeric：一位小数的分数不需要精确十进制，
    # 也省掉 ticket_price 那种 Decimal → float 的转换。
    # 为什么入库：整理时要读回库里已有景点，不入库模型就看不到老点的评分，
    # 生成期候选带分、整理期从库里读 —— 两处信息密度要一致，否则挑点会偏。
    rating: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)

    # 经纬度。Float 精度足够（约 1 米级），做地理聚类不受影响
    lat: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    lng: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)

    # 当天内第几个去，从 0 开始（和 types.py 的 SpotDict.sort_order 一致）
    sort_order: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0)
    note: Mapped[str] = mapped_column(String(500), nullable=False, default="")

    # 打卡时间。空 = 还没去；有值 = 用户点过"打卡完成"，记下是哪一刻。
    # 为什么又是一个可空时间戳而不是 booleans：
    #   ① 和 trips.confirmed_at 一个口径，读代码时不用在两套约定之间切换；
    #   ② 以后要做"这趟每天走了几个点""哪天才开始玩"直接就有数据，
    #      换成 is_checked 想要这些就得再迁移一次；
    #   ③ 打卡和确认不一样，它不冻结行程 —— 草稿也可以边玩边打，
    #      所以这里没有"有值就 409"的语义，别照 confirmed_at 的逻辑套。
    checked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    day_plan: Mapped[DayPlan] = relationship(back_populates="spots", lazy="joined")

    def __repr__(self) -> str:
        return f"<Spot {self.name!r} order={self.sort_order}>"


# ══════════════════════════════════════════════════════════════════
# 4. diary_entries —— 一条日记（三种收录共用的主表）
# ══════════════════════════════════════════════════════════════════
class DiaryEntry(Base):
    """一条日记 = 一条"动态"（配文 + 若干照片可以同时存在）。

    为什么两种素材共用一个主表：它们的公共信息完全一样 ——
      哪趟旅行、什么时候、心情几分、什么标签、在哪。
    照片专有的字段（URL、描述、美感分）才放到 diary_photos。
    """

    __tablename__ = "diary_entries"

    __table_args__ = (
        # 情绪分只能是 1–5。NULL 不参与比较，所以"没评分"的记录不会被误拦
        CheckConstraint("mood_score BETWEEN 1 AND 5", name="ck_diary_entries_mood"),
        # 时间轴查询：按"这趟旅行 + 时间范围"取，走这个联合索引
        Index("ix_diary_entries_trip_time", "trip_id", "timestamp"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    # ── 归属：这条游迹是谁写的 ──
    # 为什么挂在游迹自己身上，而不是"顺着 trip_id 去问行程"：
    # 历史游迹的 trip_id 是空的，没有行程可问；而且行程被删之后游迹也跟着没了，
    # 只有"自己记着主人是谁"这一条路最稳。
    # 挂行程的游迹，写入时会把 user_id 写成行程的主人（端点里校验，不允许写成别人）。
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True
    )

    # 空 = 不挂行程的"历史游迹"：用户随手记的旧事，不属于任何一版计划，
    #      归档在档案页的游迹流里，也一样按 timestamp 排序、能进地图和筛选。
    # 有值 = 挂在某趟旅行上，跟着行程一起看（行程删了会级联删掉这些游迹）。
    # 注意这里没写 index=True：下面 __table_args__ 里的联合索引
    # ix_diary_entries_trip_time 以 trip_id 打头，已经能覆盖"按旅行过滤"，
    # 再单独建一个 trip_id 单列索引就是重复索引，白占空间
    trip_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("trips.id", ondelete="CASCADE"), nullable=True
    )
    # 这里刻意不存 entry_type（photo / note）：
    # 它是"以谁为主"的展示标签，完全由 photos 是否为空推导得出，
    # 落库就成了一份可能和真实内容打架的冗余（比如标 note 却挂着 9 张照片）。
    # 仓库层读出时现算（见 repositories/diary.py 的 _infer_entry_type）。
    # "只看照片"这类筛选改用 EXISTS (diary_photos)，diary_photos.entry_id 有索引。

    # 事情发生的时间（不是入库时间），档案页时间线按它排
    timestamp: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)

    # 用户自己写的配文（照片/纯随笔共用这一列，长度不定所以用 Text）
    content_text: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # 1–5 分心情。允许 NULL = 没评分（聚合时跳过这条）
    mood_score: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)

    tags: Mapped[list[str]] = mapped_column(
        MutableList.as_mutable(JSON), nullable=False, default=list
    )

    # 位置：城市名 + 可选经纬度。很多记录只写了城市没开定位，所以经纬度可空
    location_city: Mapped[str] = mapped_column(String(50), nullable=False, default="")
    # 具体地点名（「沙面岛」「西堤码头」）。卡片上那个 📍 显示的就是它；
    # 空串 = 这一条只记了城市，或者干脆没记位置。
    location_name: Mapped[str] = mapped_column(String(100), nullable=False, default="")
    location_lat: Mapped[float | None] = mapped_column(Float, nullable=True)
    location_lng: Mapped[float | None] = mapped_column(Float, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )

    trip: Mapped[Trip] = relationship(back_populates="entries", lazy="joined")
    photos: Mapped[list[DiaryPhoto]] = relationship(
        back_populates="entry", cascade="all, delete-orphan", lazy="selectin"
    )

    def __repr__(self) -> str:
        # 不再有 entry_type 列：repr 里只报主表自己的信息
        return f"<DiaryEntry id={self.id} mood={self.mood_score}>"


# ══════════════════════════════════════════════════════════════════
# 5. diary_photos —— 照片专有信息
# ══════════════════════════════════════════════════════════════════
class DiaryPhoto(Base):
    """一条照片日记的附加信息。

    为什么不塞进 diary_entries：那些列对纯文字随笔永远是 NULL，
    而且"美感分 0–10"这种约束也没法表达。拆出来各管各的。
    一条 entry 可以有多张照片（一次上传 9 张），所以是 1 : N。
    """

    __tablename__ = "diary_photos"

    __table_args__ = (
        CheckConstraint("aesthetics_score BETWEEN 0 AND 10", name="ck_photo_aesthetics"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    entry_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("diary_entries.id", ondelete="CASCADE"), nullable=False, index=True
    )

    # MinIO 返回的对象 URL 可能带 bucket/前缀/签名参数，500 长度留余量
    photo_url: Mapped[str] = mapped_column(String(500), nullable=False)
    # 历史留列：照片的 AI 描述（照片理解功能未做，恒空）
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # 历史留列：美感分 0–10（照片理解功能未做，恒空）
    aesthetics_score: Mapped[Decimal | None] = mapped_column(Numeric(4, 2), nullable=True)

    entry: Mapped[DiaryEntry] = relationship(back_populates="photos", lazy="joined")

    def __repr__(self) -> str:
        return f"<DiaryPhoto entry_id={self.entry_id} url={self.photo_url!r}>"
