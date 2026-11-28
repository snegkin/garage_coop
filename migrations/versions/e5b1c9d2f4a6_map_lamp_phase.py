"""Фаза фонаря на схеме территории (GarageMapObject.phase)

Revision ID: e5b1c9d2f4a6
Revises: d3a8b5c7e9f2
Create Date: 2026-11-28
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "e5b1c9d2f4a6"
down_revision: Union[str, Sequence[str], None] = "d3a8b5c7e9f2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("garage_map_object") as batch:
        batch.add_column(sa.Column("phase", sa.String(1), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("garage_map_object") as batch:
        batch.drop_column("phase")
