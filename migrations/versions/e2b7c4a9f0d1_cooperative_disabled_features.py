"""кооператив: отключённые разделы сайта

Администратор отключает разделы, которые кооперативу не нужны
(app/features.py). Пусто — включено всё.

Revision ID: e2b7c4a9f0d1
Revises: d8a3e6f1b2c4
Create Date: 2026-12-06 18:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'e2b7c4a9f0d1'
down_revision: Union[str, Sequence[str], None] = 'd8a3e6f1b2c4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("cooperative") as batch:
        batch.add_column(sa.Column("disabled_features", sa.String(500), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("cooperative") as batch:
        batch.drop_column("disabled_features")
