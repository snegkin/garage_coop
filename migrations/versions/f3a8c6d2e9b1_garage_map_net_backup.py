"""Схема территории: копии настроек OpenWrt по ssh (app/net_backup.py)

У объекта: net_backup (ключ сайта стоит на устройстве), firmware,
backup_forward (к кому ключ пускает дальше), время проверки, удачной
копии и ошибка. У файла объекта: auto, content_hash, changes.

Revision ID: f3a8c6d2e9b1
Revises: b8e2d4f6a1c3
Create Date: 2026-11-30 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'f3a8c6d2e9b1'
down_revision: Union[str, Sequence[str], None] = 'b8e2d4f6a1c3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('garage_map_object', schema=None) as batch_op:
        batch_op.add_column(sa.Column('net_backup', sa.Boolean(), server_default='0', nullable=False))
        batch_op.add_column(sa.Column('firmware', sa.String(length=100), nullable=True))
        batch_op.add_column(sa.Column('backup_forward', sa.String(length=500), nullable=True))
        batch_op.add_column(sa.Column('backup_checked_at', sa.DateTime(), nullable=True))
        batch_op.add_column(sa.Column('backup_ok_at', sa.DateTime(), nullable=True))
        batch_op.add_column(sa.Column('backup_error', sa.Text(), nullable=True))
    with op.batch_alter_table('garage_map_object_file', schema=None) as batch_op:
        batch_op.add_column(sa.Column('auto', sa.Boolean(), server_default='0', nullable=False))
        batch_op.add_column(sa.Column('content_hash', sa.String(length=64), nullable=True))
        batch_op.add_column(sa.Column('changes', sa.Text(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('garage_map_object_file', schema=None) as batch_op:
        for col in ('changes', 'content_hash', 'auto'):
            batch_op.drop_column(col)
    with op.batch_alter_table('garage_map_object', schema=None) as batch_op:
        for col in ('backup_error', 'backup_ok_at', 'backup_checked_at', 'backup_forward', 'firmware', 'net_backup'):
            batch_op.drop_column(col)
