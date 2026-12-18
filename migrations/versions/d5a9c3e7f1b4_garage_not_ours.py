"""гаражи не нашего кооператива

Отметка гаража, который есть в реестре и на схеме, но кооперативу не
принадлежит: проверка старших по гаражам о нём не напоминает.

Revision ID: d5a9c3e7f1b4
Revises: b8e4d1f7c3a2
Create Date: 2026-12-18 23:30:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'd5a9c3e7f1b4'
down_revision: Union[str, Sequence[str], None] = 'b8e4d1f7c3a2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("garage") as batch:
        batch.add_column(sa.Column("not_ours", sa.Boolean(), nullable=False, server_default="0"))


def downgrade() -> None:
    with op.batch_alter_table("garage") as batch:
        batch.drop_column("not_ours")
