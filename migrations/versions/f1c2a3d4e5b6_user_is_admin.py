"""Администратор сайта (User.is_admin) вместо доверенных разделов (User.grants)

Тем, у кого были доверены все технические разделы, ставится отметка админа;
частично доверенные разделы снимаются (что было снято — в журнал).
Служебная учётная запись «chairman» из seed.py переименовывается в «admin»
и становится админом (роль не меняется — чтобы никого не запереть).

Revision ID: f1c2a3d4e5b6
Revises: e5b1c9d2f4a6
Create Date: 2026-11-30
"""
import datetime as dt
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "f1c2a3d4e5b6"
down_revision: Union[str, Sequence[str], None] = "e5b1c9d2f4a6"
branch_labels = None
depends_on = None

ALL_SECTIONS = {"messengers", "mail_login", "equipment", "accounts_bank"}
LABELS = {
    "messengers": "СМС и мессенджеры",
    "mail_login": "Почта правления и вход через Яндекс/VK",
    "equipment": "Оборудование и сервер",
    "accounts_bank": "Учётные записи и подключение банка",
}


def _audit(conn, user_id, summary):
    conn.execute(sa.text(
        "INSERT INTO audit_log (created_at, actor_username, action, entity_type, entity_id, summary) "
        "VALUES (:at, 'система', 'account.admin', 'user', :uid, :s)"
    ), {"at": dt.datetime.utcnow(), "uid": user_id, "s": summary})


def upgrade() -> None:
    with op.batch_alter_table("user") as batch:
        batch.add_column(sa.Column("is_admin", sa.Boolean(), nullable=False, server_default="0"))

    conn = op.get_bind()
    rows = conn.execute(sa.text("SELECT id, username, grants FROM \"user\" WHERE grants IS NOT NULL AND grants != ''")).all()
    for uid, username, grants in rows:
        codes = {c for c in grants.split(",") if c in ALL_SECTIONS}
        if codes == ALL_SECTIONS:
            conn.execute(sa.text("UPDATE \"user\" SET is_admin = 1 WHERE id = :id"), {"id": uid})
            _audit(conn, uid, f"«{username}» назначен администратором сайта (были доверены все технические разделы)")
        elif codes:
            _audit(conn, uid, f"Доверенные разделы «{username}» сняты при введении роли администратора: "
                              + "; ".join(LABELS[c] for c in sorted(codes)))

    service = conn.execute(sa.text("SELECT id FROM \"user\" WHERE username = 'chairman'")).first()
    admin_taken = conn.execute(sa.text("SELECT id FROM \"user\" WHERE username = 'admin'")).first()
    if service is not None and admin_taken is None:
        conn.execute(sa.text("UPDATE \"user\" SET username = 'admin', is_admin = 1 WHERE id = :id"), {"id": service[0]})
        _audit(conn, service[0], "Служебная учётная запись «chairman» переименована в «admin» и назначена администратором сайта")

    with op.batch_alter_table("user") as batch:
        batch.drop_column("grants")


def downgrade() -> None:
    with op.batch_alter_table("user") as batch:
        batch.add_column(sa.Column("grants", sa.String(200), nullable=True))
    conn = op.get_bind()
    conn.execute(sa.text("UPDATE \"user\" SET grants = 'messengers,mail_login,equipment,accounts_bank' WHERE is_admin = 1"))
    with op.batch_alter_table("user") as batch:
        batch.drop_column("is_admin")
