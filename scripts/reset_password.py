"""本机重置密码（忘了密码时的唯一出路）。

这个项目没有邮件、没有短信，所以"找回密码"只能落到这里：在本机命令行输入名字
和新密码，直接写库。也正因为这样，它不设任何鉴权 —— 能在这台机器上跑脚本的人
本来就能直接改数据库。别把它当远程接口用。

跑法（在项目根目录）：

    python scripts/reset_password.py --list            # 看有哪些档案
    python scripts/reset_password.py 我                # 回车之后会提示输新密码
    python scripts/reset_password.py 我 mypw123456     # 也可以直接把新密码写在参数里

重置之后：password_changed_at 记成"现在"，之前签发的所有 cookie 立刻作废
（改密码要掉线，忘了密码当然也要）。这个档之前设过密码也不影响，直接覆盖。
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time

from app.core.security import hash_password
from app.infrastructure.database.repositories import user as user_repo
from app.infrastructure.database.session import AsyncSessionLocal, engine


async def main() -> int:
    parser = argparse.ArgumentParser(description="重置某个档案的密码（本机专用）")
    parser.add_argument("name", nargs="?", help="档案名字，比如 我")
    parser.add_argument("password", nargs="?", help="新密码（6–128 位）；不写就交互输入")
    parser.add_argument("--list", action="store_true", help="只列出有哪些档案")
    args = parser.parse_args()

    try:
        async with AsyncSessionLocal() as session:
            if args.list:
                rows = await user_repo.list_users(session)
                for r in rows:
                    print(f"{r['id']}\t{r['name']}\t{'有密码' if r['has_password'] else '没密码'}")
                return 0

            if not args.name:
                parser.print_help()
                return 2

            row = await user_repo.get_user_orm(session, args.name)
            if row is None:
                print(f"没有「{args.name.strip()}」这个档案，先用 --list 看看有哪些")
                return 1

            password = args.password
            if not password:
                # input 只在交互式终端有意义；这里也允许粘贴，不做额外校验
                password = input(f"给「{row.name}」设置的新密码（6–128 位）：").strip()

            if not (6 <= len(password) <= 128):
                print("密码长度要在 6–128 位之间")
                return 1

            await user_repo.set_password(
                session, row, hash_password(password), int(time.time())
            )
            await session.commit()
            print(f"已重置「{row.name}」的密码；旧登录态全部作废，用新密码重新登录")
            return 0
    finally:
        # 三条分支都要走这一步：脚本是独立进程，不显式关池子退出时会报 Event loop is closed
        await engine.dispose()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
