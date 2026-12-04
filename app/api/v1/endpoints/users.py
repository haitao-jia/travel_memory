"""用户相关接口（/api/v1/users）。

    POST /users/register   注册：建一个带密码的档案（同名且没密码的老档案 = 认领）
    POST /users/login      登录：密码对了就发 sid cookie
    POST /users/logout     退出：清掉 sid，回到未登录
    GET  /users/me         当前是谁（未登录 401，前端拿它当"要不要跳登录页"的开关）
    PATCH /users/me        改自己的昵称 / 头像 / 密码（登录名不改；改密码会让旧登录态作废）

== 登录名 vs 昵称 ==

`name` 是登录名，唯一、注册后不改：它是认人的钥匙。想换称呼用 `nickname`，
只影响显示（侧栏、头像首字），不动作任何行程/游迹，也不影响登录。
头像存的是 MinIO 私有桶里的对象 key，/users/me 返回一个同域看图地址，图由后端转发。

== 只剩一种身份：sid ==

早期有一个"按名字直接进"的裸 cookie（uid，值就是 users.id，谁都能改）。
加登录之后它被删了：留一个可改的后门，等于密码白设。
现在没带 sid / 签名不对 / 过期，所有要认人的端点一律 401。

== 密码 ==

注册、登录都要 6–128 位；库里存的是 scrypt 哈希（core/security.py），不存明文。
登录失败一律 401 + "名字或密码不对"，不区分"没这个人"和"密码错"——
分开说等于告诉别人"这个名字注册过"。

== 没有做的事 ==

删除账号 / 登录失败次数限制 / 忘记密码（忘记密码只能在本机跑 scripts/reset_password.py）。
本地单机项目，够用；真上线这些都是必修课，这里刻意不做（写了也是没人维护的死代码）。
"""

from __future__ import annotations

import logging
import time

from fastapi import APIRouter, Response

from app.api.deps import SESSION_COOKIE, CurrentUser, DbSession
from app.api.v1.endpoints.uploads import photo_serve_url
from app.api.v1.schemas import UserAuthIn, UserOut, UserUpdateIn
from app.core.exceptions import InvalidInputError, UnauthorizedError
from app.core.security import TOKEN_MAX_AGE, hash_password, make_token, verify_password
from app.infrastructure.database.repositories import user as user_repo

logger = logging.getLogger(__name__)

router = APIRouter()


def _to_out(row: dict) -> UserOut:
    """仓库字典 → 接口返回。头像给一个同域地址，图本身由后端转发（库里只存 key）。

    这里不再签 MinIO 的预签名链接：那个链接是 http://127.0.0.1:9000/...，
    页面一旦挂在 HTTPS 上（隧道 / 域名）就会被浏览器当混合内容拦掉，头像裂成空圆。
    拼字符串不会失败，所以也不需要再兜"签名失败"那条降级分支了。
    """
    avatar_url = photo_serve_url(row["avatar_key"]) if row.get("avatar_key") else None
    return UserOut(
        user_id=row["id"],
        name=row["name"],
        nickname=(row.get("nickname") or "").strip() or None,
        avatar_url=avatar_url,
        has_password=row.get("has_password", False),
        created_at=row.get("created_at") or "",
    )


def _set_session(response: Response, user_id: int, ver: int = 0) -> None:
    """把签名登录态写进 sid。

    值不是 id 本身，而是 `id.签发时间.密码版本.签名`：改一个字符就验不过，30 天过期。
    ver 就是 users.password_changed_at（没改过传 0）：改密码之后旧 cookie 的版本对不上，自动作废。
    """
    response.set_cookie(
        key=SESSION_COOKIE,
        value=make_token(user_id, ver),
        max_age=TOKEN_MAX_AGE,
        path="/",
        httponly=True,
        samesite="lax",
    )


