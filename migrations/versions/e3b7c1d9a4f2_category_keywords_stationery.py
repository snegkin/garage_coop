"""статьи расходов: больше слов для «Канцелярии» и «Электрики»

Счета Озона из почты (app/mail_invoices.py) получают статью по названию
товара: картриджи, файлы, папки, ручки, ламинатор — «Канцелярия»; зажимы
для СИП, клеммы WAGO — «Электрика». Слова дописываются к уже заданным в
справочнике (правленые в интерфейсе не теряются), статьи с другим
названием не трогаются.

Revision ID: e3b7c1d9a4f2
Revises: c4e8a2f6d1b9
Create Date: 2026-12-04 20:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'e3b7c1d9a4f2'
down_revision: Union[str, Sequence[str], None] = 'c4e8a2f6d1b9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

ADDED = {
    "Канцелярия": ["файл", "папк", "ручк", "ламин", "скрепк", "тонер", "маркер", "карандаш",
                   "блокнот", "дырокол", "корректор", "тетрад", "ежедневник"],
    "Электрика": ["зажим", '"сип"', "wago", "ваго"],
}


def _words(text):
    return [w.strip() for w in (text or "").replace("\n", ",").split(",") if w.strip()]


def upgrade() -> None:
    conn = op.get_bind()
    for name, extra in ADDED.items():
        row = conn.execute(sa.text("SELECT id, keywords FROM expense_category WHERE name = :n"), {"n": name}).first()
        if row is None:
            continue
        words = _words(row.keywords)
        known = {w.lower() for w in words}
        words += [w for w in extra if w.lower() not in known]
        conn.execute(sa.text("UPDATE expense_category SET keywords = :k WHERE id = :id"),
                     {"k": ", ".join(words), "id": row.id})


def downgrade() -> None:
    conn = op.get_bind()
    for name, extra in ADDED.items():
        row = conn.execute(sa.text("SELECT id, keywords FROM expense_category WHERE name = :n"), {"n": name}).first()
        if row is None:
            continue
        drop = {w.lower() for w in extra}
        words = [w for w in _words(row.keywords) if w.lower() not in drop]
        conn.execute(sa.text("UPDATE expense_category SET keywords = :k WHERE id = :id"),
                     {"k": ", ".join(words) or None, "id": row.id})
