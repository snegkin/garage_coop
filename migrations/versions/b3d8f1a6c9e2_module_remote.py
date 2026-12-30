"""Автоматика гаражей: пульт — кнопки с кодами и команды модулю

Revision ID: b3d8f1a6c9e2
Revises: a7c2e9f4b1d6
Create Date: 2026-12-30 23:30:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'b3d8f1a6c9e2'
down_revision: Union[str, Sequence[str], None] = 'a7c2e9f4b1d6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("garage_module", sa.Column("command_error", sa.String(length=20), nullable=True))
    op.create_table(
        "module_button",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("module_id", sa.Integer(), sa.ForeignKey("garage_module.id", ondelete="CASCADE"), nullable=False),
        sa.Column("device", sa.String(length=40), nullable=False),
        sa.Column("name", sa.String(length=40), nullable=False),
        sa.Column("code", sa.Text(), nullable=True),
    )
    op.create_index("ix_module_button_module_id", "module_button", ["module_id"])
    op.create_table(
        "module_command",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("module_id", sa.Integer(), sa.ForeignKey("garage_module.id", ondelete="CASCADE"), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("op", sa.String(length=10), nullable=False),
        sa.Column("button_id", sa.Integer(), sa.ForeignKey("module_button.id", ondelete="CASCADE"), nullable=True),
        sa.Column("key", sa.String(length=20), nullable=True),
        sqlite_autoincrement=True,
    )
    op.create_index("ix_module_command_module_id", "module_command", ["module_id"])


def downgrade() -> None:
    op.drop_table("module_command")
    op.drop_table("module_button")
    op.drop_column("garage_module", "command_error")
