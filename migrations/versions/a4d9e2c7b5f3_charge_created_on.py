"""дата заведения начисления — пеня не раньше неё

Начисление, заведённое после срока оплаты своего года, не может быть
просрочено за дни, когда его ещё не было (accounting.charge_due_date).
Старым начислениям дата не проставляется: заведение в систему у них часто
не совпадает с реальной обязанностью (перенос истории при запуске сайта).

Revision ID: a4d9e2c7b5f3
Revises: f3c8d5b1a2e6
Create Date: 2026-12-06 21:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'a4d9e2c7b5f3'
down_revision: Union[str, Sequence[str], None] = 'f3c8d5b1a2e6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("charge") as batch:
        batch.add_column(sa.Column("created_on", sa.Date(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("charge") as batch:
        batch.drop_column("created_on")
