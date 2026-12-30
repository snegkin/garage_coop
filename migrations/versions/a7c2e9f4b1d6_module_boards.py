"""Автоматика гаражей: разные платы — у модуля и у прошивки

Revision ID: a7c2e9f4b1d6
Revises: e4b9a6d2f8c3
Create Date: 2026-12-30 22:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'a7c2e9f4b1d6'
down_revision: Union[str, Sequence[str], None] = 'e4b9a6d2f8c3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("garage_module", sa.Column("board", sa.String(length=20), nullable=False, server_default="s2mini"))
    with op.batch_alter_table("module_firmware") as batch:
        batch.add_column(sa.Column("board", sa.String(length=20), nullable=False, server_default="s2mini"))
        batch.drop_constraint("uq_module_firmware", type_="unique")
        batch.create_unique_constraint("uq_module_firmware", ["kind", "board", "version"])


def downgrade() -> None:
    op.execute("DELETE FROM module_firmware WHERE board != 's2mini'")
    with op.batch_alter_table("module_firmware") as batch:
        batch.drop_constraint("uq_module_firmware", type_="unique")
        batch.create_unique_constraint("uq_module_firmware", ["kind", "version"])
        batch.drop_column("board")
    op.drop_column("garage_module", "board")
