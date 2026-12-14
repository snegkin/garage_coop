"""траты вне сметы на последующее одобрение собранием

Revision ID: d5f1a3c9e2b7
Revises: c4e8a2f7d1b9
Create Date: 2026-12-14 15:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'd5f1a3c9e2b7'
down_revision: Union[str, Sequence[str], None] = 'c4e8a2f7d1b9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("expense") as batch:
        batch.add_column(sa.Column("retro_approval", sa.Boolean(), nullable=False, server_default=sa.text("0")))


def downgrade() -> None:
    with op.batch_alter_table("expense") as batch:
        batch.drop_column("retro_approval")
