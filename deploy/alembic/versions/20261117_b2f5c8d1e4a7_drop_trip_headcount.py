"""drop trips.headcount

Revision ID: b2f5c8d1e4a7
Revises: d9e4f2a1b7c3
Create Date: 2026-11-17 19:50:00.000000+08:00

说明：
    预算模块下线后，"人数"失去唯一的消费方（人均花费 / 总花费），
    这条字段此后不再参与任何排程判断（agent 里只用它打日志）。
    用户明确要求去掉这个值，所以前后端、抽槽 prompt、DB 列一起删。
    代码侧已同步停止读写，删列不丢仍在使用的数据。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'b2f5c8d1e4a7'
down_revision: str | None = 'd9e4f2a1b7c3'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """删掉人数列。"""
    op.drop_column('trips', 'headcount')


def downgrade() -> None:
    """加回人数列。

    加 NOT NULL 列必须带 server_default：表里已有行，没默认值的 ALTER 会失败。
    """
    op.add_column(
        'trips',
        sa.Column(
            'headcount',
            sa.SmallInteger(),
            nullable=False,
            server_default='1',
        ),
    )
