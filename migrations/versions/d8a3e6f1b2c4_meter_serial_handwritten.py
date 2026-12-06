"""счётчик: номер написан от руки

На старых счётчиках номер написан от руки — распознавание по фото
(app/meter_photos.py) его не ищет и не сверяет.

Revision ID: d8a3e6f1b2c4
Revises: c5f1a8e3d2b7
Create Date: 2026-12-06 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'd8a3e6f1b2c4'
down_revision: Union[str, Sequence[str], None] = 'c5f1a8e3d2b7'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("electricity_meter") as batch:
        batch.add_column(sa.Column("serial_handwritten", sa.Boolean(), nullable=False, server_default="0"))


def downgrade() -> None:
    with op.batch_alter_table("electricity_meter") as batch:
        batch.drop_column("serial_handwritten")
