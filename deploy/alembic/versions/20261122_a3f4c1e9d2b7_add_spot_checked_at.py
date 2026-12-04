"""add spot checked_at

Revision ID: a3f4c1e9d2b7
Revises: c7d8e9f0a1b2
Create Date: 2026-11-22 15:20:00+08:00

说明：
    给 spots 加"打卡时间"。空 = 还没去；有值 = 用户在这一刻点过"打卡完成"。

    为什么是可空时间戳而不是布尔 is_checked：
      - 和 trips.confirmed_at 同一口径，两处不用两套约定；
      - 时间点本身有用（"这趟哪几天真的走了"），布尔位想要这份信息还得再迁移；
      - 只有"打 / 没打"两态，空/非空就是状态，不用枚举也不用 CHECK。

    注意它与 confirmed_at 的差别：confirmed_at 有值会让行程冻结（删/加景点 409），
    checked_at 不冻结任何东西，草稿和已确认的行程都能打卡。

    这一列可空，不需要"可空加列 → 补默认值 → 收紧 NOT NULL"三步走。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a3f4c1e9d2b7"
down_revision: str | None = "c7d8e9f0a1b2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("spots", sa.Column("checked_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    op.drop_column("spots", "checked_at")
