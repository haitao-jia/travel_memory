"""allow diary_entries.trip_id null

Revision ID: f1a2b3c4d5e6
Revises: d4e5f6a7b8c9
Create Date: 2026-11-22 16:10:00+08:00

说明：
    放开 diary_entries.trip_id 的非空约束，让游迹可以"不挂任何行程"。

    为什么需要：
      用户想把以前的旅行、或者跟计划无关的随手记也收进同一份档案。
      这类记录本来就没有对应的 trip，硬塞一个假 trip_id 会污染行程列表、统计和地图。

    为什么不改成另一张表：
      展示链路（游迹流、单条页、删除、照片）完全一样，只是"属于哪趟"这一列可以为空。
      拆表会让上面每条链路都出现两套分支，得不偿失。

    外键保留（ondelete CASCADE）：挂行程的记录仍然随行程一起删；NULL 不受影响。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "f1a2b3c4d5e6"
down_revision: str | None = "d4e5f6a7b8c9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.alter_column(
        "diary_entries",
        "trip_id",
        existing_type=sa.Integer(),
        nullable=True,
    )


def downgrade() -> None:
    # 回滚前要先把"不挂行程"的记录处理掉，否则收紧 NOT NULL 会失败
    op.execute("DELETE FROM diary_entries WHERE trip_id IS NULL")
    op.alter_column(
        "diary_entries",
        "trip_id",
        existing_type=sa.Integer(),
        nullable=False,
    )
