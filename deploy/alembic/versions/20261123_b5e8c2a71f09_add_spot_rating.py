"""add spot rating

Revision ID: b5e8c2a71f09
Revises: f1a2b3c4d5e6
Create Date: 2026-11-23 15:40:00+08:00

说明：
    给 spots 加"口碑分"（高德 business.rating，5 分制）。

    为什么现在加：
      rating 之前只在取数阶段用于排序截断，落到 SpotDict 就丢了。
      模型挑点时看不到评分，只能凭风格贴合和距离猜；修订阶段更糟 ——
      从库里读出来的老景点没有评分，只有现场新查的候选有，
      同一个提示词里两种信息密度，挑点会系统性偏向新候选。

    为什么 nullable=False + server_default="0"：
      0 的语义是"高德没给这个点的评分"，不是"评分为 0 分"（高德最低也在 1 分以上）。
      给老数据直接填 0，不用"可空加列 → 回填 → 收紧 NOT NULL"三步走。
      提示词侧已经写明"没有 rating 字段 = 未知，不要当成 0 分排除"。

    为什么 Float 而不是 Numeric：
      一位小数的分数不需要精确十进制，也省掉 Decimal → float 的转换。

    历史数据不回填：这些行程生成时 rating 还没入库，没有任何可靠来源可以补。
    它们读出后是 0（未知），和"高德没给分"的处理完全一致。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b5e8c2a71f09"
down_revision: str | None = "f1a2b3c4d5e6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "spots",
        sa.Column("rating", sa.Float(), nullable=False, server_default="0"),
    )


def downgrade() -> None:
    op.drop_column("spots", "rating")
