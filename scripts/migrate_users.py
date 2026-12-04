"""一次性迁移：给项目加上「多用户」的地基。

做五件事，顺序不能乱：

    ① 建 users 表（id / name / created_at），name 唯一
    ② 如果表里一个人都没有，插一个默认用户「我」—— 存量数据全归他
    ③ 给 trips / diary_entries 各加 user_id 列：先可空 → 回填成默认用户
       → 改成 NOT NULL → 加外键 → 加索引
    ④ 给 users 加 password_hash 列（可空：老档案本来就没有密码，登录是后加的功能）
    ⑤ 给 users 加 password_changed_at 列（秒级 unix 时间；改密码后作废旧登录态用）

为什么先加"可空"再加约束：MySQL 不允许"给一张已经有 NULL 的表直接加 NOT NULL"，
只能先加列（允许空）→ UPDATE 填满 → 再 MODIFY 成 NOT NULL。
分三步做，中途任何一步失败都不会留下"一半 NULL、一半非空"的坏列。

为什么用脚本而不是 Alembic：项目一直没有迁移框架（表是建库时直接建的），
为了这一列去引入整套 Alembic（env.py、versions、revision 链）对当前规模太重。
脚本里每一步都先查 information_schema，**可以重复跑**，跑第二遍不会重复加列。

跑法（在项目根目录）：
    python scripts/migrate_users.py
"""

from __future__ import annotations

import asyncio

from sqlalchemy import text

from app.infrastructure.database.session import AsyncSessionLocal, engine

DEFAULT_USER_NAME = "我"

# 要加 user_id 的两张表（day_plans / spots / diary_photos 不用：
# 它们靠父表级联，自己没有"归属"这一说，加了只会多一份可能不一致的冗余）
TABLES = ["trips", "diary_entries"]


async def _columns(session, table: str) -> set[str]:
    """这张表现在有哪些列（用来判断"加过了没有"）。"""
    sql = text(
        """
        SELECT column_name
        FROM information_schema.columns
        WHERE table_schema = DATABASE() AND table_name = :t
        """
    )
    rows = (await session.execute(sql, {"t": table})).scalars().all()
    return set(rows)


async def _has_fk(session, table: str, name: str) -> bool:
    sql = text(
        """
        SELECT COUNT(*)
        FROM information_schema.table_constraints
        WHERE table_schema = DATABASE() AND table_name = :t
          AND constraint_name = :n AND constraint_type = 'FOREIGN KEY'
        """
    )
    return bool((await session.execute(sql, {"t": table, "n": name})).scalar())


async def _has_index(session, table: str, name: str) -> bool:
    sql = text(
        """
        SELECT COUNT(DISTINCT index_name)
        FROM information_schema.statistics
        WHERE table_schema = DATABASE() AND table_name = :t AND index_name = :n
        """
    )
    return bool((await session.execute(sql, {"t": table, "n": name})).scalar())


async def _column_nullable(session, table: str, column: str) -> bool:
    sql = text(
        """
        SELECT is_nullable
        FROM information_schema.columns
        WHERE table_schema = DATABASE() AND table_name = :t AND column_name = :c
        """
    )
    return (await session.execute(sql, {"t": table, "c": column})).scalar() == "YES"


