"""Сравнение ФИО: без учёта регистра, «ё»/«е» и лишних пробелов.

ilike в SQLite регистр кириллицы не сводит («иванов» ≠ «Иванов»), поэтому
сравнение — в Python. Нужно, чтобы при заведении человека заметить, что
такой уже есть (сайт — persons.create, поле — offline_sync)."""
from . import database
from .models import Person


def name_key(name: str | None) -> str:
    return " ".join((name or "").replace("ё", "е").replace("Ё", "Е").casefold().split())


def same_name_persons(name: str | None) -> list[Person]:
    """Люди с тем же ФИО (по name_key), по порядку заведения."""
    key = name_key(name)
    if not key:
        return []
    ids = [pid for pid, full_name in database.db_session.query(Person.id, Person.full_name).order_by(Person.id)
           if name_key(full_name) == key]
    return [database.db_session.get(Person, pid) for pid in ids]
