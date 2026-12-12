"""годовой отчёт: статус (черновик → правление → утверждён), снимок сметы
при утверждении, отчёт без собрания

Revision ID: f6d1a4c8b3e5
Revises: e5c9b3f7a2d4
Create Date: 2026-12-12 20:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'f6d1a4c8b3e5'
down_revision: Union[str, Sequence[str], None] = 'e5c9b3f7a2d4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("annual_report") as batch:
        batch.add_column(sa.Column("status", sa.String(16), nullable=False, server_default="draft"))
        batch.add_column(sa.Column("approved_on", sa.Date(), nullable=True))
        batch.add_column(sa.Column("snapshot", sa.Text(), nullable=True))
        batch.alter_column("meeting_id", existing_type=sa.Integer(), nullable=True)
    # Уже составленные отчёты: смета утверждена — утверждён (без снимка:
    # показывается живая смета, как раньше), иначе — у правления (их уже
    # видели все члены, прятать в черновик незачем).
    op.execute("UPDATE annual_report SET status = CASE WHEN budget_approved THEN 'approved' ELSE 'board' END")


def downgrade() -> None:
    with op.batch_alter_table("annual_report") as batch:
        batch.drop_column("snapshot")
        batch.drop_column("approved_on")
        batch.drop_column("status")
