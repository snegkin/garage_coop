"""учётная запись: ключ шифрования файлов обмена через MAX

Оффлайн-страница при белых списках отправляет записи и получает слепок
файлом через бота MAX (app/offline_transfer.py); файлы шифруются ключом
пользователя, который телефон получает со слепком.

Revision ID: a7d2f4c8e1b3
Revises: e3b7c1d9a4f2
Create Date: 2026-12-04 23:30:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'a7d2f4c8e1b3'
down_revision: Union[str, Sequence[str], None] = 'e3b7c1d9a4f2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("user") as batch:
        batch.add_column(sa.Column("offline_transfer_key", sa.String(length=255), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("user") as batch:
        batch.drop_column("offline_transfer_key")
