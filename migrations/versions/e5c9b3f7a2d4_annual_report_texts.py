"""годовой отчёт председателя: слово председателя, линия развития,
обоснования разделов сметы

Revision ID: e5c9b3f7a2d4
Revises: d4a8b2e6f1c3
Create Date: 2026-12-12 18:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'e5c9b3f7a2d4'
down_revision: Union[str, Sequence[str], None] = 'd4a8b2e6f1c3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("annual_report") as batch:
        batch.add_column(sa.Column("summary_text", sa.Text(), nullable=True))
        batch.add_column(sa.Column("development_text", sa.Text(), nullable=True))
    with op.batch_alter_table("budget_section") as batch:
        batch.add_column(sa.Column("note", sa.Text(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("budget_section") as batch:
        batch.drop_column("note")
    with op.batch_alter_table("annual_report") as batch:
        batch.drop_column("development_text")
        batch.drop_column("summary_text")
