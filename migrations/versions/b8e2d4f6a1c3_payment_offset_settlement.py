"""payment.offset_settlement_id — зачёт встречных требований с человеком

Revision ID: b8e2d4f6a1c3
Revises: a7d3e9f1b2c4
Create Date: 2026-11-30 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'b8e2d4f6a1c3'
down_revision: Union[str, Sequence[str], None] = 'a7d3e9f1b2c4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('payment', schema=None) as batch_op:
        batch_op.add_column(sa.Column('offset_settlement_id', sa.Integer(), nullable=True))
        batch_op.create_index(batch_op.f('ix_payment_offset_settlement_id'), ['offset_settlement_id'], unique=False)
        batch_op.create_foreign_key(batch_op.f('fk_payment_offset_settlement_id_counterparty_payment'),
                                    'counterparty_payment', ['offset_settlement_id'], ['id'], ondelete='SET NULL')


def downgrade() -> None:
    with op.batch_alter_table('payment', schema=None) as batch_op:
        batch_op.drop_constraint(batch_op.f('fk_payment_offset_settlement_id_counterparty_payment'), type_='foreignkey')
        batch_op.drop_index(batch_op.f('ix_payment_offset_settlement_id'))
        batch_op.drop_column('offset_settlement_id')
