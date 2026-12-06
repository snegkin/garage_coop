"""Закрывающие документы Бегета из почты правления.

Бегет работает по предоплате: кооператив пополняет баланс аккаунта с
расчётного счёта (счёт на пополнение — у контрагента «Счета на оплату»),
а услуги списываются с баланса понемногу каждый день. Раз в месяц, около
2-го числа, приходит письмо «Расчетные документы от ООО "Бегет" (аккаунт:
…)» от no-reply@beget.ru с УПД за прошлый месяц — по одному PDF на каждый
вид: со статусом 1 (с НДС — регистрация домена) и со статусом 2 (номер с
«/П», права на ПО: VPS, IP-адрес, продление домена — без НДС).

Из письма заводится одно начисление (Expense CHARGE) на сумму всех УПД,
датой УПД, все PDF прикладываются к нему документами «УПД» — оно
списывается с аванса, баланс расчётов с Бегетом ≈ остаток в личном
кабинете (сверка — accounting.counterparty_unbilled_usage).

Контрагент должен быть на предоплате, иначе начисление легло бы долгом
поверх пополнений, уже заведённых расходами: такое письмо пропускается с
записью в лог — включить «Предоплату» и перенести пополнения в «Счета на
оплату» должен человек.

Повтор не дублирует: признак — документ контрагента с номером УПД. Если
УПД уже загружены вручную, но не привязаны к расходу, заводится расход и
к нему привязываются они же (PDF второй раз не сохраняется). Начисление,
внесённое вручную без УПД на ту же сумму и близкую дату, получает PDF.

Письма «Зачислен платеж» не разбираются: пополнение приходит выпиской.
"""
import datetime as dt
import re
from dataclasses import dataclass, field
from decimal import Decimal

from . import audit
from . import database
from . import mail_rules
from .models import Cooperative, Counterparty, Document, DocumentType, Expense, ExpenseKind

BEGET_INN = mail_rules.BEGET_INN

_MONTHS_GEN = ("января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября",
               "ноября", "декабря")
_MONTHS = ("январь", "февраль", "март", "апрель", "май", "июнь", "июль", "август", "сентябрь", "октябрь",
           "ноябрь", "декабрь")
_MONEY = r"\d[\d\s ]*[.,]\d{2}"


def _dec(text: str) -> Decimal:
    return Decimal(re.sub(r"[\s ]", "", text).replace(",", "."))


@dataclass
class BegetItem:
    name: str
    amount: Decimal  # стоимость с налогом — всего

    def short_name(self) -> str:
        """«Права на использование ПО … модуль "Управление IP-адресацией",
        01.09.2026 - 30.09.2026 (720 ч.)» → «Управление IP-адресацией»."""
        module = re.search(r'модуль\s+"([^"]+)"', self.name)
        name = module.group(1) if module else self.name
        return re.sub(r"\s+", " ", name).strip(" ,")


@dataclass
class BegetUpd:
    number: str  # «23214261/П» — с «/П» у документа без НДС
    date: dt.date
    amount: Decimal
    seller_inn: str | None = None
    buyer_inn: str | None = None
    items: list[BegetItem] = field(default_factory=list)


def _parse_items(lines: list[str]) -> list[BegetItem]:
    """Строки таблицы между шапкой с номерами колонок («А 1 1а 1б …») и
    «Всего к оплате». Строка услуги: «-  1  Название…  - - - …  330.00 без
    акциза без НДС  без НДС  330.00  - - -»; название переносится на
    следующие строки с тем же отступом. На втором листе шапка повторяется —
    её строки начинаются с другим отступом и не прилипают к названию."""
    items: list[BegetItem] = []
    name_col = None
    in_table = False
    for line in lines:
        if "Всего к оплате" in line:
            break
        if re.match(r"\s*[АA]\s+1\s+1а\s+1б\s", line):
            in_table = True
            continue
        if not in_table or not line.strip():
            continue
        row = re.match(r"(\s*-\s+\d+\s+)(\S.*)$", line)
        if row:
            name_col = len(row.group(1))
            name = re.split(r"\s{2,}", row.group(2))[0]
            amounts = re.findall(r"(?<![\d.,])\d[\d ]*[.,]\d{2}(?![\d.,])", row.group(2)[len(name):])
            items.append(BegetItem(name=name, amount=_dec(amounts[-1]) if amounts else Decimal(0)))
            continue
        indent = len(line) - len(line.lstrip())
        if items and name_col is not None and abs(indent - name_col) <= 2:
            items[-1].name = f"{items[-1].name} {re.split(r'\s{2,}', line.strip())[0]}"
        else:
            in_table = False  # шапка следующего листа
    return items


