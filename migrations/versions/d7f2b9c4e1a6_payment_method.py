"""как кооператив принимает платежи; телефон и банк получателя переводов по СБП

Revision ID: d7f2b9c4e1a6
Revises: c9e6a2b4d8f1
Create Date: 2026-12-22 18:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'd7f2b9c4e1a6'
down_revision: Union[str, Sequence[str], None] = 'c9e6a2b4d8f1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("cooperative") as batch:
        batch.add_column(sa.Column("payment_method", sa.String(length=10), nullable=False, server_default="bank"))
    with op.batch_alter_table("person") as batch:
        batch.add_column(sa.Column("sbp_phone", sa.String(length=30), nullable=True))
        batch.add_column(sa.Column("sbp_bank", sa.String(length=100), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("person") as batch:
        batch.drop_column("sbp_bank")
        batch.drop_column("sbp_phone")
    with op.batch_alter_table("cooperative") as batch:
        batch.drop_column("payment_method")
