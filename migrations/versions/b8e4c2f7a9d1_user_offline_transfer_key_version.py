"""учётная запись: ключ обмена с телефоном вычисляется, хранится только версия

Ключ шифрования файлов обмена (app/offline_transfer.py) теперь выводится из
ключа шифрования секретов сайта, id пользователя и версии; прежние
случайные ключи (offline_transfer_key) больше не нужны — телефоны получат
новый ключ со следующим слепком.

Revision ID: b8e4c2f7a9d1
Revises: a4d9e2c7b5f3
Create Date: 2026-12-07 16:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'b8e4c2f7a9d1'
down_revision: Union[str, Sequence[str], None] = 'a4d9e2c7b5f3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("user") as batch:
        batch.add_column(sa.Column("offline_transfer_key_version", sa.Integer(), server_default="0", nullable=False))
        batch.drop_column("offline_transfer_key")


def downgrade() -> None:
    with op.batch_alter_table("user") as batch:
        batch.add_column(sa.Column("offline_transfer_key", sa.String(length=255), nullable=True))
        batch.drop_column("offline_transfer_key_version")
