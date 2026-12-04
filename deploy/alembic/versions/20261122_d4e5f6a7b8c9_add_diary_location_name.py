"""add diary location_name

Revision ID: d4e5f6a7b8c9
Revises: a3f4c1e9d2b7
Create Date: 2026-11-22 15:25:00+08:00

说明：
    给 diary_entries 加"具体地点名"。

    原先表里只有 location_city（城市）和 location_lat/lng（坐标），
    没法存用户在记录页选的那个地名（「沙面岛」「西堤码头」）。
    前端卡片上的 📍 显示的就是这个地名，地图弹层也靠它反查位置，
    所以补一列，和坐标一样可空语义（空串 = 这一条没记具体地点）。

    为什么不塞进 tags：tags 是"标签"（美食 / 人文这种分类），
    地点是"事实"，两者混在一列以后要按地点过滤就得字符串前缀匹配，
    既查不准也没法建索引。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d4e5f6a7b8c9"
down_revision: str | None = "a3f4c1e9d2b7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # NOT NULL 列 + server_default=""：老行直接补空串，不用三步走
    op.add_column(
        "diary_entries",
        sa.Column("location_name", sa.String(100), nullable=False, server_default=""),
    )


def downgrade() -> None:
    op.drop_column("diary_entries", "location_name")
