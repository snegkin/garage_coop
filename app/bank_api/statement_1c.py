"""Выписка из файла обмена с 1С (1CClientBankExchange) — когда API банка
не отдаёт выписку: счёт закрыт, токен API истёк, банк без API. СберБизнес,
Модульбанк и почти все банки выгружают её в «Выписка → Экспорт → 1С».

Формат — текст в windows-1251 (иногда UTF-8), строки «Ключ=Значение»;
документы — между «СекцияДокумент=…» и «КонецДокумента», остатки — в
«СекцияРасчСчет … КонецРасчСчет». Направление операции — по тому, чей
счёт наш: плательщика — списание, получателя — зачисление.
"""
import dataclasses
import datetime as dt
import hashlib
import re
from decimal import Decimal, InvalidOperation

from .base import StatementLine


class Statement1CError(ValueError):
    pass


@dataclasses.dataclass
class Statement1C:
    account: str
    date_from: dt.date | None
    date_to: dt.date | None
    closing_balance: Decimal | None
    lines: list[StatementLine]


def _digits(value: str | None) -> str:
    return re.sub(r"\D", "", value or "")


def _date(value: str | None) -> dt.date | None:
    try:
        return dt.datetime.strptime((value or "").strip(), "%d.%m.%Y").date()
    except ValueError:
        return None


def _amount(value: str | None) -> Decimal | None:
    try:
        return Decimal((value or "").strip().replace(",", ".").replace(" ", ""))
    except InvalidOperation:
        return None


def _decode(data: bytes) -> str:
    if data.startswith(b"\xef\xbb\xbf"):
        return data[3:].decode("utf-8")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("cp1251", errors="replace")
    return text


def _name(fields: dict, prefix: str) -> str | None:
    """«Получатель1» — чистое название; в «Получатель» бывает «ИНН … Название»."""
    name = (fields.get(f"{prefix}1") or fields.get(prefix) or "").strip()
    name = re.sub(r"^ИНН\s*\d+\s*", "", name)
    return name or None


def parse(data: bytes, own_account: str) -> Statement1C:
    text = _decode(data)
    if "1CClientBankExchange" not in text[:200]:
        raise Statement1CError("Это не файл выписки в формате 1С (нет заголовка 1CClientBankExchange)")
    own = _digits(own_account)
    header: dict = {}
    sections: list[dict] = []
    account_section: dict | None = None
    current: dict | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        key, _sep, value = line.partition("=")
        if key == "СекцияДокумент":
            current = {"_kind": value}
        elif key == "КонецДокумента":
            if current is not None:
                sections.append(current)
            current = None
        elif key == "СекцияРасчСчет":
            account_section = {}
        elif key == "КонецРасчСчет":
            if account_section is not None:
                account_section["_closed"] = True
        elif current is not None:
            current[key] = value
        elif account_section is not None and not account_section.get("_closed"):
            account_section[key] = value
        else:
            header[key] = value

    file_account = _digits((account_section or {}).get("РасчСчет") or header.get("РасчСчет"))
    if file_account and own and file_account != own:
        raise Statement1CError(f"Выписка по другому счёту ({file_account}), а не по {own}")

    lines = []
    for doc in sections:
        payer, payee = _digits(doc.get("ПлательщикСчет")), _digits(doc.get("ПолучательСчет"))
        amount = _amount(doc.get("Сумма"))
        if amount is None:
            continue
        if payer == own and payee != own:
            direction, side = "debit", "Получатель"
            date = _date(doc.get("ДатаСписано")) or _date(doc.get("Дата"))
        elif payee == own:
            direction, side = "credit", "Плательщик"
            date = _date(doc.get("ДатаПоступило")) or _date(doc.get("Дата"))
        else:
            continue
        if date is None:
            continue
        number = (doc.get("Номер") or "").strip() or None
        purpose = (doc.get("НазначениеПлатежа") or "").strip() or None
        uid_src = "|".join([own, date.isoformat(), direction, str(amount), number or "", purpose or ""])
        lines.append(StatementLine(
            external_uid="1c:" + hashlib.sha1(uid_src.encode()).hexdigest()[:24],
            operation_date=date, direction=direction, amount=amount,
            counterparty_name=_name(doc, side),
            counterparty_inn=_digits(doc.get(f"{side}ИНН")) or None,
            counterparty_account=_digits(doc.get(f"{side}Счет")) or None,
            payment_purpose=purpose, document_number=number,
        ))
    section = account_section or {}
    return Statement1C(
        account=file_account or own,
        date_from=_date(section.get("ДатаНачала") or header.get("ДатаНачала")),
        date_to=_date(section.get("ДатаКонца") or header.get("ДатаКонца")),
        closing_balance=_amount(section.get("КонечныйОстаток")) if section.get("КонечныйОстаток") else None,
        lines=lines,
    )
