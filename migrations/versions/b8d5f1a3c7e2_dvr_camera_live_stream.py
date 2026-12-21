"""номер потока камеры для живого видео на сайте

До сих пор живое видео всегда шло дополнительным потоком 1 — он и остаётся
значением по умолчанию.

Revision ID: b8d5f1a3c7e2
Revises: a6c4e8b2d9f3
Create Date: 2026-12-21 18:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'b8d5f1a3c7e2'
down_revision: Union[str, Sequence[str], None] = 'a6c4e8b2d9f3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("dvr_camera") as batch:
        batch.add_column(sa.Column("live_stream", sa.Integer(), nullable=False, server_default="1"))


def downgrade() -> None:
    with op.batch_alter_table("dvr_camera") as batch:
        batch.drop_column("live_stream")
