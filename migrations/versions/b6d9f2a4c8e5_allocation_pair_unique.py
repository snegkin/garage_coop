"""разнесение: одна строка на пару «начисление (расход) — платёж»

Revision ID: b6d9f2a4c8e5
Revises: a5c8e1f3b7d4
Create Date: 2026-12-27 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op


revision: str = 'b6d9f2a4c8e5'
down_revision: Union[str, Sequence[str], None] = 'a5c8e1f3b7d4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLES = (("charge_allocation", "charge_id"), ("expense_allocation", "expense_id"))


def upgrade() -> None:
    for table, column in TABLES:
        # Дубли от параллельных пересчётов: разнесение — производные данные,
        # остаётся первая строка пары.
        op.execute(f"DELETE FROM {table} WHERE id NOT IN (SELECT MIN(id) FROM {table} GROUP BY {column}, payment_id)")
        op.create_index(f"uq_{table}_pair", table, [column, "payment_id"], unique=True)


def downgrade() -> None:
    for table, _column in TABLES:
        op.drop_index(f"uq_{table}_pair", table_name=table)
