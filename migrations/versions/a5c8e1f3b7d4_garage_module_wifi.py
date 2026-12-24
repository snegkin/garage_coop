"""сети Wi-Fi модулей автоматики

Revision ID: a5c8e1f3b7d4
Revises: f4b7d2a9c6e3
Create Date: 2026-12-24 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'a5c8e1f3b7d4'
down_revision: Union[str, Sequence[str], None] = 'f4b7d2a9c6e3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("garage_module", sa.Column("wifi_rev", sa.Integer(), server_default="0", nullable=False))
    op.add_column("garage_module", sa.Column("wifi_queue_encrypted", sa.Text(), nullable=True))
    op.add_column("garage_module", sa.Column("wifi_state", sa.Text(), nullable=True))


def downgrade() -> None:
    for column in ("wifi_state", "wifi_queue_encrypted", "wifi_rev"):
        op.drop_column("garage_module", column)
