"""Единый вид телефонов «+7 912 345-67-89» в уже внесённых записях

Телефоны людей (phone.number), контрагентов и кооператива приводятся
к виду из app/phone_format.py; нераспознанные (короткие местные,
иностранные, с пояснениями) не трогаются. Обратно не откатывается —
исходное написание не сохраняется, цифры номера не меняются.

Revision ID: a7d3e9f1b2c4
Revises: f1c2a3d4e5b6
Create Date: 2026-11-30
"""
import re
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "a7d3e9f1b2c4"
down_revision: Union[str, Sequence[str], None] = "f1c2a3d4e5b6"
branch_labels = None
depends_on = None

# Копия app/phone_format.py на момент миграции — чтобы миграция не менялась
# вместе с кодом приложения.
_ALLOWED = re.compile(r"^[\d\s+()\-.]+$")
_SPLIT = re.compile(r"[,;]+")


def format_phone(raw):
    text = raw.strip()
    if not text or not _ALLOWED.match(text):
        return text
    digits = re.sub(r"\D", "", text)
    if len(digits) == 11 and digits[0] in "78":
        digits = digits[1:]
    elif len(digits) == 10 and not text.startswith("+"):
        pass
    else:
        return text
    return f"+7 {digits[:3]} {digits[3:6]}-{digits[6:8]}-{digits[8:]}"


def format_phones(raw):
    return ", ".join(p for p in (format_phone(x) for x in _SPLIT.split(raw)) if p)


TARGETS = [
    ("phone", "number", format_phone),
    ("counterparty", "phone", format_phones),
    ("cooperative", "phone", format_phones),
]


def upgrade() -> None:
    bind = op.get_bind()
    for table, column, fmt in TARGETS:
        rows = bind.execute(
            sa.text(f"SELECT id, {column} FROM {table} WHERE {column} IS NOT NULL")
        ).fetchall()
        for row_id, value in rows:
            new = fmt(value) or None
            if new != value:
                bind.execute(
                    sa.text(f"UPDATE {table} SET {column} = :v WHERE id = :id"),
                    {"v": new, "id": row_id},
                )


def downgrade() -> None:
    pass
