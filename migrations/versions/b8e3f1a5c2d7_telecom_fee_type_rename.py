"""вид взноса telecom_disputes: «Телекоммуникационные услуги и споры» →
«Телекоммуникационные услуги»

Только там, где название ещё прежнее: на Восходе его уже поменяли руками,
переименованное правлением иначе не трогаем.

Revision ID: b8e3f1a5c2d7
Revises: a7d2e9c4b1f6
Create Date: 2026-12-13 02:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'b8e3f1a5c2d7'
down_revision: Union[str, Sequence[str], None] = 'a7d2e9c4b1f6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

OLD = "Телекоммуникационные услуги и споры"
NEW = "Телекоммуникационные услуги"


def upgrade() -> None:
    op.get_bind().execute(
        sa.text("UPDATE fee_type SET name = :new WHERE code = 'telecom_disputes' AND name = :old"),
        {"new": NEW, "old": OLD},
    )


def downgrade() -> None:
    op.get_bind().execute(
        sa.text("UPDATE fee_type SET name = :old WHERE code = 'telecom_disputes' AND name = :new"),
        {"new": NEW, "old": OLD},
    )
