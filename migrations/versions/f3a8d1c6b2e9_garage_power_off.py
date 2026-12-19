"""гаражи, отключённые от сети

Отметка гаража: взносы (кроме земельного налога) не начисляются, показания не
принимаются; счётчик и прошлые начисления остаются.

Revision ID: f3a8d1c6b2e9
Revises: e7b2c9d4a6f1
Create Date: 2026-12-19 16:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'f3a8d1c6b2e9'
down_revision: Union[str, Sequence[str], None] = 'e7b2c9d4a6f1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("garage") as batch:
        batch.add_column(sa.Column("power_off", sa.Boolean(), nullable=False, server_default="0"))


def downgrade() -> None:
    with op.batch_alter_table("garage") as batch:
        batch.drop_column("power_off")
