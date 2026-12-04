"""drop trips.accommodation_level

Revision ID: b1c2d3e4f5a6
Revises: e5a7c1d9b3f4
Create Date: 2026-11-22 12:20:00+08:00

说明：
    住宿这条线整体下线：不再查酒店（`stays.py` 与 accommodation MCP server 已删）、
    前端不再显示「住宿候选」卡片与表单档位。档位偏好是这条线上唯一落库的东西，
    留着没有消费方——用户选了"中端"也没人读，所以一并把列 drop 掉。

    为什么可以直接 drop：
      - 唯一写过它的地方是 trip_repo.create_trip，而它从来只拿默认空串
        （建行程时 payload 里没传这个字段）；
      - 读它的地方只有修订/删景点时的酒店重查，这两处已随代码删除；
      - 库里现存值全是空串，drop 不丢任何用户数据。

    回来怎么办：downgrade 会原样加回一个 NOT NULL 空串列，形状与
    20261121_7d3b9c2e5a10 那次加列的结果一致。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b1c2d3e4f5a6"
down_revision: str | None = "e5a7c1d9b3f4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_column("trips", "accommodation_level")


def downgrade() -> None:
    # 和原来一样：先可空加列，补空串，再收紧 NOT NULL（给已有行留出被填满的窗口）
    op.add_column("trips", sa.Column("accommodation_level", sa.String(length=20), nullable=True))
    op.execute("UPDATE trips SET accommodation_level = '' WHERE accommodation_level IS NULL")
    op.alter_column(
        "trips",
        "accommodation_level",
        existing_type=sa.String(length=20),
        nullable=False,
    )
