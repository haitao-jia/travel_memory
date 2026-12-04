"""add trip confirmed_at

Revision ID: e5a7c1d9b3f4
Revises: 7d3b9c2e5a10
Create Date: 2026-11-22 10:00:00+08:00

说明：
    给 trips 加"确认时间"。空 = 草稿（生成完还没定下来，可以继续修订、删景点）；
    有值 = 用户点过"确认并保存这版"，此后这趟行程冻结，修订与删景点都会被拒。

    为什么不加 status 字符串列：
      - 确认只有"没确认 / 确认了"两态，一个可空时间戳就够；
      - 顺带记下"什么时候确认的"，将来行程列表可以直接显示；
      - 不用维护枚举，也不用写 CHECK 约束。

    这一列可空，所以不需要像 accommodation_level 那样"可空加列 → 补默认值 → 收紧
    NOT NULL"三步走（那三步是为了绕开"给已有数据的表加 NOT NULL 且无 DEFAULT 列"）。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e5a7c1d9b3f4"
down_revision: str | None = "7d3b9c2e5a10"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("trips", sa.Column("confirmed_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    op.drop_column("trips", "confirmed_at")
