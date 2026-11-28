"""Номер контрольного счётчика и фото его показаний (распознавание по фото)

Revision ID: c9f2a6e1d3b7
Revises: b8e4f0d6a2c9
Create Date: 2026-11-28
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "c9f2a6e1d3b7"
down_revision: Union[str, Sequence[str], None] = "b8e4f0d6a2c9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("control_meter") as batch:
        batch.add_column(sa.Column("meter_number", sa.String(50), nullable=True))
    with op.batch_alter_table("meter_photo") as batch:
        batch.add_column(sa.Column("control_meter_id", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("control_reading_id", sa.Integer(), nullable=True))
        batch.create_foreign_key(
            "fk_meter_photo_control_meter_id", "control_meter", ["control_meter_id"], ["id"], ondelete="SET NULL",
        )
        batch.create_foreign_key(
            "fk_meter_photo_control_reading_id", "control_meter_reading", ["control_reading_id"], ["id"],
            ondelete="SET NULL",
        )
        batch.create_index("ix_meter_photo_control_meter_id", ["control_meter_id"])
        batch.create_index("ix_meter_photo_control_reading_id", ["control_reading_id"], unique=True)


def downgrade() -> None:
    with op.batch_alter_table("meter_photo") as batch:
        batch.drop_index("ix_meter_photo_control_reading_id")
        batch.drop_index("ix_meter_photo_control_meter_id")
        batch.drop_constraint("fk_meter_photo_control_reading_id", type_="foreignkey")
        batch.drop_constraint("fk_meter_photo_control_meter_id", type_="foreignkey")
        batch.drop_column("control_reading_id")
        batch.drop_column("control_meter_id")
    with op.batch_alter_table("control_meter") as batch:
        batch.drop_column("meter_number")
