"""запросы видео: почасовые части и докачка

parts — JSON почасовых частей запроса (что выгружено, куда), attempts —
неудачных попыток подряд, retry_at — не раньше какого времени (UTC)
пробовать снова после обрыва связи.

Revision ID: c4e8a2f7d1b9
Revises: b8e3f1a5c2d7
Create Date: 2026-12-14 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'c4e8a2f7d1b9'
down_revision: Union[str, Sequence[str], None] = 'b8e3f1a5c2d7'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("dvr_video_request") as batch:
        batch.add_column(sa.Column("parts", sa.Text(), nullable=True))
        batch.add_column(sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"))
        batch.add_column(sa.Column("retry_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("dvr_video_request") as batch:
        batch.drop_column("retry_at")
        batch.drop_column("attempts")
        batch.drop_column("parts")
