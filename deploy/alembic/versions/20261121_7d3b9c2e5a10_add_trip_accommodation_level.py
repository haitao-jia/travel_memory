"""add trip accommodation_level

Revision ID: 7d3b9c2e5a10
Revises: 1fff9f1fe182
Create Date: 2026-11-21 11:40:00+08:00

说明：
    给 trips 加"住宿档位偏好"。以前只有表单里能选，落库时被丢掉，于是：
      - 生成时按用户选的档位查酒店（正确）
      - 修订时从库里读需求，档位恒为空 → 变成"不限档位"（酒店全换了一批）

    为什么不是 NOT NULL 直接加：MySQL 不允许"给已有数据的表加 NOT NULL 且无 DEFAULT 的列"。
    这里照样分三步：可空加列 → 老行补空串 → 收紧成 NOT NULL。
    老行程补空串是正确语义：它们本来就没记录档位，等于"不限"。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "7d3b9c2e5a10"
down_revision: str | None = "1fff9f1fe182"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("trips", sa.Column("accommodation_level", sa.String(length=20), nullable=True))
    op.execute("UPDATE trips SET accommodation_level = '' WHERE accommodation_level IS NULL")
    op.alter_column(
        "trips",
        "accommodation_level",
        existing_type=sa.String(length=20),
        nullable=False,
    )


def downgrade() -> None:
    op.drop_column("trips", "accommodation_level")
