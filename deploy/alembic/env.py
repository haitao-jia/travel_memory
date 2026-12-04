"""deploy/alembic/env.py —— 迁移命令的"执行脚本"

== 这个文件到底干什么 ==

alembic.ini 只是"设置页"，回答"脚本放哪、从哪找 app 包、日志怎么打"。
真正干活的是这个 env.py：每次你敲 alembic 命令，它都会被从头执行一遍。

它负责四件事：

    ① 拿到数据库连接串（从 app.core.config.settings 拼出来的那条，不是 ini 里的空值）
    ② 告诉 alembic "拿什么去对比" —— 也就是 Base.metadata（6 个模型的全部表定义）
    ③ 连上 MySQL，把"模型说的表" 和 "库里真实的表" 做对比
    ④ 根据命令决定做什么：
         revision --autogenerate → 把差异写成 versions/ 下的一个 Python 文件（不动库）
         upgrade / downgrade     → 按 versions/ 里的文件真的改库

== 为什么要两个版本的函数（offline / online）==

    offline（离线模式，--sql 参数触发）
        不连数据库，只把"该执行的 SQL"打印出来，给你拿去 DBA 审、或者手动执行。
        用的函数：run_migrations_offline()
    online（在线模式，默认）
        真的连数据库执行。
        用的函数：run_migrations_online() → run_async_migrations() → do_run_migrations()

最后那行 if 就是分流开关：context.is_offline_mode() 为真走离线，否则走在线。

== 异步项目的特殊之处 ==

我们的连接串是 mysql+aiomysql://（异步驱动）。但 alembic 的迁移代码是同步写的。
解决办法是官方推荐的那一招：

    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)

run_sync 的意思是"在这个异步连接上，替我跑一段同步函数"，
它会自动把同步代码包进 greenlet，让同步的 alembic 逻辑也能用异步驱动。
不这么写，就得在项目里额外装一个同步驱动（pymysql）专门给迁移用。

== 这个文件不干什么 ==

    ✗ 不定义表结构。表结构全在 app/infrastructure/database/models.py，
      这里只 import 它的 Base。
    ✗ 不写迁移脚本内容。脚本是 autogenerate 根据差异自动生成的。
"""

from __future__ import annotations

import asyncio
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

from app.infrastructure.database.models import Base
from app.infrastructure.database.session import DATABASE_URL

# ══════════════════════════════════════════════════════════════════
# ① 读 ini 里的配置对象
# ══════════════════════════════════════════════════════════════════
# context.config 就是 alembic 解析 alembic.ini 之后得到的那个对象，
# 后面用 config.get_main_option("xxx") 就能取到 ini 里 [alembic] 段的值。
config = context.config

# ══════════════════════════════════════════════════════════════════
# ② 把 ini 里那一堆 [loggers]/[handlers]/[formatters] 真正生效
# ══════════════════════════════════════════════════════════════════
# fileConfig 是 Python 标准库的"照配置初始化日志"函数。
# 只给命令行用：迁移日志打在屏幕上，不写进 logs/travel_agent.log（那是应用的日志）。
# 判断 config_file_name 是否为 None，是因为有人会用代码直接构造 Config 对象、
# 不传 ini 文件，那种情况下没有配置文件可读。
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# ══════════════════════════════════════════════════════════════════
# ③ 把连接串塞进配置
# ══════════════════════════════════════════════════════════════════
# ini 里 sqlalchemy.url 是故意留空的，这里补上真正的那条：
#   mysql+aiomysql://travel:travel123@127.0.0.1:3308/travel_agent?charset=utf8mb4
#
# 为什么复用 session.py 的 DATABASE_URL 而不是在这再拼一遍？
#   因为连接串只能有一个出处。在这儿再拼一次，将来改了 .env 里的端口，
#   很容易漏掉这个文件 —— 出现"应用连 A 库、迁移连 B 库"这种最难查的错。
#
# 为什么要 .replace("%", "%%")？
#   ini 里 % 是特殊字符（%(here)s 那种变量替换）。密码若含 % 会被当成变量名，
#   报 "Invalid interpolation" 之类的错。转义成 %% 就安全了。现在密码没有 %，
#   但这是官方推荐的写法，先防住。
#
# import session 的副作用说明：session.py 在模块级会 create_async_engine，
# 也就是顺带建一个引擎对象 —— 但引擎是"懒"的，不 connect 就不会真的连库，
# 所以这里没有任何实际开销。
config.set_main_option("sqlalchemy.url", DATABASE_URL.replace("%", "%%"))

