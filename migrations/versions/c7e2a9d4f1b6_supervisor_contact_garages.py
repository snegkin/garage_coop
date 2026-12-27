"""гаражи старших: и где старший — лицо для связи

Revision ID: c7e2a9d4f1b6
Revises: b6d9f2a4c8e5
Create Date: 2026-12-27 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'c7e2a9d4f1b6'
down_revision: Union[str, Sequence[str], None] = 'b6d9f2a4c8e5'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("cooperative", sa.Column("supervisor_contact_garages", sa.Boolean(), server_default="0", nullable=False))


def downgrade() -> None:
    op.drop_column("cooperative", "supervisor_contact_garages")
