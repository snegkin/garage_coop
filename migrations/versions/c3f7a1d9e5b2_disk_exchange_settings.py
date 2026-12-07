"""обмен режима белых списков через Яндекс Диск: настройки (токен, итог опроса)

Revision ID: c3f7a1d9e5b2
Revises: b8e4c2f7a9d1
Create Date: 2026-12-07 18:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'c3f7a1d9e5b2'
down_revision: Union[str, Sequence[str], None] = 'b8e4c2f7a9d1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "disk_exchange_settings",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("token_encrypted", sa.Text(), nullable=True),
        sa.Column("last_polled_at", sa.DateTime(), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("last_file_at", sa.DateTime(), nullable=True),
        sa.Column("files_received", sa.Integer(), server_default="0", nullable=False),
    )


def downgrade() -> None:
    op.drop_table("disk_exchange_settings")