def parse_beget_upd(text: str) -> BegetUpd | None:
    """УПД Бегета из текста PDF (pdftotext -layout); None — не он."""
    header = re.search(
        rf"Сч[её]т-фактура\s*№\s*(\S+)\s+от\s+(\d{{1,2}})\s+({'|'.join(_MONTHS_GEN)})\s+(\d{{4}})", text,
        re.IGNORECASE)
    total_line = next((line for line in text.splitlines() if "Всего к оплате" in line), "")
    totals = re.findall(_MONEY, total_line.split("Всего к оплате", 1)[-1])
    if not header or not totals:
        return None
    seller = re.search(r"ИНН/КПП продавца:?\s*(\d{10,12})", text)
    buyer = re.search(r"ИНН/КПП покупателя:?\s*(\d{10,12})", text)
    return BegetUpd(
        number=header.group(1),
        date=dt.date(int(header.group(4)), _MONTHS_GEN.index(header.group(3).lower()) + 1, int(header.group(2))),
        amount=_dec(totals[-1]),
        seller_inn=seller.group(1) if seller else None,
        buyer_inn=buyer.group(1) if buyer else None,
        items=_parse_items(text.splitlines()),
    )


def letter_period(sent: dt.datetime | None) -> tuple[int, int] | None:
    """Месяц, за который документы в письме: предыдущий к дате письма
    (письмо 02.10 — УПД от 30.09)."""
    if sent is None:
        return None
    first = sent.date().replace(day=1) - dt.timedelta(days=1)
    return first.year, first.month


