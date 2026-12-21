"""правила начисления взносов

fee_type.no_charge_groups — каким группам гаражей взнос не начисляется
(accounting.GARAGE_GROUPS); пусто (NULL) — правило по умолчанию, как было до
сих пор. garage_fee_exclusion становится исключением из правил: charge —
начислять всегда или не начислять, reason — почему.

Взнос, исключённый у ВСЕХ гаражей за территорией, — это правило, а не набор
исключений: переносится в no_charge_groups, начисление от этого не меняется.

Revision ID: a6c4e8b2d9f3
Revises: f3a8d1c6b2e9
Create Date: 2026-12-21 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'a6c4e8b2d9f3'
down_revision: Union[str, Sequence[str], None] = 'f3a8d1c6b2e9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_OUTSIDE = "SELECT id FROM garage WHERE outside_territory = 1"


def upgrade() -> None:
    with op.batch_alter_table("fee_type") as batch:
        batch.add_column(sa.Column("no_charge_groups", sa.String(100), nullable=True))
    with op.batch_alter_table("garage_fee_exclusion") as batch:
        batch.add_column(sa.Column("charge", sa.Boolean(), nullable=False, server_default="0"))
        batch.add_column(sa.Column("reason", sa.String(200), nullable=True))

    conn = op.get_bind()
    outside = conn.execute(sa.text(f"SELECT count(*) FROM ({_OUTSIDE})")).scalar()
    if not outside:
        return
    rows = conn.execute(sa.text(
        "SELECT f.id, f.code FROM fee_type f JOIN garage_fee_exclusion e ON e.fee_type_id = f.id "
        f"WHERE e.garage_id IN ({_OUTSIDE}) GROUP BY f.id, f.code HAVING count(*) = :n"), {"n": outside}).fetchall()
    for fee_id, code in rows:
        groups = "outside,abandoned" if code == "land_tax" else "outside,power_off,abandoned"
        conn.execute(sa.text("UPDATE fee_type SET no_charge_groups = :g WHERE id = :id"), {"g": groups, "id": fee_id})
        conn.execute(sa.text(f"DELETE FROM garage_fee_exclusion WHERE fee_type_id = :id AND garage_id IN ({_OUTSIDE})"),
                     {"id": fee_id})


def downgrade() -> None:
    conn = op.get_bind()
    # правило «за территорией» — обратно в исключения, «начислять всегда» старая схема не знает
    conn.execute(sa.text("DELETE FROM garage_fee_exclusion WHERE charge = 1"))
    conn.execute(sa.text(
        "INSERT OR IGNORE INTO garage_fee_exclusion (garage_id, fee_type_id, charge) "
        "SELECT g.id, f.id, 0 FROM garage g, fee_type f "
        "WHERE g.outside_territory = 1 AND ',' || f.no_charge_groups || ',' LIKE '%,outside,%'"))
    with op.batch_alter_table("garage_fee_exclusion") as batch:
        batch.drop_column("reason")
        batch.drop_column("charge")
    with op.batch_alter_table("fee_type") as batch:
        batch.drop_column("no_charge_groups")
