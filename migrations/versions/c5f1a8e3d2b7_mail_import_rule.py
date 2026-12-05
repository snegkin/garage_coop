"""правила разбора писем со счетами — правка админом

Домен отправителя, слова темы, ИНН и выключатель для писем Озона и ТНС
(app/mail_rules.py). Нет записи — встроенное правило.

Revision ID: c5f1a8e3d2b7
Revises: b4e9d2a7c6f1
Create Date: 2026-12-05 22:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'c5f1a8e3d2b7'
down_revision: Union[str, Sequence[str], None] = 'b4e9d2a7c6f1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "mail_import_rule",
        sa.Column("source", sa.String(length=32), primary_key=True),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("1")),
        sa.Column("sender_domain", sa.String(length=255), nullable=True),
        sa.Column("subject_contains", sa.String(length=255), nullable=True),
        sa.Column("counterparty_inn", sa.String(length=12), nullable=True),
    )


def downgrade() -> None:
    op.drop_table("mail_import_rule")