def _month_end(year: int, month: int) -> dt.date:
    return dt.date(year + month // 12, month % 12 + 1, 1) - dt.timedelta(days=1)


def beget_counterparty(inn: str) -> Counterparty | None:
    return database.db_session.query(Counterparty).filter(Counterparty.inn == inn).first()


def has_period_documents(counterparty: Counterparty | None, period: tuple[int, int] | None) -> bool:
    """УПД за месяц уже есть (из почты или загружены вручную) — письмо
    можно не скачивать. Бегет датирует УПД последним днём месяца."""
    if counterparty is None or period is None:
        return False
    return (database.db_session.query(Document.id)
            .filter(Document.counterparty_id == counterparty.id, Document.doc_type == DocumentType.UTD,
                    Document.date == _month_end(*period), Document.number.isnot(None),
                    Document.expense_id.isnot(None))
            .first()) is not None


def _description(upds: list[BegetUpd]) -> str:
    date = max(u.date for u in upds)
    parts = []
    for upd in upds:
        for item in upd.items:
            amount = f"{item.amount:.2f}".replace(".", ",")
            parts.append(f"{item.short_name()} {amount} ₽")
    numbers = ", ".join(u.number for u in upds)
    head = f"Бегет за {_MONTHS[date.month - 1]} {date.year}, УПД № {numbers}"
    return f"{head}: {'; '.join(parts)}" if parts else head


def _category(counterparty: Counterparty, upds: list[BegetUpd]) -> str | None:
    """Статья — как у прошлых расходов Бегета; нет их — по словам."""
    previous = sorted((e for e in counterparty.expenses if e.category), key=lambda e: e.date)
    if previous:
        return previous[-1].category
    from .year_report import category_rules
    rules = category_rules()
    text = "бегет хостинг " + " ".join(i.name for u in upds for i in u.items)
    return rules.by_keywords(text) or rules.default


def _manual_expense(counterparty: Counterparty, amount: Decimal, date: dt.date) -> Expense | None:
    """Начисление за этот месяц, внесённое вручную без УПД."""
    return next((e for e in counterparty.expenses
                 if e.kind == ExpenseKind.CHARGE and e.amount == amount and abs((e.date - date).days) <= 20
                 and not any(d.doc_type == DocumentType.UTD for d in e.documents)), None)


def import_beget_upds(found: list[tuple[BegetUpd, bytes]], inn: str, save_pdf) -> str | None:
    """Заводит начисление по УПД одного письма. Возвращает строку для лога;
    None — всё уже заведено. Без commit."""
    counterparty = beget_counterparty(inn)
    numbers = ", ".join(u.number for u, _pdf in found)
    if counterparty is None:
        return f"Бегет, УПД № {numbers}: нет контрагента с ИНН {inn} — пропущены"
    coop = database.db_session.query(Cooperative).first()
    foreign = [u for u, _pdf in found if coop is not None and coop.inn and u.buyer_inn and u.buyer_inn != coop.inn]
    if foreign:
        return f"Бегет, УПД № {numbers}: покупатель ИНН {foreign[0].buyer_inn} — не наш, пропущены"

    existing = {}
    for upd, _pdf in found:
        doc = (database.db_session.query(Document)
               .filter(Document.counterparty_id == counterparty.id, Document.number == upd.number)
               .first())
        if doc is not None:
            existing[upd.number] = doc
    if len(existing) == len(found) and all(d.expense_id for d in existing.values()):
        return None
    if not counterparty.prepaid:
        return (f"Бегет, УПД № {numbers}: не заведены — у контрагента не включена «Предоплата» "
                f"(пополнения баланса — в «Счета на оплату», УПД — начисления с аванса)")

    upds = [u for u, _pdf in found]
    total = sum((u.amount for u in upds), Decimal(0))
    date = max(u.date for u in upds)
    expense = next((d.expense for d in existing.values() if d.expense is not None), None)
    if expense is None:
        expense = _manual_expense(counterparty, total, date)
    created = expense is None
    if created:
        expense = Expense(counterparty_id=counterparty.id, date=date, amount=total,
                          category=_category(counterparty, upds), description=_description(upds)[:500],
                          kind=ExpenseKind.CHARGE)
        database.db_session.add(expense)
        database.db_session.flush()
    for upd, pdf in found:
        doc = existing.get(upd.number)
        if doc is None:
            database.db_session.add(Document(
                doc_type=DocumentType.UTD, number=upd.number, date=upd.date,
                title=f"УПД № {upd.number} от {upd.date:%d.%m.%Y}", file_path=save_pdf(pdf),
                file_name=f"beget-upd-{upd.number.replace('/', '-')}.pdf",
                counterparty_id=counterparty.id, expense_id=expense.id, is_internal=True,
            ))
        elif doc.expense_id is None:
            doc.expense_id = expense.id
    database.db_session.flush()
    if created:
        from .accounting import reallocate_counterparty_expenses
        reallocate_counterparty_expenses(counterparty)
        audit.record(
            "expense.create", entity_type="counterparty", entity_id=counterparty.id,
            summary=f"Бегет: начисление {audit.format_amount(total)} от {audit.format_date(date)} "
                    f"по УПД № {numbers} — заведено из письма",
        )
        return f"Бегет: начисление {total} ₽ по УПД № {numbers} заведено"
    note = "" if expense.amount == total else f" (в УПД {total} ₽, в расходе {expense.amount} ₽)"
    return f"Бегет: УПД № {numbers} приложены к расходу #{expense.id}{note}"
