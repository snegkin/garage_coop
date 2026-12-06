"""старшие по гаражам и охват списков

Старший отвечает за часть гаражей (ряд) — его списки гаражей и людей по
умолчанию показывают только их (app/supervisors.py).

Revision ID: f3c8d5b1a2e6
Revises: e2b7c4a9f0d1
Create Date: 2026-12-06 20:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'f3c8d5b1a2e6'
down_revision: Union[str, Sequence[str], None] = 'e2b7c4a9f0d1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "garage_supervisor",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("person_id", sa.Integer(), sa.ForeignKey("person.id", ondelete="CASCADE"), nullable=False),
        sa.Column("garage_id", sa.Integer(), sa.ForeignKey("garage.id", ondelete="CASCADE"), nullable=False),
        sa.UniqueConstraint("person_id", "garage_id", name="uq_garage_supervisor"),
    )
    op.create_index("ix_garage_supervisor_person_id", "garage_supervisor", ["person_id"])
    op.create_index("ix_garage_supervisor_garage_id", "garage_supervisor", ["garage_id"])
    with op.batch_alter_table("user") as batch:
        batch.add_column(sa.Column("garages_scope", sa.String(10), nullable=True))
        batch.add_column(sa.Column("persons_scope", sa.String(10), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("user") as batch:
        batch.drop_column("persons_scope")
        batch.drop_column("garages_scope")
    op.drop_index("ix_garage_supervisor_garage_id", "garage_supervisor")
    op.drop_index("ix_garage_supervisor_person_id", "garage_supervisor")
    op.drop_table("garage_supervisor")
