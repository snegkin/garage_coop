"""остаток средств на начало года в годовом отчёте

Revision ID: e8a3c5d7f1b9
Revises: d7f2b9c4e1a6
Create Date: 2026-12-22 22:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'e8a3c5d7f1b9'
down_revision: Union[str, Sequence[str], None] = 'd7f2b9c4e1a6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("annual_report") as batch:
        batch.add_column(sa.Column("opening_balance", sa.Numeric(14, 2), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("annual_report") as batch:
        batch.drop_column("opening_balance")
