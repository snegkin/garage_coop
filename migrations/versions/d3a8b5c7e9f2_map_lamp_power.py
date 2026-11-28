"""Мощность фонаря на схеме территории (GarageMapObject.power_w)

Revision ID: d3a8b5c7e9f2
Revises: c9f2a6e1d3b7
Create Date: 2026-11-28
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "d3a8b5c7e9f2"
down_revision: Union[str, Sequence[str], None] = "c9f2a6e1d3b7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("garage_map_object") as batch:
        batch.add_column(sa.Column("power_w", sa.Integer(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("garage_map_object") as batch:
        batch.drop_column("power_w")