async def main() -> None:
    async with AsyncSessionLocal() as session:
        # ── ① users 表 ──
        await session.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id INT NOT NULL AUTO_INCREMENT,
                    name VARCHAR(50) NOT NULL,
                    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (id),
                    UNIQUE KEY uq_users_name (name)
                ) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4
                """
            )
        )
        print("① users 表就绪")

        # ── ② 默认用户 ──
        default_id = (
            await session.execute(
                text("SELECT id FROM users WHERE name = :n"), {"n": DEFAULT_USER_NAME}
            )
        ).scalar()
        if default_id is None:
            await session.execute(
                text("INSERT INTO users (name) VALUES (:n)"), {"n": DEFAULT_USER_NAME}
            )
            default_id = (
                await session.execute(
                    text("SELECT id FROM users WHERE name = :n"), {"n": DEFAULT_USER_NAME}
                )
            ).scalar()
            print(f"② 新建默认用户「{DEFAULT_USER_NAME}」 id={default_id}")
        else:
            print(f"② 默认用户「{DEFAULT_USER_NAME}」已存在 id={default_id}")

        # ── ③ 两张表加列 ──
        for table in TABLES:
            cols = await _columns(session, table)
            if "user_id" not in cols:
                await session.execute(text(f"ALTER TABLE {table} ADD COLUMN user_id INT NULL"))
                print(f"③ {table}: 加了 user_id 列（先可空）")

            # 回填：只补 NULL，不会覆盖已经分好的归属（重复跑也安全）
            filled = (
                await session.execute(
                    text(f"UPDATE {table} SET user_id = :u WHERE user_id IS NULL"),
                    {"u": default_id},
                )
            ).rowcount
            if filled:
                print(f"    {table}: 回填 {filled} 行 → user_id={default_id}")

            if await _column_nullable(session, table, "user_id"):
                await session.execute(
                    text(f"ALTER TABLE {table} MODIFY COLUMN user_id INT NOT NULL")
                )
                print(f"    {table}: user_id 改成 NOT NULL")

            fk = f"fk_{table}_user"
            if not await _has_fk(session, table, fk):
                await session.execute(
                    text(
                        f"ALTER TABLE {table} ADD CONSTRAINT {fk} "
                        "FOREIGN KEY (user_id) REFERENCES users (id)"
                    )
                )
                print(f"    {table}: 外键 {fk} 就绪")

            ix = f"ix_{table}_user_id"
            if not await _has_index(session, table, ix):
                await session.execute(
                    text(f"ALTER TABLE {table} ADD INDEX {ix} (user_id)")
                )
                print(f"    {table}: 索引 {ix} 就绪")

        await session.commit()

        # ── ④ 登录用的密码列（可空：老档案没密码也照旧能进） ──
        if "password_hash" not in await _columns(session, "users"):
            await session.execute(
                text("ALTER TABLE users ADD COLUMN password_hash VARCHAR(255) NULL")
            )
            print("④ users: 加了 password_hash 列（可空）")
        else:
            print("④ users: password_hash 已存在")

        # ── ⑤ 密码改动时间（秒级 unix 时间；改密码后作废旧登录态要用） ──
        if "password_changed_at" not in await _columns(session, "users"):
            await session.execute(
                text("ALTER TABLE users ADD COLUMN password_changed_at INT NULL")
            )
            print("⑤ users: 加了 password_changed_at 列（可空 = 没改过）")
        else:
            print("⑤ users: password_changed_at 已存在")
        await session.commit()

        # ── ⑥ 昵称 / 头像（都可空：没有就显示登录名和首字圆） ──
        cols = await _columns(session, "users")
        if "nickname" not in cols:
            await session.execute(
                text("ALTER TABLE users ADD COLUMN nickname VARCHAR(50) NULL")
            )
            print("⑥ users: 加了 nickname 列（可空）")
        else:
            print("⑥ users: nickname 已存在")
        if "avatar_key" not in cols:
            await session.execute(
                text("ALTER TABLE users ADD COLUMN avatar_key VARCHAR(200) NULL")
            )
            print("⑥ users: 加了 avatar_key 列（可空，存 MinIO 对象 key）")
        else:
            print("⑥ users: avatar_key 已存在")
        await session.commit()

        # ── 收尾报告 ──
        for table in TABLES:
            n = (await session.execute(text(f"SELECT COUNT(*) FROM {table}"))).scalar()
            un = (
                await session.execute(
                    text(f"SELECT COUNT(*) FROM {table} WHERE user_id IS NULL")
                )
            ).scalar()
            print(f"核对 {table}: 共 {n} 行，其中 user_id 为空 {un} 行")

    # 脚本是一次性进程：显式关掉连接池，免得脚本结束时驱动还在回收连接（会报 Event loop closed）
    await engine.dispose()
    print("迁移完成")


if __name__ == "__main__":
    asyncio.run(main())
