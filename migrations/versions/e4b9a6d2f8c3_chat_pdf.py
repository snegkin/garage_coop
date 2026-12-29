"""PDF в сообщениях чатов: исходное имя файла

Revision ID: e4b9a6d2f8c3
Revises: d3a8f5c1e7b2
Create Date: 2026-12-29 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'e4b9a6d2f8c3'
down_revision: Union[str, Sequence[str], None] = 'd3a8f5c1e7b2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLES = ("board_chat_message", "revision_chat_message", "member_chat_message")


def upgrade() -> None:
    for table in TABLES:
        op.add_column(table, sa.Column("file_name", sa.String(length=255), nullable=True))


def downgrade() -> None:
    for table in TABLES:
        op.drop_column(table, "file_name")
