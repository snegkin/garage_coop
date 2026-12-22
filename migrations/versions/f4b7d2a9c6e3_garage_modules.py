"""модули автоматики гаражей и библиотека прошивок

Revision ID: f4b7d2a9c6e3
Revises: e8a3c5d7f1b9
Create Date: 2026-12-22 23:30:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'f4b7d2a9c6e3'
down_revision: Union[str, Sequence[str], None] = 'e8a3c5d7f1b9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "module_firmware",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(length=20), nullable=False),
        sa.Column("version", sa.String(length=20), nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("size", sa.Integer(), nullable=False),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("uploaded_at", sa.DateTime(), nullable=False),
        sa.Column("image", sa.LargeBinary(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_module_firmware")),
        sa.UniqueConstraint("kind", "version", name="uq_module_firmware"),
    )
    op.create_table(
        "garage_module",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("garage_id", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(length=20), nullable=False),
        sa.Column("name", sa.String(length=60), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("pair_code_hash", sa.String(length=64), nullable=True),
        sa.Column("pair_expires_at", sa.DateTime(), nullable=True),
        sa.Column("token_hash", sa.String(length=64), nullable=True),
        sa.Column("uid", sa.String(length=20), nullable=True),
        sa.Column("version", sa.String(length=20), nullable=True),
        sa.Column("config", sa.Text(), nullable=False),
        sa.Column("config_rev", sa.Integer(), server_default="1", nullable=False),
        sa.Column("device_rev", sa.Integer(), server_default="0", nullable=False),
        sa.Column("manual", sa.Text(), nullable=True),
        sa.Column("manual_until", sa.DateTime(), nullable=True),
        sa.Column("state", sa.Text(), nullable=True),
        sa.Column("rssi", sa.Integer(), nullable=True),
        sa.Column("seen_at", sa.DateTime(), nullable=True),
        sa.Column("viewed_at", sa.DateTime(), nullable=True),
        sa.Column("alarms_sent", sa.Text(), nullable=True),
        sa.Column("update_firmware_id", sa.Integer(), nullable=True),
        sa.Column("update_sent", sa.Boolean(), server_default="0", nullable=False),
        sa.Column("update_error", sa.String(length=100), nullable=True),
        sa.ForeignKeyConstraint(["garage_id"], ["garage.id"], ondelete="CASCADE",
                                name=op.f("fk_garage_module_garage_id_garage")),
        sa.ForeignKeyConstraint(["update_firmware_id"], ["module_firmware.id"], ondelete="SET NULL",
                                name=op.f("fk_garage_module_update_firmware_id_module_firmware")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_garage_module")),
    )
    for column in ("garage_id", "pair_code_hash", "token_hash"):
        op.create_index(op.f(f"ix_garage_module_{column}"), "garage_module", [column])


def downgrade() -> None:
    op.drop_table("garage_module")
    op.drop_table("module_firmware")
