"""обмен через Яндекс Диск: подключение кнопкой — ключ продления и срок токена

Revision ID: d4a8b2e6f1c3
Revises: c3f7a1d9e5b2
Create Date: 2026-12-07 20:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'd4a8b2e6f1c3'
down_revision: Union[str, Sequence[str], None] = 'c3f7a1d9e5b2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("disk_exchange_settings") as batch:
        batch.add_column(sa.Column("refresh_encrypted", sa.Text(), nullable=True))
        batch.add_column(sa.Column("expires_at", sa.DateTime(), nullable=True))
        batch.add_column(sa.Column("renew_error", sa.Text(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("disk_exchange_settings") as batch:
        batch.drop_column("renew_error")
        batch.drop_column("expires_at")
        batch.drop_column("refresh_encrypted")
