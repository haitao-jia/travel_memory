"""app/core/security.py —— 密码哈希 + 登录态签名

== 这个文件管两件事 ==

    1. 密码：把用户输入的明文密码变成一串"看起来像乱码"的哈希存进库；
       登录时把明文再算一遍，和库里的比一比。
    2. 登录态：登录成功后发给浏览器的 cookie 里放一个"我签过名的纸条"，
       下次请求浏览器自动带来，验一下签名就知道是不是我们发的。

== 为什么不用 bcrypt / passlib ==

标准库的 hashlib 里就有一个专门干这个的算法，叫 scrypt：故意算得慢、
故意吃内存，让别人没法拿一张显卡暴力试密码。多装一个第三方包只是多一个
装不上、版本冲突的理由。这里直接用它。

== scrypt 的三个参数（n / r / p）==
    n：CPU + 内存成本，2**14 = 16384。经验值：单次约 30~80ms，人感觉不到，
       攻击者要试 100 万次就得几年。
    r：块大小，8。
    p：并行度，1。
存进库的字符串里带上参数（`scrypt$16384$8$1$盐$哈希`），将来调参数时
老密码照样能验证——不然改一次参数所有用户都得重设密码。

== cookie 为什么还要签名 ==

光写 `uid=3` 谁都能改成 `uid=1` 去看别人的档案。签名 = 用只有服务端知道的
密钥（settings.auth_secret）对内容算一个 HMAC；内容一改，签名就对不上。
这不是加密（内容还是能读），但改不动。

== 这不是什么 ==

不是工业级鉴权：没有失败次数限制、没有验证码、没有找回密码、密钥写在本机
配置里。本地单机项目够用；真上线要换成一整套（OAuth / JWT + 刷新令牌等）。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import time

from app.core.config import settings

# ══════════════════════════════════════════════════════════════════
# 一、密码
# ══════════════════════════════════════════════════════════════════
_SCRYPT_N = 2**14      # CPU/内存成本，见文件头
_SCRYPT_R = 8          # 块大小
_SCRYPT_P = 1          # 并行度
_KEY_LEN = 32          # 摘要长度（字节）；64 也行，32 足够


def hash_password(password: str) -> str:
    """明文 → 可入库的哈希串。

    每次都用一个新的随机盐（16 字节）：同一个密码给两个人算出来也不一样，
    这样别人拿"彩虹表"（预先算好的密码对照表）就查不出来。
    """
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P,
        dklen=_KEY_LEN,
    )
    # 用 $ 分隔、全程无空格：一眼能看出算法和参数，也方便以后换算法
    return "$".join(
        [
            "scrypt",
            str(_SCRYPT_N),
            str(_SCRYPT_R),
            str(_SCRYPT_P),
            base64.b64encode(salt).decode(),
            base64.b64encode(digest).decode(),
        ]
    )


def verify_password(password: str, stored: str | None) -> bool:
    """明文 vs 库里的哈希串。对不上（或者压根没密码）返回 False。

    compare_digest 而不是 ==：字符串比较会在第一个不同的字符处提前返回，
    理论上能靠响应时间猜出密码。compare_digest 是定长比较，不给这个路子。
    """
    if not stored:
        return False
    try:
        algo, n_s, r_s, p_s, salt_b64, digest_b64 = stored.split("$")
        if algo != "scrypt":
            return False
        digest = hashlib.scrypt(
            password.encode("utf-8"),
            salt=base64.b64decode(salt_b64),
            n=int(n_s), r=int(r_s), p=int(p_s),
            dklen=len(base64.b64decode(digest_b64)),
        )
        return hmac.compare_digest(digest, base64.b64decode(digest_b64))
    except (ValueError, TypeError):
        # 库里那一列被人手改成乱七八糟的字符串 —— 当作"验证不通过"，不抛 500
        return False


# ══════════════════════════════════════════════════════════════════
# 二、登录态（签名 cookie）
# ══════════════════════════════════════════════════════════════════
# 有效期 30 天：本地项目，一个月不打开就得重新登录，够宽松也没到"永久"
TOKEN_MAX_AGE = 30 * 24 * 3600


def _sign(payload: str) -> str:
    """对内容算 HMAC-SHA256，返回十六进制签名。"""
    return hmac.new(
        settings.auth_secret.encode("utf-8"),
        payload.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def make_token(user_id: int, ver: int = 0) -> str:
    """发一张纸条：`<user_id>.<签发时间戳>.<密码版本>.<签名>`。

    - 时间戳管过期（30 天）
    - 版本管"改密码后旧 cookie 作废"：version 就是 users.password_changed_at（没改过是 0）。
      改密码时它变大，用旧版本签发的纸条验不过 —— 不用比时间戳，也就不存在
      "改密码和登录撞在同一秒"的歧义。
    """
    issued_at = int(time.time())
    payload = f"{user_id}.{issued_at}.{ver}"
    return f"{payload}.{_sign(payload)}"


def read_token(token: str | None) -> tuple[int, int, int] | None:
    """验一张纸条，通过就返回 (user_id, 签发时间, 密码版本)，不通过返回 None。

    只验"是不是我们签的、有没有过期"；版本和库里对不对得上由 deps.py 比
    （这里拿不到数据库）。
    """
    if not token:
        return None
    parts = token.split(".")
    if len(parts) != 4:
        return None
    uid_s, issued_s, ver_s, sig = parts
    if not (uid_s.isdigit() and issued_s.isdigit() and ver_s.isdigit()):
        return None
    payload = f"{uid_s}.{issued_s}.{ver_s}"
    if not hmac.compare_digest(sig, _sign(payload)):
        return None
    issued_at = int(issued_s)
    if time.time() - issued_at > TOKEN_MAX_AGE:
        return None
    return int(uid_s), issued_at, int(ver_s)
