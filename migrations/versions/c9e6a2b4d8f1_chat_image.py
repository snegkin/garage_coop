"""картинка в сообщении чата правления и чата ревизионной комиссии

Revision ID: c9e6a2b4d8f1
Revises: b8d5f1a3c7e2
Create Date: 2026-12-21 23:30:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'c9e6a2b4d8f1'
down_revision: Union[str, Sequence[str], None] = 'b8d5f1a3c7e2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLES = ("board_chat_message", "revision_chat_message")


def upgrade() -> None:
    for table in TABLES:
        with op.batch_alter_table(table) as batch:
            batch.add_column(sa.Column("image_filename", sa.String(length=255), nullable=True))


def downgrade() -> None:
    for table in TABLES:
        with op.batch_alter_table(table) as batch:
            batch.drop_column("image_filename")
