"""заброшенные гаражи

Отметка гаража без хозяина: взносы и налог ему не начисляются, в сводки и
бланки ведомостей он не попадает. Коэффициент начисления и прежние
начисления с оплатами не меняются.

Revision ID: e7b2c9d4a6f1
Revises: d5a9c3e7f1b4
Create Date: 2026-12-19 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'e7b2c9d4a6f1'
down_revision: Union[str, Sequence[str], None] = 'd5a9c3e7f1b4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("garage") as batch:
        batch.add_column(sa.Column("abandoned", sa.Boolean(), nullable=False, server_default="0"))


def downgrade() -> None:
    with op.batch_alter_table("garage") as batch:
        batch.drop_column("abandoned")
