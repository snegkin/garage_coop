"""Технические разделы, убранные человеком из своего меню (User.hidden_sections)

Revision ID: b8e4f0d6a2c9
Revises: a7d3e9c5f1b8
Create Date: 2026-11-28
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "b8e4f0d6a2c9"
down_revision: Union[str, Sequence[str], None] = "a7d3e9c5f1b8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("user") as batch:
        batch.add_column(sa.Column("hidden_sections", sa.String(200), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("user") as batch:
        batch.drop_column("hidden_sections")