@router.post("/register", response_model=UserOut, summary="注册（建带密码的档案）", status_code=201)
async def register(body: UserAuthIn, db: DbSession, response: Response) -> UserOut:
    """建一个带密码的档案，并直接登录进去。

    同名档案已存在时两种情况：
      ① 那个档没有密码（加登录之前的老档案，比如「我」）→ 给它设上这段密码，
         算"认领"，数据一条不丢；
      ② 已经有密码 → 409，名字被别人占了（没有"加个后缀"之类的自动改名，
         用户看得懂"这名字注册过了"更好）。
    """
    name = body.name.strip()
    if not name:
        raise InvalidInputError("名字不能是空的（全是空格也不行）")

    existing = await user_repo.get_user_orm(db, name)
    if existing is not None and existing.password_hash:
        raise InvalidInputError("这个名字已经注册过了，换一个，或者直接登录")

    if existing is None:
        await user_repo.get_or_create_by_name(db, name)
        existing = await user_repo.get_user_orm(db, name)
        logger.info("新用户注册 %s（id=%s）", name, existing.id)
    else:
        # 老档案（加登录之前建的，还没有密码）：只补密码，数据一条不动
        logger.info("用户认领老档案 %s（id=%s）", name, existing.id)

    await user_repo.set_password(db, existing, hash_password(body.password))
    row = await user_repo.get_user(db, existing.id)
    _set_session(response, row["id"], row.get("password_changed_at") or 0)
    return _to_out(row)


@router.post("/login", response_model=UserOut, summary="登录")
async def login(body: UserAuthIn, db: DbSession, response: Response) -> UserOut:
    """密码对了发 sid；不对 401。

    名字不存在 / 没设密码 / 密码错，三种情况回同一句话：
    分开说等于帮人试探"这名字注册过没有"。
    """
    name = body.name.strip()
    orm = await user_repo.get_user_orm(db, name) if name else None
    if orm is None or not verify_password(body.password, orm.password_hash):
        raise UnauthorizedError("名字或密码不对")

    _set_session(response, orm.id, orm.password_changed_at or 0)
    row = await user_repo.get_user(db, orm.id)
    logger.info("用户登录 %s（id=%s）", row["name"], row["id"])
    return _to_out(row)


@router.post("/logout", status_code=204, summary="退出登录")
async def logout(response: Response) -> None:
    """清掉 sid。之后所有要认人的端点都会 401，前端把人送回登录页。"""
    response.delete_cookie(SESSION_COOKIE, path="/")


@router.get("/me", response_model=UserOut, summary="当前是谁")
async def me(user: CurrentUser) -> UserOut:
    """返回当前登录的用户；没登录 401。

    前端拿它当"这个页面要不要跳登录页"的开关：200 就继续渲染，401 就跳。
    """
    return _to_out(user)


@router.patch("/me", response_model=UserOut, summary="改自己的昵称 / 头像 / 密码")
async def update_me(
    body: UserUpdateIn, user: CurrentUser, db: DbSession, response: Response
) -> UserOut:
    """改昵称、改头像、改密码，三样都能单独来。

    登录名 name 不在这里：它是认人的钥匙，改了等于换档，还会连带把所有旧登录态作废。
    改密码的三条规矩：
      ① 必须带 current_password 且验得过 —— 光有登录态就能改密码，等于没锁屏的人也能改掉
      ② 改完把 password_changed_at 记成"现在"：版本号一变，旧 cookie 全部作废（deps 会拦）
      ③ 当前这一次要给人补发新 cookie，不然刚改完就把自己踢下线了
    昵称和头像只影响显示：行程/游迹都挂在 user_id 上，一条不动，也不会让谁掉线。
    """
    if body.nickname is None and body.avatar is None and body.password is None:
        raise InvalidInputError("得改点什么：昵称、头像、密码至少改一样")

    row = await user_repo.get_user_orm(db, user["name"])
    if row is None:  # 理论上不会：user 就是从库里认出来的
        raise UnauthorizedError("请先登录")

    changed = []
    if body.nickname is not None:
        await user_repo.set_profile(db, row, nickname=body.nickname)
        changed.append("昵称")
    if body.avatar is not None:
        await user_repo.set_profile(db, row, avatar_key=body.avatar)
        changed.append("头像")

    if body.password is not None:
        if not verify_password(body.current_password or "", row.password_hash):
            raise UnauthorizedError("当前密码不对")
        changed_at = int(time.time())
        await user_repo.set_password(db, row, hash_password(body.password), changed_at)
        # 新 cookie 带新版本，这一页继续能用；旧版本签发的 cookie 立刻 401
        _set_session(response, row.id, changed_at)
        changed.append("密码")

    fresh = await user_repo.get_user(db, row.id)
    logger.info("用户 %s（id=%s）改了%s", fresh["name"], row.id, "、".join(changed))
    return _to_out(fresh)
