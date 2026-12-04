"""${message}

Revision ID: ${up_revision}
Revises: ${down_revision | comma,n}
Create Date: ${create_date}

说明：
    这个文件由 `alembic revision --autogenerate` 自动生成，是"一页地图"。
    upgrade()    = 往前走这一步要做什么（建表 / 加列 / 改类型）
    downgrade()  = 退回去要做什么（删表 / 删列 / 改回原类型）
    自动生成的内容请人工过一遍再执行 —— alembic 只能看出"结构差异"，
    看不出"数据要不要跟着搬"（比如给已有数据加一列 NOT NULL 需要先设默认值）。
"""

from collections.abc import Sequence

import sqlalchemy as sa  # noqa: F401 —— 自动生成的脚本不一定用到它，留着方便手工补列类型
from alembic import op
${imports if imports else ""}

# revision identifiers, used by Alembic.
revision: str = ${repr(up_revision)}
down_revision: str | None = ${repr(down_revision)}
branch_labels: str | Sequence[str] | None = ${repr(branch_labels)}
depends_on: str | Sequence[str] | None = ${repr(depends_on)}


def upgrade() -> None:
    ${upgrades if upgrades else "pass"}


def downgrade() -> None:
    ${downgrades if downgrades else "pass"}
