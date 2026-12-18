"""кооператив: старшие по гаражам с правами председателя

Revision ID: b8e4d1f7c3a2
Revises: a4d6f2c8e1b3
Create Date: 2026-12-18 14:30:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'b8e4d1f7c3a2'
down_revision: Union[str, Sequence[str], None] = 'a4d6f2c8e1b3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("cooperative") as batch:
        batch.add_column(sa.Column("supervisors_full_access", sa.Boolean(), nullable=False, server_default="0"))


def downgrade() -> None:
    with op.batch_alter_table("cooperative") as batch:
        batch.drop_column("supervisors_full_access")
