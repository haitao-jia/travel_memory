"""app/infrastructure/database/session.py —— 数据库"怎么连"

== 这个文件到底干什么 ==

它不管表长什么样（那是 models.py 的事），也不管怎么查（那是 repositories 的事），
它只回答一个问题：**怎么和 MySQL 建立连接、怎么把连接分给每个请求。**

整个文件只有三样东西 + 一个函数：

    DATABASE_URL      一条连接串，把 .env 里 5 个 MYSQL_* 拼成 URL
    engine            连接池本体（一个池子里养着几条常开的连接）
    AsyncSessionLocal 会话工厂（从池子里借一条连接，包成一个"会话"给你用）
    get_session()     给上层用的"发会话"函数（deps.py 会调用它）

== 三个概念，用大白话讲 ==

    engine   = 一个鱼塘，里面养着固定数量的"连接鱼"，谁要用就捞一条，用完放回去。
               好处是每次查询不用重新"开连接"（建连接要 TCP 三次握手 + 登录认证，很慢）。
    session  = 一次业务操作的"工作台"。你在上面查、改、删，最后统一提交（commit）
               或者全部撤销（rollback）。一个请求一个 session。
    pool     = engine 内部真的管理那些连接的东西，参数 pool_size / max_overflow 是它的配置。

== 为什么用 async（异步）而不是普通同步 ==

FastAPI 是异步框架。如果用同步驱动（比如 pymysql 直接连），一次查询就会把整个
事件循环卡住几个毫秒到几十毫秒 —— 一个人查数据库，其他人全在等。
aiomysql 是异步驱动，等数据库返回的时候它会让出 CPU 去处理别的请求。
所以连接串里写的是 mysql+aiomysql://，不是 mysql+pymysql://。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from typing import cast

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import QueuePool

from app.core.config import settings

# ══════════════════════════════════════════════════════════════════
# ① 连接串：把 .env 里 5 个字段拼成一条 URL
# ══════════════════════════════════════════════════════════════════
# 拼出来的样子：
#   mysql+aiomysql://travel:travel123@127.0.0.1:3308/travel_agent?charset=utf8mb4
#
#   协议头  mysql+aiomysql  ← "+"前面是数据库类型，后面是驱动名。SQLAlchemy 靠它选驱动
#   用户名  travel
#   密码    travel123        ← 明文拼进 URL。所以这条 URL 绝对不能打进日志
#   主机端口 127.0.0.1:3308   ← 容器映射出来的端口，不是容器内部的 3306
#   库名    travel_agent
#   ?charset=utf8mb4       ← 查询参数，告诉驱动用四字节 UTF-8，否则 emoji 会乱码
DATABASE_URL = (
    f"mysql+aiomysql://{settings.mysql_user}:{settings.mysql_password}"
    f"@{settings.mysql_host}:{settings.mysql_port}/{settings.mysql_database}"
    "?charset=utf8mb4"
)


# ══════════════════════════════════════════════════════════════════
# ② 引擎（连接池）：全项目只有一个
# ══════════════════════════════════════════════════════════════════
engine = create_async_engine(
    DATABASE_URL,
    # echo=True 会把每条 SQL 打到控制台。跟着 settings.debug 走：
    # 开发时看得见 SQL 方便排查，上线把 DEBUG 设成 false 就自动安静。
    echo=settings.debug,
    # 池子里常备 5 条连接
    pool_size=5,
    # 5 条全被占用时，最多再临时加开 10 条。超了就排队等待，不会无限开
    max_overflow=10,
    # 借出连接前先发一个轻量 ping 探一下。MySQL 默认 8 小时没动静就主动断开，
    # 那条"已经死掉"的连接还躺在池子里，不 ping 的话第一次用就会报错。
    pool_pre_ping=True,
    # 不管有没有用，满 1 小时就把连接回收重建一次，进一步避免拿到过期连接
    pool_recycle=3600,
)


# ══════════════════════════════════════════════════════════════════
# ③ 会话工厂：每次调用借一条连接，包成一个 session
# ══════════════════════════════════════════════════════════════════
AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    # 这个参数新手最容易踩坑，解释一下：
    # 默认情况下 commit 之后，session 里那些对象会被"过期"，下次读属性要重新查库。
    # FastAPI 的流程是"提交 → 立刻把对象转成响应"，中间没有别的查询机会，
    # 于是就报 DetachedInstanceError 或者触发一堆没必要的额外查询。
    # 关掉过期机制，对象提交后仍是可读的。
    expire_on_commit=False,
    # 关掉自动 flush：不想要"随便读一下数据就偷偷发 INSERT"这种惊喜，
    # 什么时候写库由我们自己显式 flush/commit。
    autoflush=False,
)


# ══════════════════════════════════════════════════════════════════
# ④ 发会话的函数：一个请求一个会话，用完自动归还
# ══════════════════════════════════════════════════════════════════
async def get_session() -> AsyncGenerator[AsyncSession, None]:
    """借一个会话给调用方用，用完自动做收尾。

    这个函数的用法是"异步生成器"（yield 的异步版）：
        async for s in get_session(): ...      # 一般不会这么写
        async with AsyncSessionLocal() ...     # 实际是 FastAPI 的 Depends 帮忙调

    完整生命周期：
        ① 进来      借一条连接，包成 session
        ② yield     把 session 交给调用方（端点/仓储）用
        ③ 正常结束   commit —— 这一趟改动真的写进库
        ④ 抛出异常   rollback —— 这一趟改动全部撤销，异常继续往上抛
        ⑤ 无论如何   close —— 连接还回池子（不是关闭连接，是放回鱼塘）

    "异常要 rollback" 这条很重要：不然一个失败的请求可能留下写了一半的数据。
    比如"建行程"要写 trips 和 day_plans 两张表，写完第一张就崩了，
    rollback 能让第一张的写入一起撤销，不会留下一个没有日程的空行程。
    """
    async with AsyncSessionLocal() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise  # 收拾完再往上抛，让 main.py 的异常网兜决定回什么给前端
        finally:
            await session.close()


# ══════════════════════════════════════════════════════════════════
# ⑤ 自检块：python -m app.infrastructure.database.session
# ══════════════════════════════════════════════════════════════════
# 只在直接运行这个文件时执行，被 import 时不执行（和 config.py 里的写法一样）。
if __name__ == "__main__":
    async def _check() -> None:
        print("=" * 60)
        print("连接串      :", DATABASE_URL.replace(settings.mysql_password, "***"))
        # engine.pool 声明的类型是宽的 Pool，而 size() / checkedin() / checkedout()
        # 这些方法只写在 QueuePool 上（异步引擎实际用的就是它的子类）。所以先 cast
        # 成 QueuePool 再问，运行时对象本来就是它，cast 只是让类型检查知道这件事。
        pool = cast(QueuePool, engine.pool)
        print(
            "池配置      :",
            f"pool_size={pool.size()} max_overflow=10 "
            f"checkedin={pool.checkedin()} checkedout={pool.checkedout()}",
        )
        print("=" * 60)

        async with AsyncSessionLocal() as session:
            row = (await session.execute(text("SELECT VERSION(), DATABASE(), CURRENT_USER()"))).fetchone()
            print("版本/库/用户 :", row)
            print("SELECT 1    :", (await session.execute(text("SELECT 1"))).scalar())

        # 连续查 10 次，观察池里"借出去的连接"数量有没有暴涨
        for i in range(10):
            async with AsyncSessionLocal() as session:
                await session.execute(text("SELECT 1"))
        print("连查 10 次后池状态:", engine.pool.status())

        await engine.dispose()
        print("引擎已释放")

    asyncio.run(_check())
