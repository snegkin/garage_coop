"""расход: срок оплаты

Счёт ТНС из почты (app/tns_mail.py) несёт «Срок оплаты до 16 ноября»;
пока расход не оплачен, правление видит его под колокольчиком
(app/attention.py).

Revision ID: b4e9d2a7c6f1
Revises: a7d2f4c8e1b3
Create Date: 2026-12-05 21:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'b4e9d2a7c6f1'
down_revision: Union[str, Sequence[str], None] = 'a7d2f4c8e1b3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("expense") as batch:
        batch.add_column(sa.Column("due_date", sa.Date(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("expense") as batch:
        batch.drop_column("due_date")
