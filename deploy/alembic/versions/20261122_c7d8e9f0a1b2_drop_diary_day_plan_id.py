"""drop diary_entries.day_plan_id

Revision ID: c7d8e9f0a1b2
Revises: b1c2d3e4f5a6
Create Date: 2026-11-22 13:10:00+08:00

说明：
    日记不再与"行程的第几天"关联。原来的 day_plan_id 指向 day_plans 主键，
    而日程是整份覆盖的（day_plan.py 的 save_days 先 DELETE 再 INSERT，
    改一次行程 day_plans 就换一批 id），改完日记就会指向不存在的行。
    日记只做"单纯记录"：挂在哪趟旅行（trip_id）、什么时候、在哪就够了。

    为什么可以直接 drop：
      - diary_entries 当前 0 行、diary_photos 0 行，不丢任何用户数据；
      - 写它的只有 diary_repo.create_entry（入参可选，从未被上层传过值）；
      - 读它的只有 diary_repo._entry_to_dict 的 day_plan_id 键，已随代码删除。

    外键名（MySQL 自动生成的 diary_entries_ibfk_1）在这里现查，不硬编码：
    换一套库、换一台机器，自动编号可能不是 1。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c7d8e9f0a1b2"
down_revision: str | None = "b1c2d3e4f5a6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _foreign_key_name() -> str | None:
    """查出 diary_entries.day_plan_id 上那条外键的名字（没有就返回 None）。"""
    row = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT constraint_name FROM information_schema.key_column_usage "
                "WHERE table_schema = DATABASE() AND table_name = 'diary_entries' "
                "AND column_name = 'day_plan_id' AND referenced_table_name IS NOT NULL"
            )
        )
        .scalar()
    )
    return str(row) if row else None


def upgrade() -> None:
    fk = _foreign_key_name()
    if fk:
        # MySQL 拒绝删除"还被外键引用"的列，所以先拆外键、再删索引、最后删列
        op.execute(f"ALTER TABLE diary_entries DROP FOREIGN KEY `{fk}`")
    op.drop_index("ix_diary_entries_day_plan_id", table_name="diary_entries")
    op.drop_column("diary_entries", "day_plan_id")


def downgrade() -> None:
    # 原形状：可空整数列 + 单列索引 + ON DELETE SET NULL 的外键（名字交给 MySQL 自动生成）
    op.add_column("diary_entries", sa.Column("day_plan_id", sa.Integer(), nullable=True))
    op.create_index("ix_diary_entries_day_plan_id", "diary_entries", ["day_plan_id"], unique=False)
    op.execute(
        "ALTER TABLE diary_entries ADD FOREIGN KEY (day_plan_id) "
        "REFERENCES day_plans (id) ON DELETE SET NULL"
    )
