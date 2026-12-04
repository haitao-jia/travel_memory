"""drop trip budget columns

Revision ID: d9e4f2a1b7c3
Revises: 607bf712e661
Create Date: 2026-11-17 18:30:00.000000+08:00

说明：
    预算模块整体下线（用户明确不做预算），trips 表里的两个金额列一并删除。
    这两列是 init 迁移建出来的 NOT NULL 列，代码侧已经不再读写，
    删列不会丢任何还在用的数据。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'd9e4f2a1b7c3'
down_revision: str | None = '607bf712e661'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """删掉两列预算。"""
    op.drop_column('trips', 'budget_total')
    op.drop_column('trips', 'budget_per_person')


def downgrade() -> None:
    """加回两列。

    加 NOT NULL 列必须带 server_default：表里已经有行，没有默认值 ALTER 会直接失败。
    这里给 0，和当初代码里的默认值一致。
    """
    op.add_column(
        'trips',
        sa.Column(
            'budget_total',
            sa.Numeric(precision=10, scale=2),
            nullable=False,
            server_default='0',
        ),
    )
    op.add_column(
        'trips',
        sa.Column(
            'budget_per_person',
            sa.Numeric(precision=10, scale=2),
            nullable=False,
            server_default='0',
        ),
    )
