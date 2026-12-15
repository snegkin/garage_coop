"""неверные попытки входа с временным паролем

Временный пароль первого входа — 4 цифры; после пяти неверных попыток
подряд вход закрыт, пока правление не сбросит пароль (auth.py).

Revision ID: a4d6f2c8e1b3
Revises: e7b3d9f1a6c4
Create Date: 2026-12-15 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'a4d6f2c8e1b3'
down_revision: Union[str, Sequence[str], None] = 'e7b3d9f1a6c4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("user") as batch:
        batch.add_column(sa.Column("failed_login_count", sa.Integer(), nullable=False, server_default="0"))


def downgrade() -> None:
    with op.batch_alter_table("user") as batch:
        batch.drop_column("failed_login_count")
