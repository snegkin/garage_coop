"""Смета года: сумма, которую покрывает остаток прошлого года

Revision ID: c4e9a2b7d1f8
Revises: b3d8f1a6c9e2
Create Date: 2027-01-01 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'c4e9a2b7d1f8'
down_revision: Union[str, Sequence[str], None] = 'b3d8f1a6c9e2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "budget_year",
        sa.Column("year", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("carryover", sa.Numeric(14, 2), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("budget_year")
