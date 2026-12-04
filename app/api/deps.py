"""app/api/deps.py —— FastAPI 的「依赖注入」骨架

== 这个文件干什么 ==

把 infrastructure 层已经做好的能力，包成 FastAPI 能自动塞进端点函数的东西：

    get_db()          发一个数据库会话给端点用，请求结束自动收尾
    get_current_user() 从 cookie 认出"这个请求是谁发的"，认不出就 401

（配置不在这里：config.py 里的 settings 是模块级单例，
 services 层直接 import 就能用，不需要绕一圈依赖注入；真要"按请求换配置"
 这种场景在项目里不存在，加了就是个没人调用的装饰品。）

== 什么是「依赖注入」==

端点的参数里只要写一个 Depends(某个函数)，FastAPI 就会在调用端点之前
先帮你把那个函数跑一遍，把结果当参数塞进来：

    @router.get("/demo")
    async def demo(db: DbSession):      # ← FastAPI 看到 DbSession 里的 Depends
        ...                            #    提前执行 get_db()，把 session 传进来

好处是三件事都不用你自己写：
    ① 借会话（每个请求一个独立 session，请求之间不会串）
    ② 出错回滚（端点抛异常，事务自动回滚）
    ③ 归还连接（请求结束，连接回到池子里）

== 为什么不直接在端点里 import session ==

能 import，但那样每个端点都要自己写 try / except / rollback / close 四行。
十个端点就重复十遍，而且一定会有人漏写 close，把连接池慢慢耗干。
放到 deps.py 里只有一份，端点只需要声明"我要一个 session"。

另外测试时可以直接把 get_db 换成一个假的（不连数据库也能测端点），
因为 FastAPI 的依赖是可以整体覆盖的（app.dependency_overrides）。

== 为什么用 yield 而不是 return ==

用 return 的话，函数一执行完就把 session 交出去了，后面端点怎么用它、
用完有没有关，deps 这边就管不着了。
用 yield 的话，函数会「挂起」在 yield 那一行等端点跑完，跑完再继续执行
yield 后面的收尾代码 —— 这正是"借出去、还回来"需要的结构。

== 关于异常时的回滚 ==

get_session() 内部已经写好了 commit / rollback / close 三段收尾，
这里用 `async for ... yield` 原样转发，不复制第二份逻辑。
端点抛异常时，提交那一步永远走不到，所以不会有"写了一半"的数据落库。
（要看清具体是怎么回滚的，去看 session.py 里 get_session 的注释。）
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from typing import Annotated, Any

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import UnauthorizedError
from app.infrastructure.database.repositories import user as user_repo
from app.infrastructure.database.session import get_session


# ══════════════════════════════════════════════════════════════════
# ① 数据库会话依赖
# ══════════════════════════════════════════════════════════════════
async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """给端点发一个数据库会话，请求结束自动收尾。

    一个请求 = 一个 session = 一条从池子里借的连接。
    千万不要把这个 session 存成全局变量给下一个请求用 ——
    那等于两个请求挤在同一条连接上做各自的事务，会互相干扰。
    """
    async for session in get_session():
        yield session


# ══════════════════════════════════════════════════════════════════
# ② 类型别名：端点里少写一长串 Depends(...)
# ══════════════════════════════════════════════════════════════════
# Annotated[类型, 额外信息] 的意思是"它是这个类型，另外还带着这段话"。
# FastAPI 认的是额外信息里的 Depends，IDE 认的是前面的 AsyncSession，
# 两边都不吃亏。
#
# 用上之后端点是这么写的：
#     async def get_trip(trip_id: int, db: DbSession) -> TripOut:
# 而不是：
#     async def get_trip(trip_id: int,
#                        db: AsyncSession = Depends(get_db)) -> TripOut:
DbSession = Annotated[AsyncSession, Depends(get_db)]


# ══════════════════════════════════════════════════════════════════
# ③ 当前用户：这个请求是谁发的
# ══════════════════════════════════════════════════════════════════
# 只有一个来源：登录态 cookie `sid`（签名过的一串，见 core/security.py）。
# 为什么不再有"按名字直接进"的裸 cookie：既然要真登录，留一个谁都能改的后门
# 等于没有登录。所以没带 sid / 验不过 / 过期，一律 401，前端据此跳登录页。
SESSION_COOKIE = "sid"


async def get_current_user(request: Request, db: DbSession) -> dict[str, Any]:
    """认出登录用户；认不出就 401。

    401 而不是"回落默认用户"：默认用户「我」也是有密码的档案，
    如果未登录还能落到它身上，密码就等于白设了。前端拿到 401 会把人送去登录页。

    改过密码的人要特别处理：cookie 里带着"密码版本"，和库里的
    password_changed_at（没改过是 0）对不上就 401 —— 否则"改了密码"挡不住
    已经登录着的另一个浏览器。比版本号而不是比时间，省掉"同一秒"的歧义。
    """
    from app.core.security import read_token  # 局部 import：避免 config 循环导入

    token = read_token((request.cookies.get(SESSION_COOKIE) or "").strip())
    if token is None:
        raise UnauthorizedError("请先登录")
    user_id, _issued_at, ver = token
    user = await user_repo.get_user(db, user_id)
    if user is None:
        raise UnauthorizedError("请先登录")
    if ver != (user.get("password_changed_at") or 0):
        raise UnauthorizedError("密码改过了，请重新登录")
    return user


# 端点里写 user: CurrentUser，就能直接拿到 {"id": 1, "name": "我", ...}
CurrentUser = Annotated[dict[str, Any], Depends(get_current_user)]