# ══════════════════════════════════════════════════════════════════
# ④ 告诉 alembic "拿什么去对比"
# ══════════════════════════════════════════════════════════════════
# Base.metadata 是 6 个模型类定义出来的"表结构总账"：
#   trips / day_plans / spots / diary_entries / diary_photos
# autogenerate 时，alembic 拿这本总账和 MySQL 里真实的表逐个比，
# 总账有、库里没有 → 生成 create_table；两边列不一样 → 生成 add_column 等。
#
# 注意：导入 models.py 就等于把 6 个类都"注册"到 Base.metadata 上，
# 所以上面那句 import 不能删，哪怕看起来没用到它。
target_metadata = Base.metadata

# 对比时额外要比对的两项（默认是关的，开了才能发现"悄悄改了类型"）：
#   compare_type=True            —— 字段类型变了（SmallInteger → Integer）能识别
#   compare_server_default=True  —— 数据库端的默认值变了（DEFAULT 0 → DEFAULT 1）能识别
# 不开的话，这两类改动 autogenerate 会"看不见"，生成空脚本。
_COMPARE_OPTS = {
    "compare_type": True,
    "compare_server_default": True,
}


def run_migrations_offline() -> None:
    """离线模式：不连库，只生成 SQL 文本（alembic upgrade head --sql）。"""

    # 从刚设好的配置里取连接串
    url = config.get_main_option("sqlalchemy.url")

    context.configure(
        url=url,
        target_metadata=target_metadata,
        # literal_binds=True：把参数直接写进 SQL 文本里
        # （比如 '2026-05-01' 而不是占位符 ?），否则生成的 SQL 没法直接执行
        literal_binds=True,
        # 告诉 SQLAlchemy 用哪种占位符风格；named 是 MySQL 驱动常见的风格
        dialect_opts={"paramstyle": "named"},
        **_COMPARE_OPTS,
    )

    # begin_transaction() 包一层事务：
    # 中途出错就整体不生效，不会出现"改了一半"的库
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    """真正的迁移动作（同步函数，靠 run_sync 塞进异步连接里执行）。"""

    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        **_COMPARE_OPTS,
    )

    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    """建异步引擎 → 借一条连接 → 把同步的迁移逻辑跑起来。"""

    # async_engine_from_config：按 ini 里 [alembic] 段（外加我们刚塞进去的 url）
    # 建一个异步引擎。prefix="sqlalchemy." 表示只挑 sqlalchemy.* 开头的配置项。
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        # NullPool：不保留连接池。迁移是跑完就退的一次性命令，
        # 缓存连接池没意义，反而可能留下没关的连接把 MySQL 卡住。
        poolclass=pool.NullPool,
    )

    async with connectable.connect() as connection:
        # run_sync：在这条异步连接上执行同步函数（alembic 的迁移逻辑是同步的）
        await connection.run_sync(do_run_migrations)

    # 主动关掉引擎，释放底层连接。不关的话进程退出时才回收，容易出"连接泄漏"的假象
    await connectable.dispose()


def run_migrations_online() -> None:
    """在线模式入口：把异步主流程丢进一个新的事件循环跑完。"""

    # asyncio.run 会新建一个事件循环，跑完自动关闭。
    # 注意：不能在这个函数外面已经有一个"正在运行"的循环，否则会报
    # "asyncio.run() cannot be called from a running event loop"。
    # 命令行场景下不存在这个问题。
    asyncio.run(run_async_migrations())


# ══════════════════════════════════════════════════════════════════
# ⑤ 分流：离线还是在线
# ══════════════════════════════════════════════════════════════════
if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
